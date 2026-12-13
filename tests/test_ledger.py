import asyncio
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from database import Database
from fee_engine import (
    execution_plan,
    invalidation_price,
    order_fee,
    position_size,
    trade_pnl,
)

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

    def test_exact_risk_limit(self):
        self.assertEqual(position_size("29.25", "2.50", False), 8)
        self.assertEqual(position_size("29.26", "2.50", False), 6)
        self.assertEqual(position_size(52, "2.50", False), 4)
        self.assertEqual(position_size(52, "2.15", False), 0)
        self.assertEqual(trade_pnl(8, 26, 0, False, settlement=True).net, D("-2.24"))
        with self.assertRaises(ValueError):
            trade_pnl(8, 26, 42, False, settlement=True)

    @staticmethod
    def plan(**overrides):
        values = {"entry_cents": 47, "max_risk_usd": "2.50", "gold": False, "anchor_bid_cents": 55,
                      "remaining_seconds": 525, "spread_cents": 2, "bid_depth": 4}
        return execution_plan(**(values | overrides))

    def test_planned_sale_split_stop_and_independent_expected_value(self):
        result = self.plan()
        self.assertIsNotNone(result.plan, result.reason)
        plan = result.plan
        self.assertEqual(plan.contracts, 4)
        self.assertEqual(plan.entry_fee_usd, D(".08"))
        self.assertEqual(plan.all_in_usd, D("1.96"))
        self.assertEqual(plan.targets[17].net, D(".52"))
        self.assertEqual(plan.stop_cents, D(41))
        self.assertEqual(plan.stop_pnl.net, D("-.40"))
        self.assertEqual(plan.hybrid_loss.net, D("-.72"))
        self.assertEqual(plan.hybrid_win.net, D("1.28"))
        self.assertEqual(plan.anchor_probability, D(".55"))
        self.assertEqual(plan.settlement_ev_usd, D(".24"))
        self.assertEqual(plan.convergence_pnl.net, D(".16"))

    def test_rejects_inadequate_exit_depth_or_edge(self):
        for options, reason in [
            ({"bid_depth": "3.99"}, "depth"),
            ({"anchor_bid_cents": 49}, "settlement EV"),  # Pays the buy fee only.
            ({"anchor_bid_cents": 51}, "convergence"),   # Exactly covers round-trip fees.
            ({"spread_cents": "2.01"}, "spread"),
            ({"remaining_seconds": "239.999"}, "240"),
            ({"max_risk_usd": "1.95"}, "cap"),
        ]:
            with self.subTest(options=options):
                result = self.plan(**options)
                self.assertIsNone(result.plan)
                self.assertIn(reason, result.reason)
        self.assertIsNotNone(self.plan(anchor_bid_cents="51.01").plan)

    def test_stop_tightens_with_time_and_accommodates_wider_spreads(self):
        for spread in (D(".25"), D("1"), D("1.75"), D("2")):
            levels = [invalidation_price("47.25", seconds, spread)
                      for seconds in (810, 735, 600, 390, 330, 240)]
            self.assertEqual(levels, sorted(levels))
            self.assertLess(levels[0], levels[-1])
            self.assertLessEqual(invalidation_price(47, 600, 2), invalidation_price(47, 600, spread))
            for level in levels:
                self.assertEqual((D("47.25") - level) % 1, 0)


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

    async def test_restart_atomic_cooldown_and_decision(self):
        async def reserve(db, side, now):
            return await db.reserve_alert("BTC", 900, side, "BTC-WIN", 8, 25, now=now)
        other = Database(self.path)
        await other.open()
        self.addAsyncCleanup(other.close)
        results = await asyncio.gather(reserve(self.db, "Down", 90), reserve(other, "Down", 90))
        alert_id, = [r for r in results if r is not None]
        await self.db.mark_sent(alert_id, 42)
        await self.db.close()
        await self.db.open()
        await self.db.observe_signal(None, now=100)
        await self.db.observe_signal(900, "BTC", "Down", now=101)
        self.assertFalse(await self.db.alert_allowed("BTC", 900, "Down", now=331))
        await self.db.observe_signal(900, "BTC", "Up", now=330)
        self.assertIsNone(await reserve(self.db, "Up", 330))
        self.assertIsNone(await reserve(self.db, "Up", 331))
        await self.db.observe_signal(900, now=331)
        await self.db.observe_signal(900, "BTC", "Up", now=332)
        flipped = await reserve(self.db, "Up", 332)
        self.assertIsNotNone(flipped)
        await self.db.mark_sent(flipped, 43)
        self.assertTrue(await self.db.skip_alert(flipped))
        self.assertFalse(await self.db.skip_alert(flipped))
        with self.assertRaises(ValueError):
            await self.db.log_trade("BTC", "Up", 6, 25, True, alert_id=flipped)
        self.assertEqual((await self.db.alert_for_message(42))["entry_cents"], D(25))
        self.assertEqual(len(await self.db.persistent_alerts(closing_after=899)), 2)
        self.assertEqual(await self.db.persistent_alerts(closing_after=900), [])
        args = ("BTC", "Down", 8, "25.35", True)
        id1, id2 = await asyncio.gather(
            self.db.log_trade(*args, alert_id=alert_id, request_id="abc"),
            other.log_trade(*args, alert_id=alert_id, request_id="abc"),
        )
        self.assertEqual(id1, id2)
        self.assertFalse(await self.db.skip_alert(alert_id))
        self.assertEqual((await self.db.metrics())["skipped"], 1)
        self.assertEqual(len(await self.db.history()), 1)

    async def test_opposite_onset_before_cooldown_survives_outage_and_restart(self):
        await self.db.reserve_alert("ETH", 900, "Down", "ETH-WIN", 6, 26, now=90)
        await self.db.observe_signal(900, "ETH", "Up", now=290)
        await self.db.observe_signal(None, now=311)
        await self.db.close()
        await self.db.open()
        await self.db.observe_signal(900, "ETH", "Up", now=331)
        self.assertFalse(await self.db.alert_allowed("ETH", 900, "Up", now=331))
        # A real neutral observation clears that run. The next matched tick is new.
        await self.db.observe_signal(900, now=332)
        await self.db.observe_signal(900, "ETH", "Up", now=333)
        self.assertTrue(await self.db.alert_allowed("ETH", 900, "Up", now=333))

    async def test_opposite_first_seen_across_outage_has_unknown_onset(self):
        await self.db.reserve_alert("ETH", 900, "Down", "ETH-WIN", 6, 26, now=90)
        await self.db.observe_signal(None, now=290)
        await self.db.observe_signal(900, "ETH", "Up", now=331)
        self.assertFalse(await self.db.alert_allowed("ETH", 900, "Up", now=331))
        await self.db.observe_signal(900, "ETH", "Down", now=332)
        await self.db.observe_signal(900, "ETH", "Up", now=333)
        self.assertTrue(await self.db.alert_allowed("ETH", 900, "Up", now=333))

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
