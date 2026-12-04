import json
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from io import BytesIO
from http.client import HTTPConnection

import pyotp
from waitress import create_server

from papertool.__main__ import server_options
from papertool.app import create_app
from papertool.broker import Broker, BrokerError
from papertool.config import Settings
from papertool.risk import capture_snapshot
from papertool.store import Store, utc_now
from papertool.strategies import HourStrategy, inverse_signal


ENV = {"ALPACA_API_KEY_ID": "TEST-PAPER-KEY", "ALPACA_API_SECRET_KEY": "TEST-PAPER-SECRET",
       "APP_SECRET": "test-only-secret-value-for-offline-unit-tests", "STRATEGY_SIGNALS": "0"}
ORDER_ID = "d4dc174d-d731-4511-91ea-77b0d4ff7985"
FORM = {"symbol": "AAPL", "side": "buy", "qty": "1", "limit_price": "115.50"}


class FakeBroker:
    def __init__(self):
        self.submitted = []
        self.canceled = []
        self.open = []
        self.closed = []
        self.account_error = None
        self.submit_error = None

    def account(self):
        if self.account_error:
            raise self.account_error
        return {"equity": "101000", "cash": "100000", "buying_power": "200000",
                "position_value": "1000", "day_pnl": "15"}

    def orders(self, status, symbols, *args):
        records = self.open if status == "open" else self.closed
        return [order for order in records if order["symbol"] in symbols]

    def order(self, order_id):
        for order in self.open + self.closed:
            if order["id"] == order_id:
                return order
        raise BrokerError(404, "order not found")

    def order_by_client(self, client_id):
        for order in self.open + self.closed:
            if order["client_order_id"] == client_id:
                return order
        raise BrokerError(404, "order not found")

    def submit(self, order, client_id):
        self.submitted.append((order, client_id))
        if self.submit_error:
            raise self.submit_error
        record = dict(order, id=ORDER_ID, client_order_id=client_id, status="accepted",
                      submitted_at=utc_now(), filled_qty="0")
        self.open.append(record)
        return record

    def cancel(self, order_id):
        self.canceled.append(order_id)
        order = self.order(order_id)
        self.open.remove(order)
        self.closed.append({**order, "status": "canceled"})

    def positions(self):
        return []

    def fills(self, **params):
        return []


class SettingsTests(unittest.TestCase):
    def test_startup_refuses_live_other_host_and_public_bind(self):
        for env in ({"ALPACA_BASE_URL": "https://api.alpaca.markets"},
                    {"ALPACA_BASE_URL": "https://paper-api.alpaca.markets.example.com"},
                    {"ALPACA_DATA_URL": "https://example.com"}, {"BIND": "0.0.0.0"},
                    {"MAX_QTY": "1.1"}, {"MAX_NOTIONAL": "1001"}, {"SYMBOLS": "AAPL,BTC/USD"},
                    {"PAPERTOOL_PUBLIC_IP": "127.0.0.1"}, {"PAPERTOOL_PUBLIC_IP": "https://8.8.8.8"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                Settings.from_env({**ENV, **env})

    def test_broker_posts_only_paper_limit_day_and_masks_error(self):
        cfg = Settings.from_env(ENV)
        exc = HTTPError("https://paper-api.alpaca.markets/v2/orders", 403, "Forbidden", {},
                        BytesIO(b'{"message":"limit exceeded TEST-PAPER-SECRET"}'))
        with patch("papertool.broker.build_opener") as factory:
            opener = factory.return_value
            opener.open.side_effect = exc
            with self.assertRaises(BrokerError) as result:
                Broker(cfg).submit(FORM, "example-id")
            req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://paper-api.alpaca.markets/v2/orders")
        self.assertEqual(json.loads(req.data)["time_in_force"], "day")
        self.assertEqual(json.loads(req.data)["type"], "limit")
        self.assertEqual(result.exception.status, 403)
        self.assertNotIn(cfg.api_secret, result.exception.detail)
        self.assertIn("limit exceeded", result.exception.detail)


class DeskTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings.from_env({**ENV, "PAPERTOOL_DATA_DIR": directory.name})
        self.broker = FakeBroker()
        self.app = create_app(self.settings, broker=self.broker)
        self.app.testing = True
        self.client = self.app.test_client()
        self.store = self.app.extensions["store"]

    def set_actor(self, name="student"):
        with self.client.session_transaction() as session:
            session["actor"], session["csrf"] = name, "test-token"

    def post(self, path, data, token="test-token"):
        return self.client.post(path, json=data, headers={"X-CSRF-Token": token})

    def preview(self, data=None):
        return self.post("/api/orders/preview", data or FORM)

    def test_tunnel_hosts_only_and_api_needs_login(self):
        self.assertEqual(self.client.get("/api/account").status_code, 401)
        self.assertEqual(self.client.get("/", headers={"Host": "foreign.example"}).status_code, 400)
        p = self.client.get("/api/health").json
        self.assertTrue(p["paper"])
        self.assertEqual(p["equity"], "NOT COLLECTED")
        self.assertNotIn(self.settings.api_secret, json.dumps(p))

    def test_login_qr_totp_and_replay(self):
        auth = self.app.extensions["auth"]
        auth.create_user("student", "offline-test-password")
        row = self.store.user("student")
        seed = auth.totp(row)
        self.assertNotIn(seed.secret, row["encrypted_totp"])
        self.assertNotEqual(row["password_hash"], "offline-test-password")
        csrf = self.client.get("/api/session").json["csrf"]
        password_step = self.post("/login", {"username": "student", "password": "offline-test-password"}, csrf)
        self.assertEqual(password_step.status_code, 200)
        self.assertEqual(self.client.get("/api/account").status_code, 401)
        self.assertEqual(self.client.get("/api/auth/qr").mimetype, "image/svg+xml")
        code = seed.now()
        result = self.post("/login/totp", {"code": code}, password_step.json["csrf"])
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.client.get("/api/account").status_code, 200)
        self.assertEqual(self.client.get("/api/auth/qr").status_code, 403)
        other = self.app.test_client()
        other_csrf = other.get("/api/session").json["csrf"]
        second = other.post("/login", json={"username": "student", "password": "offline-test-password"},
                            headers={"X-CSRF-Token": other_csrf})
        replay = other.post("/login/totp", json={"code": code}, headers={"X-CSRF-Token": second.json["csrf"]})
        self.assertEqual(replay.status_code, 401)

    def test_https_teacher_enrollment_and_order_management(self):
        public_ip = "8.8.8.8"
        url = f"https://{public_ip}"
        settings = Settings.from_env({**ENV, "PAPERTOOL_PUBLIC_IP": public_ip,
                                      "PAPERTOOL_DATA_DIR": str(self.settings.database.parent)})
        app = create_app(settings, broker=self.broker)
        app.testing = True
        app.extensions["auth"].create_user("teacher", "teacher-test-password")
        client = app.test_client()
        manual_key = "/api/auth/qr?format=secret"
        credentials = {"username": "teacher", "password": "teacher-test-password"}

        def get(path):
            return client.get(path, base_url=url)

        def post(path, payload, token, origin=f"https://{public_ip}"):
            return client.post(path, base_url=url, json=payload,
                               headers={"X-CSRF-Token": token, "Origin": origin})

        self.assertEqual(client.get("/", base_url=f"http://{public_ip}").status_code, 400)
        self.assertEqual(client.get("/api/health").status_code, 200)
        local_cookie = client.get("/api/session").headers["Set-Cookie"]
        self.assertNotIn("; Secure", local_cookie)
        self.assertEqual(get("/api/health").status_code, 401)
        self.assertEqual(get(manual_key).status_code, 403)
        initial = get("/api/session")
        self.assertIn("; Secure", initial.headers["Set-Cookie"])
        token = initial.json["csrf"]
        self.assertEqual(post("/login", credentials, token, "https://other.invalid").status_code, 403)
        pending = post("/login", credentials, token)
        self.assertTrue(pending.json["enroll"])
        self.assertEqual(get("/api/account").status_code, 401)
        manual = get(manual_key)
        self.assertEqual(manual.json["period"], 30)
        self.assertEqual(manual.headers["Cache-Control"], "no-store")
        verified = post("/login/totp", {"code": pyotp.TOTP(manual.json["secret"]).now()}, pending.json["csrf"])
        self.assertEqual(verified.json["user"], "teacher")
        self.assertEqual(get(manual_key).status_code, 403)
        token = verified.json["csrf"]
        preview = post("/api/orders/preview", FORM, token).json["preview_id"]
        self.assertEqual(self.broker.submitted, [])
        submit = post("/api/orders", {"preview_id": preview, "confirm": True}, token)
        self.assertEqual(submit.status_code, 201)
        cancel_path = f"/api/orders/{ORDER_ID}/cancel"
        cancel_preview = post(cancel_path + "/preview", {}, token).json["preview_id"]
        self.assertEqual(self.broker.canceled, [])
        self.assertEqual(post(cancel_path, {"preview_id": cancel_preview, "confirm": True}, token).status_code, 200)
        self.assertEqual(self.broker.canceled, [ORDER_ID])
        self.assertEqual(self.store.audit(limit=1)[0]["actor"], "teacher")

    def test_waitress_accepts_https_headers_from_the_loopback_proxy(self):
        public_ip = "8.8.8.8"
        settings = Settings.from_env({**ENV, "PAPERTOOL_PUBLIC_IP": public_ip,
                                      "PAPERTOOL_DATA_DIR": str(self.settings.database.parent)})
        app = create_app(settings, broker=self.broker)
        server = create_server(app, **{**server_options(settings), "port": 0})
        worker = Thread(target=server.run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.task_dispatcher.shutdown)
        self.addCleanup(server.close)

        def session_info(headers):
            conn = HTTPConnection("127.0.0.1", int(server.effective_port), timeout=3)
            try:
                conn.request("GET", "/api/session", headers=headers)
                response = conn.getresponse()
                return response.status, response.getheader("Set-Cookie", "")
            finally:
                conn.close()

        self.assertEqual(session_info({"Host": public_ip})[0], 400)
        status, cookie = session_info({"Host": public_ip, "X-Forwarded-Proto": "https",
                                       "X-Forwarded-For": "192.0.2.12",
                                       "X-Forwarded-Host": "untrusted.invalid"})
        self.assertEqual(status, 200)
        self.assertIn("; Secure", cookie)
        self.assertNotIn("; Secure", session_info({})[1])

    def test_missing_csrf_and_foreign_origin_are_rejected(self):
        self.set_actor()
        p = self.client.post("/api/orders/preview", json=FORM)
        self.assertEqual(p.status_code, 403)
        p = self.client.post("/api/orders/preview", json=FORM, headers={"X-CSRF-Token":"test-token", "Origin":"https://wrong.invalid"})
        self.assertEqual(p.status_code, 403)

    def test_concurrent_password_hashes_are_bounded(self):
        auth = self.app.extensions["auth"]
        csrf = self.client.get("/api/session").json["csrf"]
        auth.password_slot.acquire()
        try:
            response = self.post("/login", {"username": "student", "password": "offline-test-password"}, csrf)
            self.assertEqual(response.status_code, 429)
        finally:
            auth.password_slot.release()

    def test_oversized_market_crypto_or_numeric_garbage_never_reach_broker(self):
        self.set_actor()
        for change in ({"qty":"1.01"}, {"limit_price":"1000.01"}, {"symbol":"BTC/USD"},
                       {"type":"market"}, {"time_in_force":"gtc"}, {"qty":"NaN"}, {"limit_price":"1.001"}):
            self.assertEqual(self.preview({**FORM, **change}).status_code, 400)
        self.assertEqual(self.broker.submitted, [])
        self.assertEqual(len(self.store.audit()), 7)
        self.assertEqual(self.preview({**FORM, "limit_price":"1000"}).status_code, 200)

    def test_buy_minimum_is_checked_during_preview(self):
        self.set_actor()
        refused = self.preview({**FORM, "qty": "0.0005", "limit_price": "0.01"})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("至少 1 美元", refused.json["error"])
        record = self.store.audit()[0]
        self.assertEqual((record["action"], record["result"], record["submitted"]), ("order_preview", "failed", 0))
        self.assertEqual(self.broker.submitted, [])

    def test_buy_at_minimum_and_small_sell_remain_valid(self):
        self.set_actor()
        minimum_buy = self.preview({**FORM, "qty": "0.01", "limit_price": "100"})
        self.assertEqual(minimum_buy.status_code, 200)
        self.assertEqual(Decimal(minimum_buy.json["notional"]), Decimal("1"))
        small_sell = self.preview({**FORM, "side": "sell", "qty": "0.0005", "limit_price": "0.17"})
        self.assertEqual(small_sell.status_code, 200)
        self.assertEqual(self.broker.submitted, [])

    def test_preview_only_and_confirm_once(self):
        self.set_actor()
        p = self.preview()
        self.assertEqual(p.status_code, 200)
        self.assertEqual(Decimal(p.json["notional"]), Decimal("115.5"))
        self.assertEqual(self.broker.submitted, [])
        payload = {"preview_id": p.json["preview_id"], "confirm": True}
        self.assertEqual(self.post("/api/orders", {**payload, "qty":"2"}).status_code, 400)
        self.assertEqual(self.post("/api/orders", payload).json["id"], ORDER_ID)
        self.assertEqual(self.post("/api/orders", payload).status_code, 409)
        self.assertEqual(self.preview().status_code, 409)
        self.assertEqual(len(self.broker.submitted), 1)
        recorded = list(reversed(self.store.audit()))
        self.assertEqual([item["action"] for item in recorded[:3]], ["order_preview", "order_submit", "order_submit"])
        self.assertEqual([item["submitted"] for item in recorded[:3]], [0, 0, 1])
        self.assertEqual(self.store.history()[-1]["reason"], "after_order")

    def test_expired_or_other_user_preview_is_refused(self):
        self.set_actor()
        p = self.preview().json
        self.set_actor("someone_else")
        data = {"preview_id":p["preview_id"], "confirm":True}
        self.assertEqual(self.post("/api/orders", data).status_code, 409)
        self.set_actor()
        with self.store.connect() as conn:
            conn.execute("UPDATE previews SET expires=0")
        self.assertEqual(self.post("/api/orders", data).status_code, 409)
        self.assertEqual(self.broker.submitted, [])

    def test_unknown_submission_keeps_symbol_reserved(self):
        self.set_actor()
        p = self.preview().json
        self.broker.submit_error = BrokerError(None, "timeout")
        response = self.post('/api/orders', {"preview_id":p["preview_id"], "confirm":True})
        self.assertEqual(response.status_code, 502)
        self.assertTrue(self.store.reservation("AAPL"))
        self.assertEqual(self.preview().status_code, 409)
        self.assertEqual(len(self.broker.submitted), 1)

    def test_cancel_needs_preview_and_history_shows_order(self):
        self.set_actor()
        order = self.preview().json
        self.post('/api/orders', {"preview_id":order["preview_id"], "confirm":True})
        cancel_path = f"/api/orders/{ORDER_ID}/cancel"
        self.assertEqual(self.post(cancel_path, {"confirm":True}).status_code, 400)
        p = self.post(cancel_path + "/preview", {}).json
        self.assertEqual(self.broker.canceled, [])
        self.assertEqual(self.post(cancel_path, {"preview_id":p["preview_id"], "confirm":True}).status_code, 200)
        history = self.client.get('/api/orders?status=closed&symbol=AAPL&side=buy&state=canceled').json
        self.assertEqual(history["rows"][0]["id"], ORDER_ID)
        self.assertEqual(self.broker.canceled, [ORDER_ID])
        self.assertEqual(self.store.history()[-1]["reason"], "after_cancel")

    def test_snapshots_and_watchlist_persist_without_fake_zero_on_failure(self):
        capture_snapshot(self.store, self.broker, "startup")
        self.broker.account_error = BrokerError(503, "upstream unavailable")
        capture_snapshot(self.store, self.broker, "scheduled")
        self.store.remove_symbol("AAPL")
        other = Store(self.settings.database, self.settings.symbols)
        self.assertNotIn("AAPL", [item["symbol"] for item in other.watchlist()])
        records = other.history()
        self.assertEqual(records[0]["equity"], "101000")
        self.assertIsNone(records[1]["equity"])
        self.assertIn("503", records[1]["error"])
        failed = self.client.get("/api/health")
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json["equity"], "NOT COLLECTED")

    def test_hourly_thresholds_utc_boundary_and_review_is_local(self):
        engine = HourStrategy(self.store)
        def tick(price, minute):
            return engine.on_trade(price, datetime(2026, 12, 3, 2, minute, tzinfo=timezone.utc).isoformat())
        tick("100", 0)
        tick("101", 1)
        self.assertEqual(self.store.signals(), [])
        tick("104", 2)
        tick("103.74", 3)   # exactly 0.25% off the high
        self.assertEqual([item["rule"] for item in self.store.signals()], ["btc_hour_gain"])
        tick("103.7", 4)
        tick("103.6", 5)
        self.assertEqual(len(self.store.signals()), 2)
        engine.on_trade("1", "2026-12-03T03:00:00Z")
        self.assertEqual(engine.hour.hour, 3)
        self.set_actor()
        row = self.store.signals()[0]
        result = self.post(f"/api/strategies/{row['id']}/review", {"decision":"confirmed"})
        self.assertEqual(result.json["state"], "confirmed")
        self.assertEqual(self.broker.submitted, [])
        self.assertEqual(self.store.audit()[0]["submitted"], 0)

    def test_btc_sell_means_eth_buy_and_fill_is_deduplicated(self):
        fill = {"symbol": "BTCUSD", "side": "sell", "id": "first-fill", "qty": "0.004"}
        inverse_signal(self.store, fill)
        inverse_signal(self.store, fill)
        inverse_signal(self.store, {**fill, "side": "buy", "id": "second-fill"})
        rows = {r["id"]: r["side"] for r in self.store.signals()}
        self.assertEqual(rows, {"eth_inverse:first-fill":"buy", "eth_inverse:second-fill":"sell"})


if __name__ == "__main__":
    unittest.main()
