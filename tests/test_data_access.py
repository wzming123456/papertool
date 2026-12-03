from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from papertool.broker import Broker, BrokerError
from papertool.config import Settings
from papertool.store import Conflict, Store


class QuoteTests(TestCase):
    def setUp(self):
        settings = Settings.from_env({
            "ALPACA_API_KEY_ID": "test-key",
            "ALPACA_API_SECRET_KEY": "test-secret",
            "APP_SECRET": "test-only-app-secret-not-for-production",
        })
        self.broker = Broker(settings)

    def test_malformed_snapshot_reports_broker_error(self):
        for snapshot in (None, [], {"latestQuote": []}, {"latestQuote": "invalid"}):
            with self.subTest(snapshot=snapshot), patch.object(self.broker, "request", return_value=snapshot):
                with self.assertRaisesRegex(BrokerError, "行情响应格式无效"):
                    self.broker.quote("AAPL")

    def test_missing_latest_quote_reports_unavailable(self):
        with patch.object(self.broker, "request", return_value={"latestQuote": None}):
            with self.assertRaisesRegex(BrokerError, "没有返回该标的的最新报价"):
                self.broker.quote("AAPL")

    def test_valid_snapshot_preserves_quote_and_daily_bar(self):
        quote = {"bp": "101.20", "ap": "101.25"}
        daily = {"o": "100", "h": "102", "l": "99", "c": "101.25"}
        with patch.object(self.broker, "request", return_value={"latestQuote": quote, "dailyBar": daily}):
            self.assertEqual(self.broker.quote("AAPL"), {
                "symbol": "AAPL", "quote": quote, "daily": daily, "feed": "iex",
            })


class PreviewTests(TestCase):
    def test_concurrent_confirmations_consume_preview_only_once(self):
        with TemporaryDirectory() as folder:
            store = Store(Path(folder) / "test.db")
            payload = {"symbol": "AAPL", "qty": "1", "limit_price": "100"}
            preview_id = store.preview("student", "submit", payload)
            ready = Barrier(2)

            def confirm():
                ready.wait(timeout=5)
                try:
                    return store.consume_preview(preview_id, "student", "submit")
                except Conflict:
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(confirm)
                second = pool.submit(confirm)
                results = [first.result(timeout=15), second.result(timeout=15)]

            self.assertCountEqual(results, [payload, None])
