import csv
import io
import unittest
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import ScannerBot
from config import Config, Strategy
from market import ET
from performance import report


NOW = datetime(2026, 12, 15, 12, tzinfo=ET)
RULES = ("baseline", "two_closes", "target_10", "target_20", "stop_5", "stop_15", "hold")
DELAYS = (0, 2, 5, 10)


def result(signal_id, alert, mode, rule="baseline", delay=0, status="closed", net="0.33"):
    closed = status == "closed"
    ts = NOW.timestamp() - 600
    return dict(id=signal_id, alert_id=alert, mode=mode, coin="BTC", side="Up", sent_at=ts,
                contracts=3, maker="50", ticker=f"KXBTC15M-{signal_id}", variant=rule, delay=delay,
                status=status, trigger="target" if closed else None, trigger_at=ts+30 if closed else None,
                filled_at=ts+20 if closed or status == "open" else None, exited_at=ts+30 if closed else None,
                exit_cents="65" if closed else None, gross=str(Decimal(net) + Decimal("0.12")) if closed else None,
                fees="0.12" if closed else None, net=net if closed else None,
                settlement="yes" if closed else None, quality="live" if status else "pending", failures=0)


def embed_for(rows, delay=0, **kwargs):
    return report.build_embed(rows, *report.bounds("today", NOW), delay, NOW, **kwargs)


def comparison(embed):
    return next(f for f in embed.fields if f.name.startswith("Exit comparison"))


class PerformanceReports(unittest.TestCase):
    def test_default_preserves_historical_alerts_but_matches_variants_by_signal_and_delay(self):
        rows = [result(1, 101, "FLIP", delay=delay, net="-0.45") for delay in DELAYS]
        rows += [result(2, 102, "SURGE", rule, delay, net="0.22" if delay == 5 else "-0.42")
                 for delay in DELAYS for rule in RULES]
        rows += [result(3, None, "FLIP", rule, 5) for rule in RULES]
        rows += [result(4, 104, "SURGE", None, None, None)]
        embed = embed_for(rows, 5)
        self.assertIn("3 signals", embed.fields[0].value)
        self.assertIn("2 fills", embed.fields[0].value)
        self.assertIn("1 pending", embed.fields[0].value)
        self.assertIn("50.0%", embed.fields[0].value)
        self.assertIn("−$0.23", embed.fields[0].value)
        self.assertIn("2/2", embed.fields[1].value)
        field = comparison(embed)
        self.assertIn("1 matched", field.name)
        self.assertIn("5s delay", field.name)
        self.assertEqual(field.value.count("1/1 wins (100.0%) · +$0.22 net"), 7)
        self.assertIn("Two 5s closes", field.value)
        self.assertNotIn("$0.45", field.value)
        self.assertLessEqual(len(field.value), 1024)
        self.assertLessEqual(len(embed), 6000)

    def test_paper_only_counts_closed_fills_and_excludes_other_modes(self):
        rows = [result(1, 100, "FLIP"), result(2, None, "SURGE")]
        rows += [result(3, None, "FLIP", rule, status="open" if rule == "hold" else "closed")
                 for rule in RULES]
        rows += [result(4, None, "FLIP", rule, status="unfilled") for rule in RULES]
        rows += [result(5, None, "FLIP", rule, status="unknown") for rule in RULES]
        embed = embed_for(rows, scope="paper")
        self.assertIn("3 signals", embed.fields[0].value)
        self.assertIn("1 fill", embed.fields[0].value)
        self.assertIn("100.0%", embed.fields[0].value)
        self.assertNotIn("SURGE", embed.fields[2].value)
        variants = comparison(embed).value.splitlines()
        self.assertIn("1/1 wins (100.0%) · +$0.33 net", variants[1])
        self.assertIn("0 closed fills · — net · 1 unfilled · 1 pending · 1 unknown", variants[-1])

    def test_partial_or_unmatched_variants_never_mix_signals_or_delays(self):
        rows = [result(1, 100, "FLIP", rule) for rule in RULES[:-1]]
        rows.extend([result(1, 100, "FLIP", "hold", 10), result(2, 101, "SURGE", "hold")])
        self.assertIn("No new signals", comparison(embed_for(rows)).value)
        with self.assertRaises(ValueError):
            embed_for(rows, scope="everything")


class PerformanceCommand(unittest.IsolatedAsyncioTestCase):
    async def test_private_exports_include_all_delays_and_rules_for_only_selected_scope(self):
        bot = ScannerBot(Config("fake", 1, 2, "http://localhost", False, ":memory:", Strategy()))
        self.addAsyncCleanup(bot.close)
        command = bot.tree.get_command("performance")
        rows = [result(1, 101, "FLIP", delay=d) for d in DELAYS]
        rows += [result(i, alert, mode, rule, d) for i, alert, mode in ((2, 102, "SURGE"), (3, None, "FLIP"))
                 for rule in RULES for d in DELAYS]
        for selection, identifiers, n in (({}, {"1", "2"}, 32), ({"scope": "paper"}, {"3"}, 28),
                                           ({"scope": "paper"}, set(), 0)):
            with self.subTest(scope=selection, expected=n):
                call = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),
                                       followup=SimpleNamespace(send=AsyncMock()))
                async def check(*, embed, ephemeral, file=None):
                    self.assertTrue(ephemeral)
                    if not n:
                        self.assertIsNone(file)
                        self.assertIn("No paper-only FLIP", embed.fields[0].value)
                        return
                    self.assertIn(f"{len(identifiers)} signal", embed.fields[0].value)
                    records = list(csv.DictReader(io.StringIO(file.fp.read().decode())))
                    self.assertEqual(len(records), n)
                    self.assertEqual({r["signal_id"] for r in records}, identifiers)
                    self.assertEqual({r["variant"] for r in records}, set(RULES))
                    self.assertEqual({int(r["delay_seconds"]) for r in records}, set(DELAYS))
                    self.assertEqual({r["net_usd"] for r in records}, {"0.33"})
                    self.assertTrue(all(bool(r["alert_id"]) == (not selection) for r in records))
                call.followup.send.side_effect = check
                with patch("performance.report.store.sync_alerts", new=AsyncMock()), \
                     patch("performance.report.store.results", new=AsyncMock(return_value=rows if n else rows[:4])):
                    await command.callback(call, export=True, delay=10, **selection)
                call.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                call.followup.send.assert_awaited_once()
