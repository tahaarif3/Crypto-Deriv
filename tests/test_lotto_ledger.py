import asyncio
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from database import Database
from fee_engine import LOTTO_MAX_RISK_USD, lotto_plan, order_fee


class LottoEconomicsTests(unittest.TestCase):
    def test_sixteen_cent_example_is_all_in_and_separates_return_measures(self):
        plan = lotto_plan(16, False)
        self.assertEqual(plan.contracts, 13)
        self.assertEqual(plan.principal_usd, D("2.08"))
        self.assertEqual(plan.entry_fee_usd, D(".26"))
        self.assertEqual(plan.all_in_usd, D("2.34"))
        self.assertEqual(plan.gross_payout_usd, D(13))
        self.assertEqual(plan.gross_payout_multiple, D("6.25"))
        self.assertEqual((plan.win.gross, plan.win.net), (D("10.92"), D("10.66")))
        self.assertEqual((plan.loss.gross, plan.loss.net), (D("-2.08"), D("-2.34")))
        self.assertEqual(plan.win.fees, plan.entry_fee_usd)
        self.assertEqual(plan.loss.fees, plan.entry_fee_usd)
        self.assertEqual(plan.net_roi_pct, D(100) * D("10.66") / D("2.34"))

    def test_split_cash_recovery_whole_contracts_and_settlement(self):
        plan = lotto_plan(16, False)
        for price, expected_proceeds in ((50, D("2.88")), (55, D("3.18"))):
            part = plan.split_exits[price]
            self.assertEqual((part.sold, part.held), (6, 7))
            self.assertEqual(part.sale_fee_usd, D(".12"))
            self.assertEqual(part.cash_recovered_usd, expected_proceeds)
            self.assertEqual(part.unrecovered_usd, 0)
            self.assertEqual(part.loss.net, expected_proceeds - plan.all_in_usd)
            self.assertEqual(part.win.net, part.loss.net + 7)
        expensive = lotto_plan(23, False)
        self.assertEqual(expensive.contracts, 9)
        self.assertEqual(expensive.split_exits[50].unrecovered_usd, D(".33"))
        self.assertEqual(expensive.split_exits[55].loss.net, D("-.13"))

    def test_largest_affordable_quantity_for_each_fee_tier(self):
        for gold in (True, False):
            for entry in map(D, (".01", "5", "12.5", "16", "19.99", "24", "99.99")):
                with self.subTest(gold=gold, entry=entry):
                    plan = lotto_plan(entry, gold)
                    larger = plan.contracts + 1
                    self.assertLessEqual(plan.all_in_usd, LOTTO_MAX_RISK_USD)
                    self.assertGreater(larger * entry / 100 + order_fee(larger, entry, gold),
                                       LOTTO_MAX_RISK_USD)
                    self.assertEqual(plan.loss.net, -plan.all_in_usd)
        self.assertEqual(lotto_plan(16, True).entry_fee_usd, D(".22"))

    def test_ask_depth_can_reduce_to_one_whole_contract(self):
        thin = lotto_plan(16, False, max_contracts=3)
        self.assertEqual(thin.contracts, 3)
        self.assertEqual((thin.split_exits[50].sold, thin.split_exits[50].held), (1, 2))
        one = lotto_plan(16, False, max_contracts=1)
        self.assertEqual(one.contracts, 1)
        self.assertEqual(one.split_exits, {})
        for invalid in (0, -1, D("0.99")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                lotto_plan(16, False, max_contracts=invalid)


class LottoReservationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "test.sqlite3"
        self.db, self.peer = Database(path), Database(path)
        for db in (self.db, self.peer):
            await db.open()
            self.addAsyncCleanup(db.close)

    async def test_workers_and_restart_share_key_but_not_fade_cooldown(self):
        ticker = "KXETH15M-WINDOW"
        fade = await self.db.reserve_alert("ETH", 900, "Down", ticker, 4, 47, now=90)
        self.assertIsNotNone(fade)
        ids = await asyncio.gather(
            self.db.reserve_lotto_alert(ticker, "Down"),
            self.peer.reserve_lotto_alert(ticker.lower(), "down"),
        )
        alert_id, = [value for value in ids if value is not None]
        await self.db.close()
        await self.db.open()
        self.assertIsNone(await self.db.reserve_lotto_alert(ticker, "Down"))
        self.assertIsNotNone(await self.db.reserve_lotto_alert(ticker, "Up"))
        self.assertIsNotNone(await self.db.reserve_lotto_alert(ticker + "B", "Down"))
        await self.db.mark_lotto_sent(alert_id, 100)
        await self.db.mark_lotto_sent(alert_id, 100)
        with self.assertRaises(ValueError):
            await self.db.mark_lotto_sent(alert_id, 101)
        await self.db.release_lotto_alert(alert_id)
        self.assertFalse(await self.db.lotto_alert_allowed(ticker, "Down"))
        self.assertIsNone((await self.db.get_alert(fade))["message_id"])
        self.assertEqual((await self.db.metrics())["sent"], 0)

    async def test_only_definitive_rejection_allows_retry(self):
        ticker = "KXBTC15M-WINDOW"
        rejected = await self.db.reserve_lotto_alert(ticker, "Up")
        await self.db.release_lotto_alert(rejected)
        self.assertTrue(await self.db.lotto_alert_allowed(ticker, "Up"))
        retry = await self.peer.reserve_lotto_alert(ticker, "Up")
        self.assertNotEqual(retry, rejected)
        # A delayed rejection callback for the first attempt cannot release its successor.
        await self.db.release_lotto_alert(rejected)
        await self.peer.mark_lotto_ambiguous(retry)
        await self.peer.close()
        await self.peer.open()
        await self.db.release_lotto_alert(retry)
        self.assertIsNone(await self.peer.reserve_lotto_alert(ticker, "Up"))
        await self.peer.mark_lotto_sent(retry, 102)
        await self.peer.mark_lotto_ambiguous(retry)
        self.assertFalse(await self.db.lotto_alert_allowed(ticker, "Up"))
