import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import aiohttp

from database import Database
from market import DATASET_COINS, WINDOW_SECONDS
from ml.collect import DAY, PublicData, contract, reconcile_markets


NOW = 1_699_999_200  # UTC quarter-hour boundary


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat()


def listing(coin, start, *, status="finalized", result="yes"):
    return dict(ticker=f"KX{coin}15M-{start}", open_time=iso(start),
                close_time=iso(start + WINDOW_SECONDS), status=status, result=result, floor_strike="100")


class MarketCatchupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.api = PublicData(None, "unused")

    async def test_restart_repairs_missing_and_unsettled_without_inventing_snapshots(self):
        recent, missing = NOW - DAY, NOW - 2 * WINDOW_SECONDS
        known = [contract(listing(coin, start), coin) for coin in DATASET_COINS
                 for start in range(recent, NOW, WINDOW_SECONDS)
                 if (coin, start) != ("BTC", missing)]
        for record in known:
            if (record["coin"], record["open_ts"]) == ("BTC", missing + WINDOW_SECONDS):
                record.update(status="closed", result=None)
        await self.db.save_dataset(known, [])
        self.api.get = AsyncMock(return_value={"markets": [
            listing("BTC", missing, result="no"), listing("BTC", missing + WINDOW_SECONDS),
            listing("BTC", NOW), listing("BTC", recent - WINDOW_SECONDS)]})

        self.assertEqual(await reconcile_markets(self.db, self.api, NOW + 600), 0)
        self.api.get.assert_awaited_once_with("/markets", series_ticker="KXBTC15M", limit=200,
                                              min_close_ts=missing - 1, max_close_ts=NOW + 1)
        stats = await self.db.dataset_stats()
        self.assertEqual((stats["contracts"], stats["labeled"], stats["coverage"]), (384, 384, []))
        async with self.db._transaction() as conn:
            row = await conn.execute_fetchall("SELECT result FROM markets WHERE ticker=?", (f"KXBTC15M-{missing}",))
            self.assertEqual(row[0][0], "no")

        self.api.get.reset_mock()
        await reconcile_markets(self.db, self.api, NOW + 899)
        self.api.get.assert_not_awaited()

    async def test_partial_series_outage_leaves_other_series_independent_and_retries(self):
        async def fetch(path, **params):
            if params["series_ticker"] == "KXBTC15M":
                raise aiohttp.ClientConnectionError("temporarily unavailable")
            return {"markets": [listing(params["series_ticker"][2:5], NOW - WINDOW_SECONDS, status="closed")]}

        self.api.get = AsyncMock(side_effect=fetch)
        with self.assertLogs("ml.collect", "ERROR"):
            await reconcile_markets(self.db, self.api, NOW)
        self.assertEqual(self.api.get.await_count, 4)
        stats = await self.db.dataset_stats()
        self.assertEqual((stats["contracts"], stats["labeled"]), (3, 0))

        async def recovered(path, **params):
            return {"markets": [listing(params["series_ticker"][2:5], NOW - WINDOW_SECONDS)]}

        self.api.get.side_effect = recovered
        await reconcile_markets(self.db, self.api, NOW)
        self.assertEqual((await self.db.dataset_stats())["labeled"], 4)

    async def test_older_repair_rotates_after_unlisted_windows_and_skips_archive(self):
        cutoff, first, next_gap = NOW - 10 * DAY, NOW - 5 * DAY, NOW - 3 * DAY
        for coin in DATASET_COINS:
            await self.db.save_spot_windows(coin, [
                dict(window_start=ts, spot_open=90, spot_high=100, spot_low=85, spot_close=96)
                for ts in (cutoff - DAY, first, next_gap)
            ])
        calls = []

        async def fetch(path, **params):
            if path == "/historical/cutoff":
                return {"market_settled_ts": iso(cutoff)}
            self.assertEqual(path, "/markets")
            left = params["min_close_ts"] + 1
            right = params["max_close_ts"] - 1
            calls.append((left, right))
            self.assertLessEqual(right - left, DAY)
            if left != next_gap:  # No official market for the earlier spot observation.
                return {"markets": []}
            return {"markets": [listing(params["series_ticker"][2:5], left)]}

        self.api.get = fetch
        cursor = await reconcile_markets(self.db, self.api, NOW)
        self.assertEqual(cursor, first + DAY)
        self.assertEqual(calls[:4], [(NOW - DAY, NOW)] * 4)
        self.assertEqual(calls[4:], [(first, first + DAY)] * 4)
        calls.clear()
        cursor = await reconcile_markets(self.db, self.api, NOW, cursor)
        self.assertEqual(calls[:4], [(NOW - DAY, NOW)] * 4)
        self.assertEqual(calls[4:], [(next_gap, next_gap + DAY)] * 4)
        self.assertEqual(cursor, next_gap + DAY)
        self.assertEqual((await self.db.dataset_stats())["labeled"], 4)
        self.assertEqual(await reconcile_markets(self.db, self.api, NOW, cursor), 0)

    async def test_one_unexpected_contract_does_not_mask_other_valid_listings(self):
        row = listing("BTC", NOW - WINDOW_SECONDS)
        self.api.get = AsyncMock(side_effect=[{"markets": [{}, row]}] + [{"markets": []}] * 3)
        with self.assertLogs("ml.collect", "WARNING"):
            await reconcile_markets(self.db, self.api, NOW)
        self.assertEqual(await self.db.resolved_market_windows(NOW - DAY, NOW), {("BTC", NOW - WINDOW_SECONDS)})
