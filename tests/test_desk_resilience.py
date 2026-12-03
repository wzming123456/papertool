from decimal import Decimal
from pathlib import Path
from sqlite3 import OperationalError
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from papertool.risk import Orders
from papertool.store import Store
from papertool.strategies import Background


class OrderSnapshotTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(folder) / "test.db")
        self.broker = Mock()
        self.broker.orders.return_value = []
        self.order = {"id": "test-order", "symbol": "AAPL", "side": "buy",
                      "qty": "1", "limit_price": "100", "status": "new"}
        self.broker.submit.return_value = self.order
        self.broker.order.return_value = self.order
        settings = SimpleNamespace(symbols=("AAPL",), max_qty=Decimal("1"), max_notional=Decimal("1000"))
        self.desk = Orders(settings, self.store, self.broker)

    def test_submit_retains_upstream_acceptance_when_snapshot_write_fails(self):
        preview = self.desk.preview("student", self.order)
        with patch.object(self.store, "save_snapshot", side_effect=OperationalError), self.assertLogs(
                "papertool.risk", level="ERROR"):
            result = self.desk.submit("student", {"preview_id": preview["preview_id"], "confirm": True})

        self.assertEqual(result["id"], self.order["id"])
        self.assertTrue(result["snapshot_warning"])
        self.assertEqual(self.store.audit()[0]["result"], "accepted")
        self.assertEqual(self.broker.submit.call_count, 1)

    def test_cancel_retains_upstream_acceptance_when_snapshot_write_fails(self):
        order_id = self.order["id"]
        preview = self.desk.preview_cancel("student", order_id)
        with patch.object(self.store, "save_snapshot", side_effect=OperationalError), self.assertLogs(
                "papertool.risk", level="ERROR"):
            result = self.desk.cancel("student", order_id, {"preview_id": preview["preview_id"], "confirm": True})

        self.assertEqual(result["order_id"], order_id)
        self.assertEqual(result["status"], "cancel_requested")
        self.assertTrue(result["snapshot_warning"])
        self.assertEqual(self.store.audit()[0]["result"], "requested")
        self.broker.cancel.assert_called_once_with(order_id)


class FillPollingTests(TestCase):
    def test_polling_recovers_after_an_invalid_fill_id(self):
        with TemporaryDirectory() as folder:
            store = Store(Path(folder) / "test.db")
            broker = Mock()
            broker.fills.side_effect = [
                [{"symbol": "BTC/USD", "side": "buy", "id": None}],
                [{"symbol": "BTC/USD", "side": "sell", "id": "corrected-fill"}],
            ]
            worker = Background(SimpleNamespace(strategies=True), store, broker)
            worker.stop = Mock()
            worker.stop.is_set.side_effect = [False, False, True]

            with patch.object(worker, "set_state", wraps=worker.set_state) as update:
                worker.fill_history()

            self.assertEqual(update.call_args_list, [
                call(fills="retrying", fills_error="成交返回数据缺少必要字段。"),
                call(fills="online", fills_error=None),
            ])
            self.assertEqual([args.kwargs["cursor"] for args in broker.fills.call_args_list], [None, None])
            self.assertEqual(store.metadata("strategy_fill_cursor", ""), "corrected-fill")
            self.assertEqual([(item["id"], item["side"]) for item in store.signals()],
                             [("eth_inverse:corrected-fill", "buy")])
