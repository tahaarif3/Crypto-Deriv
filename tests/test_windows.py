import asyncio
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

from database import Database
from market import DATASET_COINS, WINDOW_SECONDS
from ml import windows

END = 1797192900
STEP = WINDOW_SECONDS


class MemoryWindows:
    def __init__(self):
        self.rows = {}
        self.inception = {}

    async def spot_window_inception(self, coin, start):
        self.inception[coin] = min(start, self.inception.get(coin, start))
        return self.inception[coin]

    async def missing_window_starts(self, coin, start, end):
        return [stamp for stamp in range(start, end, STEP) if (coin, stamp) not in self.rows]

    async def save_spot_windows(self, coin, candles):
        for candle in candles:
            self.rows[coin, candle["window_start"]] = candle


class CandleFeed:
    def __init__(self):
        self.requests = []
        self.missing = set()
        self.failed = set()

    async def get(self, url, *, granularity, start, end):
        coin = url.split("/")[-2].split("-")[0]
        left, right = (int(datetime.fromisoformat(ts).timestamp()) for ts in (start, end))
        self.requests.append((coin, granularity, left, right))
        if coin in self.failed:
            raise TimeoutError("unavailable")
        # Include prior and current candles as the public API may return extra rows.
        return [[stamp, 90, 110, 92, 106, 2] for stamp in range(right, left - 2 * STEP, -STEP)
                if (coin, stamp) not in self.missing]


class WindowsTests(unittest.IsolatedAsyncioTestCase):
    def test_candle_parser_rejects_bad_extrema_nonfinite_unrequested_and_conflicting_rows(self):
        wanted = {END - i * STEP for i in range(1, 8)}
        valid = [END - STEP, "93", "110", "100", "95", "3"]
        payload = [
            valid, valid.copy(), [END, 90, 110, 92, 106],
            [END - 2 * STEP, 0, 110, 92, 106],
            [END - 3 * STEP, 96, 110, 92, 106],
            [END - 4 * STEP, 90, 105, 92, 106],
            [END - 5 * STEP, 90, 110, "NaN", 106],
            [END - 6 * STEP, 90, "Infinity", 92, 106],
            [END - 7 * STEP, 90, 110, 92, 106], [END - 7 * STEP, 90, 110, 92, 104],
            None, ["bad timestamp", 90, 110, 92, 106],
        ]
        self.assertEqual(windows._candles(payload, wanted), [
            dict(window_start=END - STEP, spot_open=100, spot_high=110, spot_low=93, spot_close=95)
        ])
        with self.assertRaises(ValueError):
            windows._candles({"message": "upstream error"}, wanted)

    async def test_backfill_pages_completed_ranges_and_repairs_holes_without_listing_data(self):
        db, api = MemoryWindows(), CandleFeed()
        left = END - windows.PAGE_SECONDS - 2 * STEP
        api.missing.add(("BTC", left + STEP))
        with self.assertLogs("ml.windows", "WARNING"):
            added = await windows.backfill_windows(db, api, left, END)
        self.assertEqual(added, {"BTC": 289, "ETH": 290, "SOL": 290, "XRP": 290})
        self.assertTrue(all(granularity == 900 and lo < hi <= END and hi - lo <= windows.PAGE_SECONDS
                            for _, granularity, lo, hi in api.requests))
        self.assertFalse(any(stamp >= END or stamp < left for _, stamp in db.rows))
        self.assertEqual(db.inception, dict.fromkeys(DATASET_COINS, left))
        api.missing.clear()
        api.requests.clear()
        self.assertEqual(await windows.backfill_windows(db, api, left, END), {"BTC": 1, "ETH": 0, "SOL": 0, "XRP": 0})
        self.assertEqual(api.requests, [("BTC", 900, left + STEP, left + 2 * STEP)])
        api.requests.clear()
        self.assertEqual(await windows.backfill_windows(db, api, left, END), dict.fromkeys(DATASET_COINS, 0))
        self.assertEqual(api.requests, [])

    async def test_backfill_rejects_open_window_and_one_coin_failure_preserves_other(self):
        db, api = MemoryWindows(), CandleFeed()
        api.failed.add("BTC")
        with patch("ml.windows.time.time", return_value=END + 3):
            for start, end in ((END - STEP, END + STEP), (END - 1, END), (END, END)):
                with self.assertRaises(ValueError):
                    await windows.backfill_windows(db, api, start, end)
            with self.assertRaises(TimeoutError):
                await windows.backfill_windows(db, api, END - 2 * STEP, END)
        self.assertEqual(db.inception["BTC"], END - 2 * STEP)
        self.assertEqual(set(db.rows), {(coin, END - i * STEP) for coin in ("ETH", "SOL", "XRP") for i in (1, 2)})

    async def test_worker_bootstraps_24h_after_grace_and_schedules_next_quarter(self):
        db, api = MemoryWindows(), CandleFeed()
        for delay, boundary in ((0, END - STEP), (5, END)):
            with self.subTest(delay=delay):
                stop = AsyncMock(side_effect=asyncio.CancelledError)
                with (patch("ml.windows.time.time", return_value=END + delay),
                      patch("ml.windows.asyncio.sleep", stop), self.assertRaises(asyncio.CancelledError)):
                    await windows._watch_coin(db, api, "BTC")
                self.assertEqual(max(stamp for _, stamp in db.rows), boundary - STEP)
                self.assertTrue(all(stamp < boundary for _, stamp in db.rows))
                stop.assert_awaited_once_with(boundary + STEP + windows.PUBLICATION_DELAY - END - delay)
        self.assertEqual(db.inception["BTC"], END - STEP - windows.DAY)

    async def test_worker_restarts_with_durable_old_gaps_but_fetches_latest_day_first(self):
        db, api = MemoryWindows(), CandleFeed()
        first = END - 8 * windows.DAY
        db.inception["ETH"] = first
        api.missing.add(("ETH", first))
        # Two worker cycles cover two historical pages, even with an unfilled first page.
        sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
        with (patch("ml.windows.time.time", return_value=END + 30),
              patch("ml.windows.asyncio.sleep", sleep), self.assertLogs("ml.windows", "WARNING"),
              self.assertRaises(asyncio.CancelledError)):
            await windows._watch_coin(db, api, "ETH")
        self.assertEqual(api.requests, [
            ("ETH", STEP, END - windows.DAY, END),
            ("ETH", STEP, first, first + windows.PAGE_SECONDS),
            ("ETH", STEP, first + windows.PAGE_SECONDS, first + 2 * windows.PAGE_SECONDS),
        ])
        self.assertIn(("ETH", END - STEP), db.rows)
        self.assertNotIn(("ETH", first), db.rows)
        self.assertIn(("ETH", first + windows.PAGE_SECONDS), db.rows)

    async def test_live_entrypoint_saves_three_coins_while_btc_request_is_blocked(self):
        db = Database(":memory:")
        await db.open()
        self.addAsyncCleanup(db.close)
        started, written = asyncio.Event(), {coin: asyncio.Event() for coin in ("ETH", "SOL", "XRP")}
        feed = CandleFeed()
        fetch = feed.get

        async def get(url, **params):
            if "/BTC-USD/" in url:
                started.set()
                await asyncio.Event().wait()
            return await fetch(url, **params)

        save = db.save_spot_windows
        async def observe_save(coin, candles):
            await save(coin, candles)
            written[coin].set()

        feed.get = get
        with (patch("ml.collect.PublicData", return_value=feed), patch.object(db, "save_spot_windows", observe_save),
              patch("ml.windows.time.time", return_value=END + 30)):
            running = asyncio.create_task(windows.track_windows(db))
            try:
                await asyncio.wait_for(asyncio.gather(started.wait(), *(saved.wait() for saved in written.values())), 3)
                for coin in written:
                    self.assertEqual(await db.missing_window_starts(coin, END - windows.DAY, END), [])
                self.assertEqual(await db.missing_window_starts("BTC", END - STEP, END), [END - STEP])
                async with db._transaction() as conn:
                    row = (await conn.execute_fetchall("SELECT * FROM spot_window_dataset WHERE coin='ETH' LIMIT 1"))[0]
                self.assertEqual((row["spot_open"], row["spot_high"], row["spot_low"], row["spot_close"],
                                  row["spot_direction"], row["kalshi_result"]), (92, 110, 90, 106, "up", None))
            finally:
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await running
