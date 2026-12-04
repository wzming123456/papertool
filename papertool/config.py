from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from ipaddress import IPv4Address
from pathlib import Path
from typing import Mapping


PAPER_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
DESK_SYMBOLS = ("AAPL", "MSFT", "SPY")


@dataclass(frozen=True)
class Settings:
    key_id: str
    api_secret: str
    app_secret: str
    symbols: tuple[str, ...]
    max_qty: Decimal
    max_notional: Decimal
    port: int
    database: Path
    version: str
    strategies: bool
    public_ip: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        if env.get("ALPACA_BASE_URL", PAPER_URL).rstrip("/") != PAPER_URL:
            raise ValueError("启动被拒绝，交易地址必须是 Alpaca Paper。")
        if env.get("ALPACA_DATA_URL", DATA_URL).rstrip("/") != DATA_URL:
            raise ValueError("启动被拒绝，行情地址必须是 Alpaca Market Data。")
        if env.get("BIND", "127.0.0.1") != "127.0.0.1":
            raise ValueError("启动被拒绝，网页只允许监听 127.0.0.1。")
        key = env.get("ALPACA_API_KEY_ID", "").strip()
        secret = env.get("ALPACA_API_SECRET_KEY", "").strip()
        app_secret = env.get("APP_SECRET", "").strip()
        if not key or not secret or len(app_secret) < 32:
            raise ValueError("请在环境文件中配置 Paper 密钥和至少 32 字符的随机 APP_SECRET。")
        symbols = tuple(dict.fromkeys(s.strip().upper() for s in
                                     env.get("SYMBOLS", ",".join(DESK_SYMBOLS)).split(",") if s.strip()))
        if not symbols or not set(symbols).issubset(DESK_SYMBOLS):
            raise ValueError("交易代码必须限制在 AAPL、MSFT、SPY。")
        try:
            qty = Decimal(env.get("MAX_QTY", "1"))
            notional = Decimal(env.get("MAX_NOTIONAL", "1000"))
            port = int(env.get("PORT", "8080"))
            if not (qty.is_finite() and Decimal(0) < qty <= 1 and notional.is_finite()
                    and Decimal(0) < notional <= 1000 and 1024 <= port <= 65535):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError("配置中的数量、名义金额或端口超出允许范围。") from None
        public_ip = env.get("PAPERTOOL_PUBLIC_IP", "").strip()
        if public_ip:
            try:
                if not IPv4Address(public_ip).is_global:
                    raise ValueError
            except ValueError:
                raise ValueError("PAPERTOOL_PUBLIC_IP 必须是有效的公网 IPv4 地址。") from None
        return cls(key, secret, app_secret, symbols, qty, notional, port,
                   Path(env.get("PAPERTOOL_DATA_DIR", "data")) / "papertool.db",
                   env.get("APP_VERSION", "dev"), env.get("STRATEGY_SIGNALS", "1") == "1", public_ip)
