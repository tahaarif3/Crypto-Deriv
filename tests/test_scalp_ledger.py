"""Cross-process admission and delivery accounting for the scalp alert limits."""

import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from database import Database


class ScalpReservationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "alerts.sqlite3"
        self.db, self.peer = Database(self.path), Database(self.path)
        for db in (self.db, self.peer):
            await db.open()
            self.addAsyncCleanup(db.close)

    async def reserve(self, coin, close, when, *, db=None, mode="FLIP", side="Up", ticker=None):
        return await (db or self.db).reserve_scalp(
            coin, close, side, ticker or f"KX{coin}15M-WINDOW", 4, 48, mode, now=when
        )

    async def test_concurrent_opposite_sides_modes_and_tickers_share_one_slot(self):
        self.assertTrue(await self.db.scalp_allowed("SOL", 900, now=100))
        self.assertTrue(await self.peer.scalp_allowed("SOL", 900, now=100))
        left, right = await asyncio.gather(
            self.reserve("SOL", 900, 100),
            self.reserve("sol", 900, 100, db=self.peer, mode="SURGE", side="Down", ticker="OTHER"),
        )
        self.assertEqual(sum(value is not None for value in (left, right)), 1)
        accepted = left if left is not None else right
        row = await self.db.get_alert(accepted)
        self.assertEqual(row["mode"], "FLIP" if left is not None else "SURGE")
        self.assertFalse(await self.db.scalp_allowed("SOL", 900, now=101))
        await self.peer.release_alert(accepted)
        self.assertIsNone(await self.db.get_alert(accepted))
        self.assertIsNotNone(await self.reserve("SOL", 900, 102, mode="SURGE", side="Down"))
        self.assertFalse(await self.db.scalp_allowed("XRP", 900, now=900))
        self.assertIsNone(await self.reserve("XRP", 900, 900))

    async def test_sliding_four_counts_deliveries_and_inflight_across_quarters(self):
        # Three sends late in one quarter leave exactly one slot in the next.
        for message_id, (coin, sent) in enumerate((("BTC", 801.5), ("ETH", 810), ("SOL", 820)), 11):
            alert_id = await self.reserve(coin, 900, 750)
            await self.db.mark_sent(alert_id, message_id, now=sent)
        offers = await asyncio.gather(*(
            self.reserve(coin, 1800, 901, db=db, mode=mode)
            for coin, db, mode in (("BTC", self.db, "SURGE"), ("ETH", self.peer, "FLIP"),
                                   ("XRP", self.db, "FLIP"), ("SOL", self.peer, "SURGE"))
        ))
        self.assertEqual(sum(alert_id is not None for alert_id in offers), 1)
        fourth = next(alert_id for alert_id in offers if alert_id is not None)
        waiting = next(coin for coin, alert_id in zip(("BTC", "ETH", "XRP", "SOL"), offers) if alert_id is None)
        await self.db.close()
        await self.db.open()
        self.assertFalse(await self.db.scalp_allowed(waiting, 1800, now=1651))
        await self.db.mark_sent(fourth, 99, now=1660)
        await self.db.mark_sent(fourth, 99, now=1680)
        self.assertEqual((await self.db.get_alert(fourth))["sent_at"], 1660)
        with self.assertRaises(ValueError):
            await self.db.mark_sent(fourth, 100, now=1680)
        self.assertFalse(await self.db.scalp_allowed(waiting, 1800, now=1701.499))
        self.assertIsNotNone(await self.reserve(waiting, 1800, 1701.5))
        self.assertEqual((await self.db.metrics(since=1650))["sent"], 1)

    async def test_uncertain_http_or_crash_retains_slot_through_restart(self):
        ids = [await self.reserve(coin, 900, 700) for coin in ("BTC", "ETH", "SOL", "XRP")]
        await self.db.mark_ambiguous(ids[0])
        await self.db.mark_ambiguous(ids[0])
        await self.peer.release_alert(ids[0])
        self.assertEqual((await self.db.get_alert(ids[0]))["state"], "ambiguous")
        # The other three reservations simulate crashes during the POST.
        await self.db.close()
        await self.db.open()
        self.assertFalse(await self.db.scalp_allowed("BTC", 1800, now=1799.99))
        self.assertTrue(await self.db.scalp_allowed("BTC", 2700, now=1800))
        # A later Discord receipt can confirm when the original message was sent.
        await self.db.mark_sent(ids[0], 50, now=850)
        await self.db.mark_ambiguous(ids[0])
        await self.db.release_alert(ids[0])
        self.assertEqual((await self.db.alert_for_message(50))["state"], "sent")

    async def test_legacy_migration_preserves_journal_settings_and_recent_limits(self):
        legacy_path = self.path.with_name("legacy.sqlite3")
        with closing(sqlite3.connect(legacy_path)) as conn:
            conn.executescript("""
                CREATE TABLE alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, coin TEXT NOT NULL, window_close INTEGER NOT NULL,
                    side TEXT NOT NULL, ticker TEXT NOT NULL, contracts INTEGER NOT NULL, entry_ticks INTEGER NOT NULL,
                    created_at INTEGER NOT NULL, message_id INTEGER UNIQUE, decision TEXT, UNIQUE(coin,window_close,side)
                );
                INSERT INTO alerts VALUES(1,'BTC',900,'Up','BTC-A',4,4900,700,123,'logged');
                INSERT INTO alerts VALUES(2,'BTC',900,'Down','BTC-A',4,4900,720,NULL,NULL);
                CREATE TABLE lotto_alerts (id INTEGER PRIMARY KEY,ticker TEXT,side TEXT,created_at REAL,
                                          state TEXT,message_id INTEGER UNIQUE);
                INSERT INTO lotto_alerts VALUES(1,'KXETH15M-A','Up',850,'sent',777);
                CREATE TABLE settings(name TEXT PRIMARY KEY,value TEXT NOT NULL);
                INSERT INTO settings VALUES('entry_max_cents','32'),('alerts_enabled','false');
                CREATE TABLE trades(id INTEGER PRIMARY KEY,coin TEXT,side TEXT,contracts INTEGER,entry_ticks INTEGER,
                                    gold INTEGER,standard_fee INTEGER,gold_fee INTEGER,ticker TEXT,notes TEXT,
                                    opened_at INTEGER,alert_id INTEGER UNIQUE REFERENCES alerts(id));
                INSERT INTO trades VALUES(51,'BTC','Up',4,4900,0,8,6,'BTC-A','previous trade',702,1);
            """)
        legacy = Database(legacy_path)
        await legacy.open()
        self.addAsyncCleanup(legacy.close)
        self.assertEqual((await legacy.get_trade(51))["notes"], "previous trade")
        self.assertEqual((await legacy.get_alert(1))["state"], "sent")
        self.assertEqual((await legacy.get_alert(2))["state"], "ambiguous")
        self.assertEqual(await legacy.get_config(), {"entry_max_cents": "32", "alerts_enabled": "false"})
        self.assertFalse(await legacy.scalp_allowed("BTC", 900, now=855))
        self.assertFalse(await legacy.scalp_allowed("ETH", 900, now=855))
        self.assertIsNotNone(await self.reserve("SOL", 900, 855, db=legacy))
        self.assertFalse(await legacy.scalp_allowed("XRP", 1800, now=901))
        await legacy.close()
        await legacy.open()
        self.assertFalse(await legacy.scalp_allowed("XRP", 1800, now=1799))
        self.assertTrue(await legacy.scalp_allowed("XRP", 2700, now=1800))
        await legacy.close_trade(51, settled_win=True)
        self.assertEqual((await legacy.get_trade(51))["status"], "closed")


if __name__ == "__main__":
    unittest.main()
