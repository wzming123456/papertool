import logging
import re
import sqlite3
from decimal import Decimal

from .broker import BrokerError
from .store import Conflict


TERMINAL = {"filled", "canceled", "expired", "replaced", "rejected", "calculated"}
MIN_BUY_NOTIONAL = Decimal("1")
LOG = logging.getLogger(__name__)


class Validation(Exception):
    pass


def positive(value, places):
    value = str(value)
    pattern = rf"(?:\d{{1,12}}(?:\.\d{{1,{places}}})?|\.\d{{1,{places}}})"
    if not re.fullmatch(pattern, value) or Decimal(value) <= 0:
        raise Validation("数量和限价必须是有效正数，并满足精度要求。")
    return Decimal(value)


def clean_order(payload, settings):
    symbol = str(payload.get("symbol", "")).strip().upper()
    side = payload.get("side")
    if symbol not in settings.symbols or side not in ("buy", "sell"):
        raise Validation("请从白名单选择交易代码及买卖方向。")
    if payload.get("type", "limit") != "limit" or payload.get("time_in_force", "day") != "day":
        raise Validation("只允许有效期为当日的限价单。")
    qty = positive(payload.get("qty", ""), 9)
    price = positive(payload.get("limit_price", ""), 4)
    step = Decimal("0.01" if price >= 1 else "0.0001")
    if price % step:
        raise Validation("限价至少 1 美元时最多两位小数，低于 1 美元时最多四位。")
    if qty > settings.max_qty:
        raise Validation(f"数量超过单笔上限 {settings.max_qty} 股。")
    notional = qty * price
    if side == "buy" and notional < MIN_BUY_NOTIONAL:
        raise Validation(f"买入名义金额至少 {MIN_BUY_NOTIONAL} 美元。")
    if notional > settings.max_notional:
        raise Validation(f"名义金额超过单笔上限 {settings.max_notional} 美元。")
    return {"symbol": symbol, "side": side, "qty": format(qty.normalize(), "f"),
            "limit_price": format(price.normalize(), "f")}


def audit_fields(payload):
    patterns = {"symbol": r"[A-Za-z]{1,6}", "side": r"buy|sell", "qty": r"[0-9.\-]{1,24}",
                "limit_price": r"[0-9.\-]{1,24}"}
    return {key: str(payload[key]) for key, pattern in patterns.items()
            if key in payload and re.fullmatch(pattern, str(payload[key]))}


def capture_snapshot(store, broker, reason):
    try:
        return store.save_snapshot(reason, broker.account())
    except BrokerError as exc:
        return store.save_snapshot(reason, error=f"{exc.status or '网络/数据'} {exc.detail}")


class Orders:
    def __init__(self, settings, store, broker):
        self.settings = settings
        self.store = store
        self.broker = broker

    def ensure_symbol_ready(self, symbol):
        client_id = self.store.reservation(symbol)
        if client_id:
            try:
                order = self.broker.order_by_client(client_id)
            except BrokerError as exc:
                if exc.status == 404:
                    raise Conflict(f"上一次提交仍待核对，客户端订单号 {client_id}。") from None
                raise
            if order["status"] not in TERMINAL:
                raise Conflict("该标的已有未完成订单。")
            self.store.release(symbol, client_id)
        if self.broker.orders("open", (symbol,)):
            raise Conflict("该标的已有未完成订单。")

    def preview(self, actor, payload):
        order = audit_fields(payload)
        try:
            order = clean_order(payload, self.settings)
            self.ensure_symbol_ready(order["symbol"])
            preview_id = self.store.preview(actor, "submit", order)
        except (Validation, Conflict, BrokerError) as exc:
            self.failure(actor, "order_preview", exc, order=order)
            raise
        self.store.log(actor, "order_preview", "passed", order=order)
        return {"preview_id": preview_id, "order": order, "expires_in": 120,
                "notional": format(Decimal(order["qty"]) * Decimal(order["limit_price"]), "f"),
                "risk": "通过。此预览尚未提交订单。"}

    def failure(self, actor, action, exc, **data):
        self.store.log(actor, action, "failed", status=getattr(exc, "status", None), error=str(exc), **data)

    def snapshot_after_order_action(self, reason):
        try:
            capture_snapshot(self.store, self.broker, reason)
        except sqlite3.Error:
            LOG.error("Cannot save the account snapshot after %s.", reason)
            return {"snapshot_warning": "订单操作已受理，账户快照暂时无法保存。"}
        return {}

    def submit(self, actor, payload):
        order = None
        client_id = None
        reserved = False
        attempted = False
        try:
            if set(payload) != {"preview_id", "confirm"} or payload["confirm"] is not True:
                raise Validation("提交需要有效预览号和确认，订单参数由已保存的预览决定。")
            preview_id = str(payload["preview_id"])
            order = self.store.consume_preview(preview_id, actor, "submit")
            clean_order(order, self.settings)
            self.ensure_symbol_ready(order["symbol"])
            client_id = "papertool-" + preview_id
            self.store.reserve(order["symbol"], client_id)
            reserved = True
            attempted = True
            result = self.broker.submit(order, client_id)
        except (Validation, Conflict, BrokerError) as exc:
            if reserved and getattr(exc, "status", None) in (400, 401, 403, 422):
                self.store.release(order["symbol"], client_id)
            self.failure(actor, "order_submit", exc, order=order, submitted=attempted, client_id=client_id)
            raise
        self.store.log(actor, "order_submit", "accepted", order=order, submitted=True,
                       order_id=result.get("id"), client_id=client_id, status=200)
        return {**result, **self.snapshot_after_order_action("after_order")}

    def cancelable(self, order_id):
        order = self.broker.order(order_id)
        if order["symbol"] not in self.settings.symbols:
            raise Validation("只允许操作白名单中的委托。")
        if order["status"] in TERMINAL | {"pending_cancel"}:
            raise Conflict("订单已经结束或正在撤单。")
        return order

    def preview_cancel(self, actor, order_id):
        order = None
        try:
            order = self.cancelable(order_id)
            preview_id = self.store.preview(actor, "cancel", order)
        except (Validation, Conflict, BrokerError) as exc:
            self.failure(actor, "cancel_preview", exc, order=order, order_id=order_id)
            raise
        self.store.log(actor, "cancel_preview", "passed", order=order, order_id=order_id)
        return {"preview_id": preview_id, "order": order, "expires_in": 120,
                "risk": "可以请求撤单，成交与撤单的最终状态以 Alpaca 为准。"}

    def cancel(self, actor, order_id, payload):
        order = None
        attempted = False
        try:
            if set(payload) != {"preview_id", "confirm"} or payload["confirm"] is not True:
                raise Validation("撤单需要有效预览号和确认。")
            order = self.store.consume_preview(str(payload["preview_id"]), actor, "cancel", order_id)
            order = self.cancelable(order_id)
            attempted = True
            self.broker.cancel(order_id)
        except (Validation, Conflict, BrokerError) as exc:
            self.failure(actor, "cancel_submit", exc, order=order, order_id=order_id, submitted=attempted)
            raise
        self.store.log(actor, "cancel_submit", "requested", order=order, order_id=order_id,
                       submitted=True, status=204)
        return {"order_id": order_id, "status": "cancel_requested",
                **self.snapshot_after_order_action("after_cancel")}
