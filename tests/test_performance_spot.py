import asyncio
import time
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from database import Database
from market import Market, MarketScanner, Spot
from performance.spot import RETENTION_SECONDS, SpotRecorder


class RecordedSpotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.recorder = SpotRecorder(self.db)
        await self.recorder.setup()
        self.scanner = MarketScanner("")
        self.scanner.recorder = self.recorder
        self.start = int(time.time()) // 900 * 900 - 900
        self.opened = datetime.fromtimestamp(self.start, UTC)
        self.market = Market("XRP", "KXXRP15M-W", Decimal("0.7123"), self.opened,
                             self.opened + timedelta(minutes=15), Decimal(0))
        self.scanner._markets["XRP"] = self.market

    def tick(self, number, second, price=".7123"):
        stamp = self.opened + timedelta(seconds=second)
        return self.scanner._record_tick("XRP", Spot(Decimal(price), stamp), stamp, number)

    def beat(self, number, second):
        stamp = self.opened + timedelta(seconds=second)
        self.scanner._coinbase_message(dict(type="heartbeat", last_trade_id=number, product_id="XRP-USD",
                                            time=stamp.isoformat()), stamp)

    async def history(self, start=0, end=15):
        events, complete = await self.recorder.history(self.market.ticker, self.start + start, self.start + end)
        return [(round(e.ts - self.start, 6), e.kind, e.price) for e in events], complete

    async def test_intra_bucket_recross_equality_and_exact_real_closes(self):
        self.tick(80, 0)
        self.tick(81, .5, ".7125")
        self.tick(82, 1.234567, ".71229999")
        self.tick(83, 1.334567)
        self.tick(84, 4.9, ".7126")
        self.tick(85, 5, ".7121")
        self.tick(86, 7, ".7122")
        self.tick(87, 15, ".7124")
        events, complete = await self.history()
        self.assertTrue(complete)
        self.assertEqual(events, [
            (1.234567, "spot", Decimal(".71229999")),
            (1.334567, "spot", Decimal(".7123")),
            (4.9, "spot", Decimal(".7126")),
            (5, "close", Decimal(".7126")),
            (5, "spot", Decimal(".7121")),
            (7, "spot", Decimal(".7122")),
            (10, "close", Decimal(".7122")),
            (15, "spot", Decimal(".7124")),
        ])
        self.assertEqual((await self.history(5, 10))[0], events[5:7])

    async def test_gap_same_bucket_and_wrong_heartbeat_do_not_claim_coverage(self):
        self.tick(1, 0)
        self.tick(3, 3, ".7122")
        self.assertFalse(self.tick(3, 4))
        self.beat(4, 10)
        self.assertFalse((await self.history(3, 10))[1])
        self.beat(3, 10)
        self.assertFalse((await self.history(0, 10))[1])
        self.assertTrue((await self.history(3, 10))[1])
        self.assertEqual(await self.recorder.history("other", self.start, self.start + 10), ([], False))

    async def test_reload_keeps_partial_bucket_across_restart_and_flags_id_loss(self):
        self.tick(15, 0)
        self.tick(16, 1, ".7122")
        await self.recorder.flush()
        self.recorder = SpotRecorder(self.db)
        self.scanner.recorder = self.recorder
        await self.recorder.setup()
        self.scanner._reset_spot("XRP")
        self.tick(16, 1, ".7122")  # Repeated last_match on reconnect.
        self.tick(17, 4)
        self.tick(18, 6)
        events, complete = await self.history(0, 5)
        self.assertTrue(complete)
        self.assertEqual(events, [(1, "spot", Decimal(".7122")), (4, "spot", Decimal(".7123")),
                                  (5, "close", Decimal(".7123"))])
        self.scanner._reset_spot("XRP")
        self.tick(21, 12)
        self.beat(21, 16)
        self.assertFalse((await self.history())[1])

    async def test_rollover_during_quote_outage_and_graceful_shutdown(self):
        self.tick(1, 890)
        self.scanner._markets.clear()
        self.tick(2, 897, ".7122")
        self.tick(3, 901)
        worker = asyncio.create_task(self.recorder.run())
        await asyncio.sleep(0)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.recorder = SpotRecorder(self.db)
        events, complete = await self.history(890, 900)
        self.assertTrue(complete)
        self.assertEqual(events[-1], (900, "close", Decimal(".7122")))
        self.assertEqual(len(events), 3)

    async def test_retention_and_optional_hook_failure(self):
        self.tick(1, 0)
        self.tick(2, 5)
        with patch("performance.spot.time.time", return_value=self.start + RETENTION_SECONDS + 6):
            self.assertEqual(await self.history(0, 5), ([], False))
        with patch.object(self.recorder, "record", side_effect=RuntimeError), self.assertLogs("market", "ERROR"):
            self.assertTrue(self.tick(3, 7, ".713"))
        self.assertEqual(self.scanner._spots["XRP"].price, Decimal(".713"))


if __name__ == "__main__":
    unittest.main()
