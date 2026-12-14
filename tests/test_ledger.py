import asyncio
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from database import Database
from fees import order_fee, trade_pnl

D = Decimal


class FeeTests(unittest.TestCase):
    def test_order_rounding_cap_and_subcent_price(self):
        self.assertEqual(order_fee(100, 90, True), D("1.45"))
        self.assertEqual(order_fee(100, 90, False), D("1.90"))
        self.assertEqual(order_fee(100, 50, False), D("2"))
        self.assertEqual(order_fee(2, 1, True), D(".03"))
        self.assertEqual(order_fee(1, 1, True) * 2, D(".04"))
        self.assertEqual(trade_pnl(6, "25.01", "42.05", False).gross, D("1.0224"))
        for invalid in ("Infinity", "NaN", "0", 100, ".001"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                order_fee(6, invalid, False)
        with self.assertRaises(ValueError):
            order_fee(1.5, 25, False)

    def test_settlement_fees(self):
        self.assertEqual(trade_pnl(8, 26, 0, False, settlement=True).net, D("-2.24"))
        with self.assertRaises(ValueError):
            trade_pnl(8, 26, 42, False, settlement=True)


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "ledger.db"
        self.db = Database(self.path)
        await self.db.open()
        self.addAsyncCleanup(self.db.close)

    async def test_partial_and_settlement_fills(self):
        trade_id = await self.db.log_trade("ETH", "Down", 8, 26, False)
        self.assertEqual((await self.db.metrics())["fees_paid"], D(".16"))
        await self.db.close_trade(trade_id, contracts=4, exit_cents=43, request_id="sell")
        await self.db.close_trade(trade_id, contracts=4, exit_cents=43, request_id="sell")
        position = await self.db.get_trade(trade_id)
        self.assertEqual(position["status"], "partial")
        self.assertEqual(position["remaining"], 4)
        self.assertEqual((await self.db.metrics())["completed"], 0)
        with self.assertRaises(ValueError):
            await self.db.close_trade(trade_id, contracts=5, settled_win=True)
        await self.db.close_trade(trade_id, settled_win=False, request_id="settle")
        await self.db.close_trade(trade_id, settled_win=False, request_id="settle")
        position, = await self.db.history()
        self.assertEqual((position["status"], position["net"]), ("closed", D("-.60")))
        self.assertEqual((await self.db.metrics(sample=True))["average_loser"], D("-.60"))

    async def test_journal_decisions_survive_restart_and_repeated_interactions(self):
        logged = await self.db.reserve_scalp("SOL", 900, "Down", "SOL-WIN", 8, 25, "FLIP", now=90)
        skipped = await self.db.reserve_scalp("XRP", 900, "Up", "XRP-WIN", 6, 26, "SURGE", now=91)
        await self.db.mark_sent(logged, 42, now=92)
        await self.db.mark_sent(skipped, 43, now=93)
        await self.db.close()
        await self.db.open()

        self.assertTrue(await self.db.skip_alert(skipped))
        self.assertFalse(await self.db.skip_alert(skipped))
        with self.assertRaises(ValueError):
            await self.db.log_trade("XRP", "Up", 6, 26, True, alert_id=skipped)
        self.assertEqual((await self.db.alert_for_message(42))["entry_cents"], D(25))
        self.assertEqual(len(await self.db.persistent_alerts(closing_after=899)), 2)
        self.assertEqual(await self.db.persistent_alerts(closing_after=900), [])
        peer = Database(self.path)
        await peer.open()
        self.addAsyncCleanup(peer.close)
        args = ("SOL", "Down", 8, "25.35", True)
        ids = await asyncio.gather(
            self.db.log_trade(*args, alert_id=logged, request_id="abc"),
            peer.log_trade(*args, alert_id=logged, request_id="abc"),
        )
        self.assertEqual(ids[0], ids[1])
        self.assertFalse(await self.db.skip_alert(logged))
        self.assertEqual((await self.db.metrics())["skipped"], 1)
        self.assertEqual(len(await self.db.history()), 1)
        xrp = await self.db.log_trade("xrp", "up", 1, 49, False, settled_win=True)
        self.assertEqual((await self.db.get_trade(xrp))["coin"], "XRP")

    async def test_sample_limit_and_historic_tiers(self):
        first = await self.db.log_trade("BTC", "Up", 100, 90, True)
        for i in range(100):
            await self.db.log_trade("BTC", "Down", 100, 90, i % 2 == 0, settled_win=True)
        await self.db.close_trade(first, settled_win=False)
        sample = await self.db.metrics(sample=True)
        self.assertEqual((sample["completed"], sample["wins"]), (100, 100))
        self.assertEqual(sample["net_standard"], D(810))
        self.assertEqual(sample["net_gold"], D(855))
        self.assertEqual(sample["net"], D("832.50"))
        self.assertEqual(sample["expectancy"], D("8.325"))
        self.assertEqual((await self.db.metrics())["completed"], 101)
        await self.db.set_config({"alerts_enabled": "false"})
        await self.db.set_config({"max_risk_usd": "2.00"})
        self.assertEqual(await self.db.get_config(), {"alerts_enabled": "false", "max_risk_usd": "2.00"})


if __name__ == "__main__":
    unittest.main()
