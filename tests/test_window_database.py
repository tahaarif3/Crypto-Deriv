import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from database import SCHEMA, Database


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

    def legacy_database(self):
        path = self.path.with_name("two-assets.sqlite3")
        schema = SCHEMA.replace("('BTC','ETH','SOL','XRP')", "('BTC','ETH')").replace(
            "    spot_range_60s_usd REAL, spot_change_30s_usd REAL,\n", "")
        self.assertEqual(schema.count("CHECK(coin IN ('BTC','ETH'))"), 3)
        self.assertNotIn("spot_range_60s_usd", schema)
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(schema)
            conn.executescript("""
                INSERT INTO markets(ticker,coin,open_ts,close_ts,status,result,checked_at)
                    VALUES('old','BTC',900,1800,'finalized','yes',1810);
                INSERT INTO snapshots(ticker,source,bucket_ts,observed_at,seconds_remaining,spot_usd,quality)
                    VALUES('old','live_5s',1100,1100.1,699.9,42001.25,'ok'),
                          ('old','history_1m',1200,1200,600,42003.75,'ok');
                INSERT INTO spot_window_inceptions VALUES('ETH',900);
                INSERT INTO spot_windows VALUES(900,'BTC',42000,42005,41999,42002);
                INSERT INTO settings VALUES('scalp_alerts_enabled','false');
                INSERT INTO trades(coin,side,contracts,entry_ticks,gold,standard_fee,gold_fee,notes,opened_at)
                    VALUES('ETH','Up',3,4500,0,6,6,'retained',910);
                CREATE INDEX custom_result ON markets(result);
                CREATE VIEW custom_windows AS SELECT * FROM spot_windows;
                CREATE TRIGGER custom_trigger AFTER INSERT ON spot_windows BEGIN
                    INSERT OR REPLACE INTO settings VALUES('last_coin',new.coin);
                END;
            """)
        return path

    async def test_four_asset_migration_preserves_records_and_constraints(self):
        path = self.legacy_database()
        db = Database(path)
        await db.open()
        self.addAsyncCleanup(db.close)
        self.assertEqual(await db.get_config(), {"scalp_alerts_enabled": "false"})
        self.assertEqual((await db.get_trade(1))["notes"], "retained")
        self.assertEqual(await db.spot_window_inception("ETH", 1800), 900)
        async with db._transaction() as conn:
            self.assertEqual((await conn.execute_fetchall("PRAGMA foreign_keys"))[0][0], 1)
            rows = await conn.execute_fetchall("SELECT * FROM snapshots ORDER BY source")
            self.assertEqual([r["spot_usd"] for r in rows], [42003.75, 42001.25])
            for row in rows:
                self.assertIsNone(row["spot_range_60s_usd"])
                self.assertIsNone(row["spot_change_30s_usd"])
            with self.assertRaises(sqlite3.IntegrityError):
                await conn.execute("UPDATE snapshots SET ticker='missing'")
        for coin in ("SOL", "XRP"):
            self.assertEqual(await db.spot_window_inception(coin, START), START)
            await db.save_spot_windows(coin.lower(), [bar()])
            contract = market(coin, status="finalized", result="no", value=10)
            sample = dict(rows[-1], ticker=contract["ticker"], spot_range_60s_usd=0.0021,
                          spot_change_30s_usd=-0.0012)
            await db.save_dataset([contract], [sample])
        await db.close()
        await db.open()
        self.assertEqual((await db.get_config())["last_coin"], "XRP")
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("SELECT count(*) FROM custom_windows").fetchone(), (3,))
            self.assertEqual(conn.execute("SELECT coin,kalshi_result FROM spot_window_dataset ORDER BY coin").fetchall(),
                             [("BTC", "yes"), ("SOL", "no"), ("XRP", "no")])
            self.assertEqual(conn.execute("SELECT spot_range_60s_usd,spot_change_30s_usd FROM snapshots "
                                          "WHERE ticker!='old'").fetchall(), [(0.0021, -0.0012)] * 2)
            indexes = {name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertTrue({"custom_result", "spot_windows_by_coin", "markets_due", "markets_coin_window",
                             "snapshot_time"} <= indexes)
        with self.assertRaises(ValueError):
            await db.save_spot_windows("DOGE", [bar()])
        with self.assertRaises(sqlite3.IntegrityError):
            await db.save_dataset([market("DOGE")], [])

    async def test_invalid_child_record_rolls_back_the_migration(self):
        path = self.legacy_database()
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("UPDATE snapshots SET ticker='missing'")
            conn.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "broken foreign keys"):
            await Database(path).open()
        with closing(sqlite3.connect(path)) as conn:
            self.assertNotIn("spot_range_60s_usd", {r[1] for r in conn.execute("PRAGMA table_info(snapshots)")})
            self.assertEqual(conn.execute("SELECT count(*) FROM spot_window_dataset").fetchone(), (1,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO spot_window_inceptions VALUES('SOL',1800)")

    async def test_contract_gaps_count_distinct_assets_per_window(self):
        self.assertEqual((await self.db.dataset_stats())["missing_contract_slots"], 0)
        await self.db.save_dataset([market("BTC"), market("ETH"), market("SOL"), market("XRP"),
                                    market("BTC", ticker="voided", status="voided"),
                                    market("XRP", START + 1800)], [])
        self.assertEqual((await self.db.dataset_stats())["missing_contract_slots"], 7)
        await self.db.save_spot_windows("SOL", [bar(START + 1800)])
        await self.db.save_dataset([market("XRP", START + 1800, status="finalized", result="no")], [])
        self.assertEqual(await self.db.spot_market_gaps(START, START + 2700), [START + 1800])
        await self.db.save_dataset([market("SOL", START + 1800, status="finalized", result="yes")], [])
        self.assertEqual(await self.db.spot_market_gaps(START, START + 2700), [])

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
