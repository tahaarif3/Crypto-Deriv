import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config import Strategy, load_config
from database import Database


class ConfigTests(unittest.TestCase):
    def test_independent_lotto_route_never_defaults_to_fade_channel(self):
        environment = {
            "DISCORD_BOT_TOKEN": "test", "DISCORD_ALERT_CHANNEL_ID": "20",
            "DISCORD_USER_ID": "1", "DATABASE_PATH": ":memory:",
        }
        with TemporaryDirectory() as tmp, patch.dict(os.environ, environment, clear=True):
            path = Path(tmp) / "absent.env"
            self.assertIsNone(load_config(path).lotto_channel_id)
            for invalid in ("20", "not-an-id"):
                os.environ["DISCORD_LOTTO_CHANNEL_ID"] = invalid
                with self.assertLogs("config", "WARNING"):
                    cfg = load_config(path)
                self.assertEqual(cfg.channel_id, 20)
                self.assertIsNone(cfg.lotto_channel_id)
            os.environ["DISCORD_LOTTO_CHANNEL_ID"] = "21"
            self.assertEqual(load_config(path).lotto_channel_id, 21)

    def test_overrides_are_atomic_and_survive_string_roundtrip(self):
        initial = Strategy()
        updates = {"entry_min_cents": "44", "entry_max_cents": "50", "alerts_enabled": "false"}
        changed = initial.with_updates(updates)
        self.assertEqual(changed.entry_min_cents, 44)
        self.assertFalse(changed.alerts_enabled)
        self.assertEqual(initial.with_updates(changed.as_strings()), changed)
        self.assertEqual(initial.entry_min_cents, 42)
        for invalid in [
            {"max_risk_usd": "2.51"}, {"max_risk_usd": "NaN"}, {"entry_min_cents": "17"},
            {"entry_max_cents": "53"}, {"entry_min_cents": "50", "entry_max_cents": "45"},
            {"alerts_enabled": "sometimes"}, {"discord_user_id": "111"},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                initial.with_updates(invalid)

    def test_dotenv_and_process_precedence(self):
        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"MAX_RISK_USD": "2.00", "LOCALAPPDATA": tmp, "XDG_STATE_HOME": tmp}, clear=True),
        ):
            path = Path(tmp) / ".env"
            path.write_text(
                "DISCORD_BOT_TOKEN=example-test-token\nDISCORD_USER_ID=10\n"
                "DISCORD_ALERT_CHANNEL_ID=20\nMAX_RISK_USD=2.50\nROBINHOOD_GOLD_ENABLED=true\n",
                encoding="utf-8",
            )
            config = load_config(path)
            self.assertEqual((config.user_id, config.channel_id), (10, 20))
            self.assertEqual(config.strategy.max_risk_usd, Decimal("2.00"))
            self.assertEqual(Path(config.database_path), Path(tmp) / "crypto-scanner" / "scanner.sqlite3")
            self.assertTrue(config.gold)
            self.assertNotIn("example-test-token", repr(config))

    def test_previous_env_arms_at_previous_entry_prices(self):
        old_env = {
            "DISCORD_BOT_TOKEN": "test", "DISCORD_USER_ID": "1", "DISCORD_ALERT_CHANNEL_ID": "2",
            "DATABASE_PATH": ":memory:", "ENTRY_MIN_CENTS": "26", "ENTRY_MAX_CENTS": "32",
            "MAX_SPREAD_CENTS": "3", "MIN_REMAINING_SECONDS": "390",
        }
        with TemporaryDirectory() as tmp, patch.dict(os.environ, old_env, clear=True):
            strategy = load_config(Path(tmp) / "unused.env").strategy
            self.assertEqual((strategy.arm_min_cents, strategy.arm_max_cents), (26, 32))
            self.assertEqual((strategy.entry_min_cents, strategy.entry_max_cents), (42, 52))
            self.assertEqual((strategy.min_remaining_seconds, strategy.max_spread_cents), (240, 2))


class SavedStrategyTests(unittest.IsolatedAsyncioTestCase):
    async def test_migrate_and_then_edit_only_one_entry_bound(self):
        with TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "journal.sqlite3")
            await db.open()
            try:
                await db.set_config({"entry_min_cents": "25", "entry_max_cents": "32", "alerts_enabled": "false"})
                await db.close()
                await db.open()
                await db.set_config({"entry_min_cents": "45"})
                await db.close()
                await db.open()
                strategy = Strategy().with_saved_settings(await db.get_config())
                self.assertEqual((strategy.arm_min_cents, strategy.arm_max_cents), (25, 32))
                self.assertEqual((strategy.entry_min_cents, strategy.entry_max_cents), (45, 52))
                self.assertFalse(strategy.alerts_enabled)
            finally:
                await db.close()
