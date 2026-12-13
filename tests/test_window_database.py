import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import Database


START = 1_700_000_100


def bar(start=START, *, opened=42000.11, high=42005.23, low=41999.88, closed=42002.45):
    return dict(window_start=start, spot_open=opened, spot_high=high, spot_low=low, spot_close=closed)


def market(coin="BTC", start=START, *, ticker=None, status="active", result=None, value=None):
    return dict(ticker=ticker or f"KX{coin}15M-{start}", coin=coin, open_ts=start, close_ts=start + 900,
                strike_usd=42003, strike_type="greater_or_equal", status=status, result=result,
                settlement_price_usd=value, settled_at=start + 910 if result else None,
                checked_at=start + 910)


class WindowDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "dataset.db"
        self.db = Database(self.path)
        await self.db.open()
        self.addAsyncCleanup(self.db.close)

    def view_rows(self):
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM spot_window_dataset ORDER BY window_start,coin")]
        finally:
            conn.close()

    async def test_restart_catchup_and_historic_source(self):
        # No successful spot fetch is required for a durable lower bound.
        self.assertEqual(await self.db.spot_window_inception("BTC", START), START)
        await self.db.close()
        await self.db.open()
        self.assertEqual(await self.db.spot_window_inception("BTC", START + 9000), START)
        await self.db.save_dataset([market("ETH", START - 900)], [])
        self.assertEqual(await self.db.spot_window_inception("ETH", START), START - 900)
        self.assertEqual(await self.db.spot_window_inception("BTC", START - 1800), START - 1800)
        await self.db.save_spot_windows("BTC", [bar(), bar(START + 1800)])
        self.assertEqual(await self.db.missing_window_starts("BTC", START, START + 2700), [START + 900])
        self.assertEqual(await self.db.missing_window_starts("ETH", START, START + 900), [START])
        self.assertEqual(await self.db.missing_window_starts("BTC", START, START), [])

    async def test_candle_integrity_and_dedup(self):
        invalid = [
            bar(START + 1), bar(opened=float("nan")), bar(high=float("inf")),
            bar(low=0), bar(closed=44000), bar(opened=41000),
        ]
        for candle in invalid:
            with self.subTest(candle=candle), self.assertRaises(ValueError):
                await self.db.save_spot_windows("ETH", [bar(), candle])
        with patch("database.time.time", return_value=START + 899.999), self.assertRaises(ValueError):
            await self.db.save_spot_windows("ETH", [bar()])
        self.assertEqual(self.view_rows(), [])
        db2 = Database(self.path)
        await db2.open()
        self.addAsyncCleanup(db2.close)
        await asyncio.gather(self.db.save_spot_windows("ETH", [bar()]), db2.save_spot_windows("eth", [bar()]))
        await self.db.save_spot_windows("ETH", [bar(closed=42000.11)])
        row, = self.view_rows()
        self.assertEqual((row["spot_close"], row["spot_direction"]), (42000.11, "flat"))

    async def test_exact_window_join_separates_direction_from_official_result(self):
        await self.db.save_spot_windows("ETH", [bar(closed=42000)])
        await self.db.save_spot_windows("BTC", [bar(), bar(START + 900)])
        wrong_duration = {**market("ETH"), "close_ts": START + 899}
        await self.db.save_dataset([wrong_duration, market(status="finalized", result="no", value=42002),
                                    market("ETH", START - 900, status="finalized", result="yes", value=420007)], [])
        btc, eth, no_market = self.view_rows()
        self.assertEqual((btc["window_start"], btc["window_end"], btc["coin"]), (START, START + 900, "BTC"))
        self.assertEqual((btc["high_minus_open_usd"], btc["low_minus_open_usd"]), (5.12, -.23))
        self.assertEqual((btc["spot_direction"], btc["kalshi_result"]), ("up", "no"))
        self.assertEqual((btc["kalshi_strike_usd"], btc["kalshi_settlement_price_usd"]), (42003, 42002))
        self.assertEqual((eth["spot_direction"], eth["kalshi_ticker"]), ("down", None))
        self.assertIsNone(no_market["kalshi_result"])

    async def test_unknown_and_ambiguous_labels_stay_null(self):
        await self.db.save_spot_windows("BTC", [bar()])
        await self.db.save_dataset([market(ticker="a", status="determined", value=42001)], [])
        row, = self.view_rows()
        self.assertEqual(row["kalshi_ticker"], "a")
        self.assertIsNone(row["kalshi_settlement_price_usd"])
        await self.db.save_dataset([market(ticker="a", status="finalized", result="yes")], [])
        self.assertIsNone(self.view_rows()[0]["kalshi_settlement_price_usd"])
        await self.db.save_dataset([market(ticker="b", status="voided")], [])
        row, = self.view_rows()
        self.assertEqual(row["kalshi_ticker"], "a")
        await self.db.save_dataset([market(ticker="c", status="finalized", result="no", value=42001)], [])
        row, = self.view_rows()
        self.assertIsNone(row["kalshi_ticker"])
        self.assertIsNone(row["kalshi_result"])

    async def test_existing_journal_receives_window_schema(self):
        old_path = self.path.with_name("old-journal.sqlite3")
        legacy = sqlite3.connect(old_path)
        try:
            legacy.executescript("CREATE TABLE settings(name TEXT PRIMARY KEY,value TEXT NOT NULL);"
                                 "INSERT INTO settings VALUES('alerts_enabled','false')")
        finally:
            legacy.close()
        old_db = Database(old_path)
        await old_db.open()
        self.addAsyncCleanup(old_db.close)
        self.assertEqual(await old_db.get_config(), {"alerts_enabled": "false"})
        await old_db.save_spot_windows("BTC", [bar()])
        self.assertEqual(await old_db.missing_window_starts("BTC", START, START + 900), [])

    async def test_bounded_market_gaps_and_partial_finalization_repair(self):
        await self.db.save_spot_windows("BTC", [bar(), bar(START + 900), bar(START + 1800)])
        await self.db.save_spot_windows("ETH", [bar(START + 900)])
        btc = market(status="finalized", result="no")
        unknown = market("ETH", START + 900, status="finalized")
        void = market("BTC", START + 900, status="canceled")
        await self.db.save_dataset([btc, unknown, void], [])
        self.assertEqual(await self.db.resolved_market_windows(START, START + 2700),
                         {("BTC", START), ("BTC", START + 900)})
        self.assertEqual(await self.db.spot_market_gaps(START, START + 2700, limit=1), [START + 900])
        self.assertEqual(await self.db.spot_market_gaps(START + 1800, START + 2700), [START + 1800])
        due = await self.db.pending_markets(START + 300_000)
        self.assertEqual({r["ticker"] for r in due}, {btc["ticker"], unknown["ticker"]})
        # A partial final response can supply the price without repeating the binary side.
        await self.db.save_dataset([{**btc, "settlement_price_usd": 42001, "result": None},
                                    {**unknown, "settlement_price_usd": 42004, "result": "yes"}], [])
        self.assertEqual(await self.db.pending_markets(START + 500_000), [])
        self.assertEqual(await self.db.spot_market_gaps(START, START + 2700), [START + 1800])
        row = self.view_rows()[0]
        self.assertEqual((row["kalshi_result"], row["kalshi_settlement_price_usd"]), ("no", 42001))

    async def test_incomplete_listings_do_not_postpone_detail_retry(self):
        close = START + 900
        listings = [market(status="finalized", value=42000), market("ETH", status="finalized", result="yes")]
        await self.db.save_dataset(listings, [])
        expected = {m["ticker"] for m in listings}
        self.assertEqual({r["ticker"] for r in await self.db.pending_markets(close + 2000)}, expected)
        for elapsed in range(2300, 4000, 300):
            await self.db.save_dataset([{**m, "checked_at": close + elapsed} for m in listings], [])
            self.assertEqual(await self.db.pending_markets(close + elapsed), [])
        self.assertEqual({r["ticker"] for r in await self.db.pending_markets(close + 4001)}, expected)
