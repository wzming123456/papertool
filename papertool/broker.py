import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import DATA_URL, PAPER_URL, Settings


class BrokerError(Exception):
    def __init__(self, status: int | None, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Broker:
    def __init__(self, settings: Settings):
        self.headers = {"APCA-API-KEY-ID": settings.key_id,
                        "APCA-API-SECRET-KEY": settings.api_secret,
                        "Accept": "application/json", "Content-Type": "application/json"}
        self.secrets = (settings.key_id, settings.api_secret, settings.app_secret)

    def request(self, path, *, params=None, body=None, method="GET", market=False):
        url = (DATA_URL if market else PAPER_URL) + path
        if params:
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
        data = json.dumps(body).encode() if body is not None else None
        request = Request(url, data=data, headers=self.headers, method=method)
        try:
            with build_opener(NoRedirect()).open(request, timeout=12) as response:
                if response.status == 204:
                    return None
                return json.load(response, parse_float=str)
        except HTTPError as exc:
            with exc:
                detail = exc.read(4096).decode("utf-8", errors="replace").strip()
            for secret in self.secrets:
                detail = detail.replace(secret, "[已遮盖]")
            raise BrokerError(exc.code, detail or f"Alpaca HTTP {exc.code}") from None
        except (URLError, OSError, ValueError):
            raise BrokerError(None, "连接 Alpaca 失败或响应无法解析。") from None

    def account(self):
        data = self.request("/v2/account")
        required = ("equity", "last_equity", "cash", "buying_power", "long_market_value", "short_market_value")
        try:
            numbers = {key: Decimal(str(data[key])) for key in required}
            if not all(v.is_finite() for v in numbers.values()):
                raise ValueError
        except (KeyError, TypeError, ArithmeticError, ValueError):
            raise BrokerError(None, "Alpaca 账户响应缺少有效金额字段。") from None
        return {"equity": str(numbers["equity"]), "cash": str(numbers["cash"]),
                "buying_power": str(numbers["buying_power"]),
                "position_value": str(abs(numbers["long_market_value"]) + abs(numbers["short_market_value"])),
                "day_pnl": str(numbers["equity"] - numbers["last_equity"])}

    def positions(self):
        return self.request("/v2/positions")

    def orders(self, status, symbols, side=None, before=None, after=None, until=None):
        return self.request("/v2/orders", params={"status": status, "symbols": ",".join(symbols),
                            "direction": "desc", "limit": 100, "side": side, "before_order_id": before,
                            "after": after if not before else None, "until": until if not before else None})

    def order(self, order_id):
        return self.request("/v2/orders/" + quote(order_id, safe=""))

    def order_by_client(self, client_id):
        return self.request("/v2/orders:by_client_order_id", params={"client_order_id": client_id})

    def submit(self, order, client_id):
        return self.request("/v2/orders", method="POST", body={**order, "type": "limit",
                            "time_in_force": "day", "client_order_id": client_id})

    def cancel(self, order_id):
        return self.request("/v2/orders/" + quote(order_id, safe=""), method="DELETE")

    def fills(self, *, after=None, until=None, cursor=None, direction="desc"):
        return self.request("/v2/account/activities", params={"activity_types": "FILL", "page_size": 100,
                            "direction": direction, "after": after, "until": until, "page_token": cursor})

    def quote(self, symbol):
        data = self.request(f"/v2/stocks/{symbol}/snapshot", params={"feed": "iex"}, market=True)
        if not isinstance(data, dict):
            raise BrokerError(None, "Alpaca 行情响应格式无效。")
        latest = data.get("latestQuote")
        if latest is not None and not isinstance(latest, dict):
            raise BrokerError(None, "Alpaca 行情响应格式无效。")
        if not latest:
            raise BrokerError(None, "IEX 当前没有返回该标的的最新报价。")
        return {"symbol": symbol, "quote": latest, "daily": data.get("dailyBar"), "feed": "iex"}

    def bars(self, symbol):
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=90)).isoformat()
        data = self.request(f"/v2/stocks/{symbol}/bars", params={"timeframe": "1Day", "feed": "iex",
                            "start": start, "end": now.isoformat(), "limit": 100, "sort": "desc"}, market=True)
        # Use the exchange trading date to exclude the current unfinished session.
        from zoneinfo import ZoneInfo
        ny = ZoneInfo("America/New_York")
        today = now.astimezone(ny).date()
        bars = [bar for bar in data.get("bars") or []
                if datetime.fromisoformat(bar["t"].replace("Z", "+00:00")).astimezone(ny).date() < today]
        return list(reversed(bars[:30]))

    def crypto_trades(self, start, end):
        token = None
        while True:
            data = self.request("/v1beta3/crypto/us/trades", market=True, params={"symbols": "BTC/USD",
                                "start": start, "end": end, "sort": "asc", "limit": 1000, "page_token": token})
            yield from (data.get("trades") or {}).get("BTC/USD", [])
            next_token = data.get("next_page_token")
            if not next_token:
                return
            if token == next_token:
                raise BrokerError(None, "行情历史分页令牌重复。")
            token = next_token
