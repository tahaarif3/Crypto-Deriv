import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config import Strategy, load_config
from fees import kalshi_taker_fee


class ConfigTests(unittest.TestCase):
    def test_only_scalp_route_and_no_token_in_repr(self):
        environment = {
            "DISCORD_BOT_TOKEN": "secret", "DISCORD_ALERT_CHANNEL_ID": "20",
            "DISCORD_USER_ID": "1", "DATABASE_PATH": ":memory:",
        }
        with TemporaryDirectory() as tmp, patch.dict(os.environ, environment, clear=True):
            path = Path(tmp) / "absent.env"
            with self.assertRaises(ValueError):
                load_config(path)
            os.environ["DISCORD_GUILD_ID"] = "10"
            self.assertIsNone(load_config(path).channel_id)
            os.environ["DISCORD_SCALP_CHANNEL_ID"] = "bad"
            with self.assertRaises(ValueError):
                load_config(path)
            os.environ["DISCORD_SCALP_CHANNEL_ID"] = "21"
            cfg = load_config(path)
            self.assertEqual((cfg.channel_id, cfg.guild_id), (21, 10))
            self.assertNotIn("secret", repr(cfg))

    def test_only_pause_and_new_sizing_survive_migration(self):
        settings = Strategy().with_saved_settings({"alerts_enabled": "false", "entry_min_cents": "2",
                                                   "expanded_buys": "true", "max_risk_usd": "1"})
        self.assertEqual(settings, Strategy(Decimal("2.50"), False))
        self.assertTrue(settings.with_saved_settings({"scalp_alerts_enabled": "true"}).alerts_enabled)
        for bad in ("NaN", "2.001", "1.99", "5.01", "nope"):
            with self.assertRaises(ValueError):
                settings.with_updates({"max_risk_usd": bad})
        for cap in ("2", "5"):
            self.assertEqual(Decimal(cap), settings.with_updates({"max_risk_usd": cap}).max_risk_usd)
        with self.assertRaises(ValueError):
            settings.with_updates({"entry_min_cents": 45})

    def test_conservative_rounded_taker_allowance_per_contract(self):
        for price in (50, 45, 74, "25.5"):
            self.assertEqual(kalshi_taker_fee(price), Decimal("0.02"))
        for price in (10, 85, 99):
            self.assertEqual(kalshi_taker_fee(price), Decimal("0.01"))
