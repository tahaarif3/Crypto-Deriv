import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from unittest.mock import AsyncMock, patch

from config import collection_config, load_config
from database import Database
from market import Book, Market, Snapshot, Spot
from ml.collect import PublicData, backfill, contract, history_rows, live_rows, settle_due

START = 1797192900
END = START + 900


def dt(ts):
    return datetime.fromtimestamp(ts, UTC)


def listing(coin="BTC", status="finalized", result="yes"):
    return dict(ticker=f"KX{coin}15M-X", status=status, open_time=dt(START).isoformat(),
                close_time=dt(END).isoformat(), floor_strike=50000, result=result,
                settlement_ts=dt(END + 5).isoformat(), expiration_value="50007.98")


def snapshot():
    market = Market("BTC", "KXBTC15M-X", D(50000), dt(START), dt(END), D("11.2"),
                    Book(D(55), D(43), D("12.5"), D(70)), open_interest=D(6), last_price=D(54))
    spot = Spot(D("50002.03"), dt(START + 299), D(".012"), "sell", D(100), D(50001), D(50003))
    return Snapshot({"BTC": market}, {"BTC": spot}, {}, dt(START + 298))


class CollectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.open()
        self.addAsyncCleanup(self.db.close)

    async def query(self, sql):
        async with self.db._transaction() as conn:
            return [dict(row) for row in await conn.execute_fetchall(sql)]

    def test_standalone_config_and_bot_switch(self):
        with patch.dict(os.environ, {"DATABASE_PATH": ":memory:"}, clear=True):
            self.assertEqual(collection_config("absent.env")[1], ":memory:")
            os.environ.update(DISCORD_BOT_TOKEN="unused", DISCORD_SCALP_CHANNEL_ID="1", DISCORD_USER_ID="2")
            self.assertTrue(load_config("absent.env").ml_collection_enabled)
            os.environ["ML_COLLECTION_ENABLED"] = "off"
            self.assertFalse(load_config("absent.env").ml_collection_enabled)

    def test_four_asset_feed_preserves_original_ticker_dataset(self):
        snap = snapshot()
        markets = {coin: replace(snap.markets["BTC"], coin=coin, ticker=f"KX{coin}15M-X",
                                 book_time=dt(START + 298)) for coin in ("BTC", "ETH", "SOL", "XRP")}
        raw_spots = {coin: Spot(D(1), dt(START + 300)) for coin in markets}
        expanded = replace(snap, markets=markets, spots=raw_spots, dataset_spots=snap.spots, polled_at=dt(START + 300))
        contracts, samples = live_rows(expanded, START + 300)
        self.assertEqual([m["coin"] for m in contracts], ["BTC", "ETH"])
        btc, eth = samples
        self.assertEqual((btc["spot_usd"], btc["spot_volume_24h"], btc["book_ts"]), (50002.03, 100, START + 298))
        self.assertIsNone(eth["spot_usd"])
        self.assertIn("missing_spot", eth["quality"])

    async def test_live_data_numeric_fields_and_bucket_deduplication(self):
        for offset in (300.02, 302, 305):
            await self.db.save_dataset(*live_rows(snapshot(), START + offset))
        first, second = await self.query("SELECT * FROM snapshots ORDER BY observed_at")
        self.assertEqual((first["source"], first["bucket_ts"], first["observed_at"]),
                         ("live_5s", START + 300, START + 300.02))
        self.assertEqual(first["quality"], "ok")
        self.assertEqual((first["no_bid_cents"], first["yes_ask_cents"], first["spread_cents"]), (43, 57, 2))
        self.assertEqual((first["open_interest"], first["yes_depth"], first["market_volume"]), (6, 12.5, 11.2))
        self.assertEqual((first["spot_volume_24h"], first["last_size"], first["trade_side"]), (100, .012, "sell"))
        self.assertEqual(second["bucket_ts"], START + 305)
        self.assertIsNone((await self.query("SELECT result FROM markets"))[0]["result"])

    def test_stale_missing_and_closed_data(self):
        snap = snapshot()
        row = live_rows(snap, START + 320)[1][0]
        self.assertEqual(row["quality"], "stale_book,stale_spot")
        missing = replace(snap, spots={}, errors={"Coinbase": "down"})
        self.assertIn("missing_spot", live_rows(missing, START + 300)[1][0]["quality"])
        self.assertEqual(live_rows(snap, END), ([], []))

    async def test_finalized_labels_only_and_restart_safe_rechecks(self):
        await self.db.save_dataset(*live_rows(snapshot(), START + 300))
        api = PublicData(None, "unused")
        api.get = AsyncMock(side_effect=[{"market": listing(status="determined")}, {"market": listing()}])
        await settle_due(self.db, api, END-1)
        api.get.assert_not_called()
        await settle_due(self.db, api, END+1)
        self.assertEqual((await self.db.dataset_stats())["labeled"], 0)
        await settle_due(self.db, api, END+35)
        await self.db.save_dataset(*live_rows(snapshot(), START + 301))
        self.assertEqual(await self.db.pending_markets(END+60), [])
        market = (await self.query("SELECT * FROM markets"))[0]
        self.assertEqual((market["result"], market["settled_at"], market["settlement_price_usd"]),
                         ("yes", END + 5, 50007.98))
        self.assertIsNone(contract(listing(result="scalar"), "BTC")["result"])
        with self.assertRaises(ValueError):
            contract(listing(coin="ETH"), "BTC")

    async def test_candle_alignment_archive_format_and_repair(self):
        m = contract(listing(), "BTC")
        bars = [
            {"end_period_ts": START + 60, "yes_bid": {"close": "0.4510"},
             "yes_ask": {"close": "0.46"}, "open_interest": "80.3", "volume": "2"},
            {"end_period_ts": START + 120, "yes_bid": {"close_dollars": "0.51"},
             "yes_ask": {"close_dollars": "0.52"}, "volume_fp": "1.25"},
        ]
        spots = {START: [START, 1, 5, 2, 4, 9], START+60: [START+60, 2, 6, 4, 5, 1]}
        await self.db.save_dataset([m], history_rows(m, [], {}))
        await self.db.save_dataset([m], history_rows(m, bars, spots))
        await self.db.save_dataset([m], history_rows(m, [], {}))
        rows = await self.query("SELECT * FROM snapshots ORDER BY bucket_ts")
        self.assertEqual(len(rows), 15)
        self.assertEqual(rows[0]["observed_at"], START + 60)
        self.assertEqual((rows[0]["spot_usd"], rows[0]["yes_bid_cents"], rows[0]["open_interest"]), (4, 45.1, 80.3))
        self.assertEqual((rows[1]["spot_usd"], rows[1]["yes_bid_cents"], rows[1]["market_volume_1m"]), (5, 51, 1.25))
        self.assertEqual(rows[2]["quality"], "missing_spot,missing_book")
        self.assertIsNone(rows[2]["spot_usd"])
        self.assertEqual(rows[-1]["seconds_remaining"], 0)

    async def test_backfill_pagination_and_live_history_coexistence(self):
        api = PublicData(None, "unused")

        async def fetch(path, **params):
            if path == "/historical/cutoff":
                return {"market_settled_ts": dt(START - 1).isoformat()}
            if path == "/markets":
                if not params.get("cursor"):
                    return {"markets": [], "cursor": "next"}
                return {"markets": [listing(params["series_ticker"][2:5])]}
            if path == "/markets/candlesticks":
                return {"markets": [{"market_ticker": params["market_tickers"], "candlesticks": []}]}
            self.assertIn("coinbase.com", path)
            return []

        api.get = fetch
        await self.db.save_dataset(*live_rows(snapshot(), START + 300))
        await backfill(self.db, api, START, END)
        stats = await self.db.dataset_stats()
        self.assertEqual((stats["contracts"], stats["labeled"]), (2, 2))
        self.assertEqual(sum(row["samples"] for row in stats["coverage"]), 31)

    async def test_five_minute_coverage_requires_both_labels_and_aligned_quotes(self):
        for coin in ("BTC", "ETH"):
            m = contract(listing(coin, status="closed"), coin)
            candle = {"end_period_ts": START + 300, "yes_bid": {"close": "0.50"},
                      "yes_ask": {"close": "0.51"}}
            prices = {START + 240: [START + 240, 1, 4, 2, 3, 1]}
            await self.db.save_dataset([m], history_rows(m, [candle], prices))
            self.assertEqual((await self.db.dataset_stats())["paired_history_at_5m"], 0)
            await self.db.save_dataset([contract(listing(coin), coin)], [])
        stats = await self.db.dataset_stats()
        self.assertEqual(stats["paired_history_at_5m"], 1)
        self.assertEqual(stats["missing_contract_slots"], 0)
