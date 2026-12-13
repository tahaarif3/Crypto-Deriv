import asyncio
import csv
import io
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from alerts import upload_market_csv
from bot import ScannerBot
from config import Config, Strategy, load_config
from database import Database
from market import MarketRecorder, MarketScanner, Spot


END = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
START = END - timedelta(minutes=15)
READY = END + timedelta(seconds=15)


class ChannelTests(unittest.TestCase):
    def test_only_a_dedicated_data_channel_enables_recording(self):
        env = {"DISCORD_BOT_TOKEN": "unused", "DISCORD_USER_ID": "1", "DISCORD_ALERT_CHANNEL_ID": "2",
               "DISCORD_LOTTO_CHANNEL_ID": "3", "DATABASE_PATH": ":memory:"}
        with patch.dict(os.environ, env, clear=True):
            self.assertIsNone(load_config("missing.env").data_channel_id)
            for invalid in ("0", "2", "3", "not-a-number"):
                os.environ["DISCORD_DATA_CHANNEL_ID"] = invalid
                with self.assertLogs("config", "WARNING"):
                    self.assertIsNone(load_config("missing.env").data_channel_id)
            os.environ["DISCORD_DATA_CHANNEL_ID"] = "4"
            self.assertEqual(load_config("missing.env").data_channel_id, 4)


class MarketCSVTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "scanner.db")
        self.db = Database(self.path)
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.recorder = MarketRecorder(self.db)
        self.scanner = MarketScanner("http://localhost", recorder=self.recorder)
        self.files = []

        async def receive(text, *, file, nonce, allowed_mentions):
            self.assertNotIn("<@", text)
            self.assertFalse(allowed_mentions.everyone)
            self.files.append((file.filename, file.fp.read(), nonce, text))
            return SimpleNamespace(id=101)

        self.channel = Mock()
        self.channel.send = AsyncMock(side_effect=receive)
        self.client = Mock()
        self.client.get_partial_messageable.return_value = self.channel

    def tick(self, coin, at, price, delay=0):
        self.scanner._record_tick(coin, Spot(Decimal(price), at), at + timedelta(seconds=delay))

    async def send(self):
        return await upload_market_csv(self.client, 4, self.recorder)

    def rows(self, index=0):
        return list(csv.DictReader(io.StringIO(self.files[index][1].decode(), newline="")))

    async def test_two_rows_up_down_and_late_trade_across_midnight(self):
        self.tick("BTC", START, "100000.00")
        self.tick("BTC", START + timedelta(seconds=1), "100200")
        self.tick("ETH", START + timedelta(seconds=2), "3000.00")
        await self.recorder.flush(START + timedelta(seconds=5))
        self.tick("BTC", START + timedelta(minutes=2), "99999")
        self.tick("ETH", END - timedelta(seconds=1), "2992.50")
        self.tick("BTC", END - timedelta(seconds=2), "100100")
        self.tick("BTC", END, "99500")
        await self.recorder.flush(END)
        self.assertFalse(await self.send())
        # Trade belongs to the previous window even though the strategy already saw a newer tick.
        self.tick("BTC", END - timedelta(milliseconds=10), "100125.00", delay=2)
        await self.recorder.flush(READY)
        self.assertTrue(await self.send())
        self.assertFalse(await self.send())
        self.client.get_partial_messageable.assert_called_once_with(4)
        name, _, _, text = self.files[0]
        self.assertEqual(name, "BTC-ETH_2026-12-13_2345-0000_UTC.csv")
        self.assertIn("BTC · Up", text)
        self.assertIn("$100,000.00 → $100,125.00", text)
        self.assertIn("ETH · Down", text)
        btc, eth = self.rows()
        self.assertEqual((btc["window_start_utc"], btc["window_end_utc"]), (START.isoformat(), END.isoformat()))
        self.assertEqual((btc["coin"], btc["start_usd"], btc["end_usd"], btc["direction"]),
                         ("BTC", "100000.00", "100125.00", "Up"))
        self.assertEqual((btc["change_usd"], btc["change_pct"]), ("125.00", "0.125000"))
        self.assertEqual((eth["coin"], eth["change_usd"], eth["change_pct"], eth["direction"]),
                         ("ETH", "-7.50", "-0.250000", "Down"))
        await self.recorder.flush(READY + timedelta(minutes=15))
        self.assertTrue(await self.send())
        self.assertEqual(self.rows(1)[0]["start_usd"], "99500")

    async def test_flat_partial_and_stale_observations(self):
        self.tick("BTC", START, "95000.01")
        self.tick("BTC", END - timedelta(seconds=15), "95000.01")
        self.tick("ETH", START, "2999", delay=16)
        self.tick("ETH", START + timedelta(seconds=15), "2998")
        self.tick("ETH", END - timedelta(seconds=1), "3001")
        await self.recorder.flush(READY)
        self.assertTrue(await self.send())
        btc, eth = self.rows()
        self.assertEqual(btc["direction"], "Flat")
        self.assertEqual(Decimal(btc["change_usd"]), 0)
        self.assertEqual((eth["start_usd"], eth["end_usd"], eth["change_usd"], eth["direction"]),
                         ("N/A", "3001", "N/A", "N/A"))

    async def test_no_ticks_do_not_invent_a_direction(self):
        await self.recorder.flush(START)
        await self.recorder.flush(READY)
        self.assertTrue(await self.send())
        self.assertEqual([(r["coin"], r["direction"]) for r in self.rows()], [("BTC", "N/A"), ("ETH", "N/A")])

    async def test_failed_upload_and_restart_preserve_the_opener_and_deduplicate(self):
        self.tick("BTC", START, "100000")
        await self.recorder.flush(START)
        await self.db.close()
        await self.db.open()
        self.recorder = MarketRecorder(self.db)
        self.scanner.recorder = self.recorder
        self.tick("BTC", START + timedelta(seconds=5), "100005")
        self.tick("BTC", END - timedelta(seconds=5), "100006")
        await self.recorder.flush(END)
        self.tick("BTC", END - timedelta(seconds=6), "99999", delay=8)
        await self.recorder.flush(READY)
        with patch.object(self.channel, "send", side_effect=TimeoutError) as failed:
            with self.assertRaises(TimeoutError):
                await self.send()
        await self.db.close()
        await self.db.open()
        self.recorder = MarketRecorder(self.db)
        await self.recorder.flush(READY)
        self.assertTrue(await self.send())
        self.assertEqual(failed.call_args.kwargs["nonce"], self.files[0][2])
        self.assertEqual(self.rows()[0]["change_usd"], "6")
        await self.db.close()
        await self.db.open()
        self.assertFalse(await self.send())

    async def test_failed_commit_retries_before_delivery(self):
        self.tick("BTC", START, "111")
        with patch.object(self.db, "save_window_prices", side_effect=OSError):
            with self.assertRaises(OSError):
                await self.recorder.flush(READY)
        self.assertEqual(self.recorder.ready_before, 0)
        self.tick("BTC", END - timedelta(seconds=1), "112")
        await self.recorder.flush(READY)
        self.assertTrue(await self.send())
        self.assertEqual(self.rows()[0]["change_usd"], "1")

    async def test_bot_upload_and_graceful_stop_with_alerts_disabled(self):
        cfg = Config("unused", 2, 1, "http://localhost", False, self.path, Strategy(alerts_enabled=False),
                     data_channel_id=4)
        bot = ScannerBot(cfg)
        self.addAsyncCleanup(bot.close)
        bot.get_partial_messageable = self.client.get_partial_messageable
        bot.wait_until_ready = AsyncMock()
        bot.tree.sync = AsyncMock()
        bot.scan_forever = AsyncMock()
        bot.fade.refresh_clocks = AsyncMock()
        bot.scanner._record_tick("ETH", Spot(Decimal(3000), START), START)
        with patch("market._now", return_value=READY):
            await bot.setup_hook()
            async with asyncio.timeout(3):
                while not bot.recorder.upload_status.startswith("Sent"):
                    await asyncio.sleep(0.01)
            bot.scanner._record_tick("BTC", Spot(Decimal(99000), END), END)
            await bot.close()
        self.assertEqual(self.rows()[1]["start_usd"], "3000")
        await self.recorder.flush(READY + timedelta(minutes=15))
        self.assertTrue(await self.send())
        self.assertEqual(self.rows(1)[0]["start_usd"], "99000")
