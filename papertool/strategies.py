import json
import logging
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import websocket

from .broker import BrokerError
from .risk import capture_snapshot
from .store import utc_now


LOG = logging.getLogger(__name__)
CRYPTO_STREAM = "wss://stream.data.alpaca.markets/v1beta3/crypto/us"


class HourStrategy:
    def __init__(self, store):
        self.store = store
        self.hour = None
        self.start = None
        self.high = None
        self.last_at = None
        self.triggered = set()

    def on_trade(self, value, at, evaluate=True):
        time_at = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(timezone.utc)
        hour = time_at.replace(minute=0, second=0, microsecond=0)
        price = Decimal(str(value))
        if not price.is_finite() or price <= 0 or (self.last_at and time_at < self.last_at):
            return
        if self.hour != hour:
            self.hour, self.start, self.high = hour, price, price
            self.triggered.clear()
        self.high = max(price, self.high)
        self.last_at = time_at
        drop = (self.high - price) / self.high
        rise = (price - self.start) / self.start
        if evaluate:
            rules = (("btc_drawdown", "buy", drop, Decimal("0.0025"), "买入金额 1,000 USD", "较当小时最高回落"),
                     ("btc_hour_gain", "sell", rise, Decimal("0.01"), "卖出当前 BTC 可用持仓的 50%", "较当小时起点上涨"))
            for name, side, change, boundary, proposal, label in rules:
                if change > boundary and name not in self.triggered:
                    self.store.signal(f"{name}:{hour.isoformat()}", name, "BTC/USD", side,
                                      proposal, f"{label} {change:.3%}，成交价 {price}")
                    self.triggered.add(name)
        return {"open": str(self.start), "high": str(self.high), "last": str(price),
                "at": at, "drawdown": str(drop), "gain": str(rise), "hour": hour.isoformat()}


def inverse_signal(store, fill):
    if str(fill.get("symbol", "")).replace("/", "") != "BTCUSD" or fill.get("side") not in ("buy", "sell"):
        return
    side = "sell" if fill["side"] == "buy" else "buy"
    store.signal("eth_inverse:" + fill["id"], "eth_inverse", "ETH/USD", side,
                 "反向操作建议，ETH 数量待确定", f"依据 BTC/USD 实际成交 {fill['id']}，数量 {fill.get('qty', '—')}")


class Background:
    def __init__(self, settings, store, broker):
        self.settings, self.store, self.broker = settings, store, broker
        self.stop = threading.Event()
        self.state_lock = threading.Lock()
        self.state = {"market": "connecting" if settings.strategies else "disabled", "fills": "waiting",
                      "quote": None, "trade": None, "error": None}

    def set_state(self, **data):
        with self.state_lock:
            self.state.update(data)

    def status(self):
        with self.state_lock:
            return dict(self.state)

    def start(self):
        tasks = [self.snapshots]
        if self.settings.strategies:
            tasks.extend((self.market, self.fill_history))
        for target in tasks:
            threading.Thread(target=target, name=target.__name__, daemon=True).start()

    def snapshots(self):
        reason = "startup"
        while not self.stop.is_set():
            try:
                capture_snapshot(self.store, self.broker, reason)
            except Exception:
                LOG.error("Cannot write an account snapshot. Check server storage.")
            reason = "scheduled"
            self.stop.wait(300)

    def fill_history(self):
        since = self.store.metadata("strategy_started_at", utc_now())
        cursor = self.store.metadata("strategy_fill_cursor", "") or None
        while not self.stop.is_set():
            try:
                for _ in range(10):
                    fills = self.broker.fills(after=since, cursor=cursor, direction="asc")
                    if not isinstance(fills, list):
                        raise ValueError
                    if not fills:
                        break
                    for fill in fills:
                        if (not isinstance(fill, dict) or not isinstance(fill.get("id"), str)
                                or not fill["id"].strip()):
                            raise ValueError
                        inverse_signal(self.store, fill)
                    updated = fills[-1]["id"]
                    if updated == cursor:
                        break
                    self.store.set_metadata("strategy_fill_cursor", updated)
                    cursor = updated
                    if len(fills) < 100:
                        break
                self.set_state(fills="online", fills_error=None)
            except BrokerError as exc:
                self.set_state(fills="retrying", fills_error=exc.detail)
            except (KeyError, ValueError):
                self.set_state(fills="retrying", fills_error="成交返回数据缺少必要字段。")
            self.stop.wait(15)

    def market(self):
        delay = 2
        while not self.stop.is_set():
            socket = None
            try:
                socket = websocket.create_connection(CRYPTO_STREAM, timeout=8, redirect_limit=0)
                socket.send(json.dumps({"action": "auth", "key": self.settings.key_id, "secret": self.settings.api_secret}))
                self.await_control(socket, lambda event: event.get("T") == "success" and event.get("msg") == "authenticated")
                socket.send(json.dumps({"action": "subscribe", "trades": ["BTC/USD"], "quotes": ["BTC/USD"]}))
                self.await_control(socket, lambda event: event.get("T") == "subscription" and all(
                    "BTC/USD" in event.get(k, ()) for k in ("quotes", "trades")))
                strategy = HourStrategy(self.store)
                now = datetime.now(timezone.utc)
                self.set_state(market="backfilling", error=None)
                for trade in self.broker.crypto_trades(now.replace(minute=0, second=0, microsecond=0).isoformat(), now.isoformat()):
                    view = strategy.on_trade(trade["p"], trade["t"], evaluate=False)
                    if view:
                        self.set_state(trade=view)
                self.set_state(market="online")
                delay = 2
                while not self.stop.is_set():
                    # A quiet feed reconnects after 45 seconds, preserving the last value and its timestamp.
                    socket.settimeout(45)
                    for event in self.messages(socket):
                        if event.get("S") != "BTC/USD":
                            continue
                        if event.get("T") == "q":
                            self.set_state(quote={"bid": event["bp"], "ask": event["ap"], "at": event["t"]})
                        elif event.get("T") == "t":
                            view = strategy.on_trade(event["p"], event["t"])
                            if view:
                                self.set_state(trade=view)
            except (websocket.WebSocketException, OSError, ValueError, KeyError, InvalidOperation, BrokerError) as exc:
                message = exc.detail if isinstance(exc, BrokerError) else "行情订阅中断，正在重连。"
                self.set_state(market="retrying", error=message)
            finally:
                if socket:
                    socket.shutdown()
            self.stop.wait(delay)
            delay = min(delay * 2, 30)

    @staticmethod
    def messages(socket):
        raw = socket.recv()
        if not raw:
            raise websocket.WebSocketConnectionClosedException()
        events = json.loads(raw, parse_float=str)
        for event in events:
            if event.get("T") == "error":
                raise BrokerError(None, f"Alpaca 行情订阅返回错误码 {event.get('code')}。")
        return events

    def await_control(self, socket, predicate):
        for _ in range(3):
            if any(predicate(event) for event in self.messages(socket)):
                return
        raise websocket.WebSocketTimeoutException()
