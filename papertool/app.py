import hmac
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID

from flask import Flask, jsonify, request, session
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix

from .auth import Auth, csrf_token
from .broker import Broker, BrokerError
from .risk import MIN_BUY_NOTIONAL, Orders, Validation
from .store import Conflict, Store
from .strategies import Background


BEIJING = timezone(timedelta(hours=8))
PUBLIC = {"/", "/login", "/login/totp", "/logout", "/api/session", "/api/auth/qr", "/api/health"}
LOCAL_HOSTS = ("127.0.0.1", "localhost")


class DeskSessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.is_secure or super().get_cookie_secure(app)


def date_bounds():
    values = (request.args.get("from"), request.args.get("to"))
    try:
        start, end = (date.fromisoformat(value) if value else None for value in values)
        if start and end and start > end:
            raise ValueError
        return tuple(datetime.combine(day, time.min, BEIJING).astimezone(timezone.utc)
                     .isoformat(timespec="microseconds") if day else None
                     for day in (start, end + timedelta(days=1) if end else None))
    except (ValueError, OverflowError):
        raise Validation("请填写有效的北京时间日期范围。") from None


def in_range(value, after, until):
    if not after and not until:
        return True
    if not value:
        return False
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return ((not after or timestamp >= datetime.fromisoformat(after))
            and (not until or timestamp < datetime.fromisoformat(until)))


def order_uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError):
        raise Validation("订单号格式无效。") from None


def body():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise Validation("请求必须包含 JSON 对象。")
    return payload


def create_app(settings, *, broker=None, start_workers=False):
    app = Flask(__name__)
    app.config.update(SECRET_KEY=settings.app_secret, SESSION_COOKIE_NAME="paperdesk_session",
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=8), SESSION_REFRESH_EACH_REQUEST=False,
                      TRUSTED_HOSTS=[*LOCAL_HOSTS, *([settings.public_ip] if settings.public_ip else [])],
                      MAX_CONTENT_LENGTH=8192)
    if settings.public_ip:
        # The loopback-only listener receives one hop from the configured HTTPS proxy.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
        app.session_interface = DeskSessionInterface()
    store = Store(settings.database, settings.symbols)
    broker = broker if broker is not None else Broker(settings)
    auth = Auth(store, settings.app_secret)
    desk = Orders(settings, store, broker)
    background = Background(settings, store, broker)
    app.extensions.update(store=store, auth=auth, broker=broker, background=background)

    @app.before_request
    def check_access():
        public_request = request.host.partition(":")[0] == settings.public_ip
        if public_request and not request.is_secure:
            return jsonify(error="公网访问必须使用 HTTPS。"), 400
        if public_request and request.path == "/api/health" and "actor" not in session:
            return jsonify(error="请先完成登录和动态码验证。"), 401
        if request.path.startswith("/api/") and request.path not in PUBLIC and "actor" not in session:
            return jsonify(error="请先完成登录和动态码验证。"), 401
        if request.method in {"POST", "DELETE", "PATCH", "PUT"}:
            sent = request.headers.get("X-CSRF-Token", "")
            expected = session.get("csrf")
            origin = request.headers.get("Origin")
            if (origin is not None and origin != request.host_url.rstrip("/")) or not expected or not hmac.compare_digest(expected, sent):
                return jsonify(error="会话校验失败，请刷新页面后重试。"), 403

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return response

    @app.errorhandler(Validation)
    def handle_input(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(Conflict)
    def handle_conflict(exc):
        return jsonify(error=str(exc)), 409

    @app.errorhandler(BrokerError)
    def handle_broker(exc):
        return jsonify(error=exc.detail, upstream_status=exc.status), 502

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/api/session")
    def current_session():
        pending = auth.pending_user()
        return jsonify(user=session.get("actor"), csrf=csrf_token(),
                       pending=pending is not None, enroll=bool(pending and pending["last_totp_step"] == -1),
                       symbols=settings.symbols, version=settings.version, strategies=settings.strategies,
                       max_qty=str(settings.max_qty), max_notional=str(settings.max_notional),
                       min_buy_notional=str(MIN_BUY_NOTIONAL))

    @app.post("/login")
    def login():
        return auth.start(body(), request.remote_addr or "local")

    @app.post("/login/totp")
    def verify_totp():
        return auth.finish(body())

    @app.get("/api/auth/qr")
    def enrollment():
        return auth.enrollment(manual=request.args.get("format") == "secret")

    @app.post("/logout")
    def logout():
        session.clear()
        return jsonify(ok=True, csrf=csrf_token())

    @app.get("/api/health")
    def health():
        result = {"paper": True, "key_last4": settings.key_id[-4:], "version": settings.version,
                  "equity": "NOT COLLECTED", "alpaca_connected": False}
        try:
            account = broker.account()
            if "actor" in session:
                result["equity"] = account["equity"]
            result["alpaca_connected"] = True
            return jsonify(result)
        except BrokerError as exc:
            return jsonify(**result, error=exc.detail, upstream_status=exc.status), 502

    @app.get("/api/account")
    def account():
        result = broker.account()
        try:
            result["open_orders"] = len(broker.orders("open", settings.symbols))
        except BrokerError as exc:
            result["open_orders"] = None
            result["orders_error"] = f"未完成订单查询失败（{exc.status or '网络/数据'}）：{exc.detail}"
        result["last_snapshot"] = store.last_snapshot()
        return jsonify(result)

    @app.get("/api/positions")
    def positions():
        return jsonify(broker.positions())

    def desk_symbol(raw):
        symbol = raw.strip().upper()
        if symbol not in settings.symbols:
            raise Validation("代码必须来自任务书白名单。")
        return symbol

    @app.get("/api/quotes/<symbol>")
    def quotes(symbol):
        return jsonify(broker.quote(desk_symbol(symbol)))

    @app.get("/api/bars/<symbol>")
    def bars(symbol):
        return jsonify(broker.bars(desk_symbol(symbol)))

    @app.get("/api/watchlist")
    def watchlist():
        return jsonify(store.watchlist())

    @app.post("/api/watchlist")
    def add_watch():
        store.add_symbol(desk_symbol(str(body().get("symbol", ""))))
        return jsonify(store.watchlist())

    @app.delete("/api/watchlist/<symbol>")
    def remove_watch(symbol):
        store.remove_symbol(desk_symbol(symbol))
        return jsonify(store.watchlist())

    @app.get("/api/orders")
    def orders():
        status = request.args.get("status", "open")
        side = request.args.get("side") or None
        if status not in {"open", "closed"} or side not in (None, "buy", "sell"):
            raise Validation("订单类型或方向筛选无效。")
        symbol = request.args.get("symbol")
        symbols = (desk_symbol(symbol),) if symbol else settings.symbols
        start, end = date_bounds()
        before = request.args.get("cursor")
        before = order_uuid(before) if before else None
        raw = broker.orders(status, symbols, side, before, start, end)
        state = request.args.get("state")
        filtered = [row for row in raw if (not state or row["status"] == state)
                    and in_range(row.get("submitted_at"), start, end)]
        next_page = raw[-1]["id"] if len(raw) == 100 and (
            not start or in_range(raw[-1].get("submitted_at"), start, None)) else None
        return jsonify(rows=filtered, next_cursor=next_page)

    @app.get("/api/orders/<order_id>")
    def order_detail(order_id):
        return jsonify(broker.order(order_uuid(order_id)))

    @app.get("/api/fills")
    def fills():
        start, end = date_bounds()
        cursor = request.args.get("cursor")
        if cursor and len(cursor) > 128:
            raise Validation("成交分页令牌无效。")
        raw = broker.fills(after=start, until=end, cursor=cursor)
        symbol = request.args.get("symbol")
        symbol = desk_symbol(symbol) if symbol else None
        rows = [item for item in raw if (not symbol or item.get("symbol") == symbol)
                and in_range(item.get("transaction_time"), start, end)]
        return jsonify(rows=rows, next_cursor=raw[-1]["id"] if len(raw) == 100 else None)

    @app.get("/api/history")
    def history():
        return jsonify(store.history(*date_bounds()))

    @app.get("/api/audit")
    def audit():
        before = request.args.get("cursor", type=int)
        rows = store.audit(before=before)
        return jsonify(rows=rows, next_cursor=rows[-1]["id"] if len(rows) == 100 else None)

    @app.post("/api/orders/preview")
    def preview_order():
        return jsonify(desk.preview(session["actor"], body()))

    @app.post("/api/orders")
    def submit_order():
        return jsonify(desk.submit(session["actor"], body())), 201

    @app.post("/api/orders/<order_id>/cancel/preview")
    def preview_cancel(order_id):
        return jsonify(desk.preview_cancel(session["actor"], order_uuid(order_id)))

    @app.post("/api/orders/<order_id>/cancel")
    def cancel_order(order_id):
        return jsonify(desk.cancel(session["actor"], order_uuid(order_id), body()))

    @app.get("/api/strategies")
    def strategies():
        return jsonify(status=background.status(), signals=store.signals())

    @app.post("/api/strategies/<signal_id>/review")
    def review_signal(signal_id):
        decision = body().get("decision")
        if decision not in ("confirmed", "rejected"):
            raise Validation("请选择确认或驳回策略信号。")
        return jsonify(store.review_signal(signal_id, session["actor"], decision))

    if start_workers:
        background.start()
    return app
