import unittest
from datetime import datetime

from market import ET
from performance.recap_embed import build_recap


MIDNIGHT = int(datetime(2026, 12, 15, tzinfo=ET).timestamp())


def alert(coin, side, status, trigger=None, exit_cents=None, net=None, **extra):
    return dict(coin=coin, side=side, maker="64.00", contracts=3, status=status, trigger=trigger,
                exit_cents=exit_cents, net=net, **extra)


class RecapEmbedTests(unittest.TestCase):
    def test_closed_fills_and_daily_totals_use_net_and_eastern_start_date(self):
        rows = [
            alert("BTC", "Up", "closed", "target", "79.0", "0.33"),
            alert("SOL", "Down", "closed", "stop", "53.333333333333", "-0.44"),
            alert("ETH", "Down", "closed", "recross", "66", "-0.06"),
            alert("XRP", "Up", "closed", "settlement", "100", "1.02"),
        ]
        day = [alert("BTC", "Down", "closed", "settlement", "0", "-1.98")] + rows
        embed = build_recap(rows, day, MIDNIGHT)
        self.assertIn("Dec 14 · 23:45–00:00 EST", embed.title)
        self.assertEqual(embed.timestamp.timestamp(), MIDNIGHT)
        self.assertIn("2/4 wins (50.0%)", embed.description)
        self.assertIn("+$0.85 net", embed.description)
        details, cumulative = embed.fields
        self.assertIn("BTC Yes** · 3 × 64¢ → 79¢ · Target · **+$0.33", details.value)
        self.assertIn("SOL No** · 3 × 64¢ → 53.33¢ · Stop", details.value)
        self.assertIn("Strike recross · **−$0.06", details.value)
        self.assertIn("Settlement · **+$1.02", details.value)
        self.assertIn("Dec 14", cumulative.name)
        self.assertIn("2/5 wins (40.0%)", cumulative.value)
        self.assertIn("−$1.13 net", cumulative.value)
        self.assertIn("estimated fees", embed.footer.text)
        self.assertLess(len(embed), 6000)
        self.assertTrue(all(len(f.value) <= 1024 for f in embed.fields))

    def test_open_unknown_and_missed_entries_are_never_wins_or_losses(self):
        rows = [
            alert("BTC", "Down", "unfilled", "target"),
            alert("SOL", "Up", "open", "settlement"),
            alert("ETH", "Up", None),
            alert("XRP", "Down", "unknown", "stop", quality="gap"),
        ]
        embed = build_recap(rows, rows, MIDNIGHT)
        self.assertEqual(embed.description, "No closed fills · 1 unfilled · 2 pending · 1 unknown")
        self.assertNotIn("Target", embed.fields[0].value)
        self.assertNotIn("Stop", embed.fields[0].value)
        for label in ("Settlement pending", "Unfilled", "Unknown", "Pending"):
            self.assertIn(label, embed.fields[0].value)
        self.assertIn("incomplete price coverage", embed.footer.text)
        self.assertNotIn("$", str(embed.to_dict()))

    def test_dst_fall_back_distinguishes_the_repeated_hour(self):
        rows = [alert("BTC", "Down", "waiting")]
        close = datetime(2026, 11, 1, 1, 0, tzinfo=ET, fold=1)
        embed = build_recap(rows, rows, close.timestamp())
        self.assertIn("01:45 EDT–01:00 EST", embed.title)
        self.assertIn("1 alert ·", embed.fields[0].name)
        self.assertIn("1 pending", embed.description)
