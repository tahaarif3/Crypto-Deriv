import csv
import math
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from database import SCHEMA
from ml.features import FEATURE_COLUMNS, HISTORY, LIVE, examples, export, main


START = 1797192900


class FeatureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "research.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.add_pair(START)

    def add_pair(self, start, pair=("BTC", "ETH")):
        for coin, prices, outcome in (
            (pair[0], (100, 99, 102, 100, 104, 999), "yes"),
            (pair[1], (100, 101, 98, 100, 96, 888), "no"),
        ):
            ticker = f"{coin}-{start}"
            self.db.execute("""INSERT INTO markets(ticker,coin,open_ts,close_ts,strike_usd,strike_type,
                status,result,checked_at) VALUES(?,?,?,?,100,'greater_or_equal','finalized',?,?)""",
                            (ticker, coin, start, start + 900, outcome, start + 910))
            for i, price in enumerate(prices, 1):
                end = start + 60 * i
                bid = (50 if coin == pair[0] else 40) + i
                for source in (HISTORY, LIVE):
                    at = end if source == HISTORY else end - 4.95
                    self.db.execute("""INSERT INTO snapshots(ticker,source,bucket_ts,observed_at,seconds_remaining,
                        spot_ts,book_ts,spot_usd,yes_bid_cents,yes_ask_cents,market_volume,market_volume_1m,
                        open_interest,quality) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,100,'ok')""",
                        (ticker, source, int(at), at, start + 900 - at, at, at, price, bid, bid + 2,
                         i*(i+1)/2 if source == LIVE else None, i if source == HISTORY else None))
        self.db.commit()

    def test_direction_units_and_shared_live_schema(self):
        btc, eth = list(examples(self.db))
        self.assertEqual((btc["label_yes"], eth["label_yes"]), (1, 0))
        self.assertEqual(btc["asof_ts"], START + 300)
        self.assertAlmostEqual(btc["distance_bps"], 400)
        self.assertAlmostEqual(btc["peer_return_1m_bps"], -400)
        self.assertEqual(btc["above_fraction"], .8)
        self.assertEqual(btc["crossings"], 2)
        self.assertEqual(btc["same_side"], 0)
        self.assertAlmostEqual(btc["yes_mid"], .56)
        self.assertAlmostEqual(btc["yes_mid_gap"], .10)
        self.assertEqual(btc["mid_change_4m_cents"], 4)
        self.assertAlmostEqual(btc["log_volume_4m"], math.log1p(14))
        self.assertAlmostEqual(btc["last_minute_volume_share"], 5/14)
        for historical, live in zip((btc, eth), examples(self.db, LIVE), strict=True):
            for field in FEATURE_COLUMNS:
                self.assertEqual(historical[field], live[field])

    def test_custom_pair_and_isolated_default(self):
        initial = list(examples(self.db))
        self.add_pair(START, ("SOL", "XRP"))
        self.add_pair(START + 900, ("SOL", "XRP"))
        self.assertEqual(list(examples(self.db)), initial)
        sol, eth = examples(self.db, LIVE, pair=("SOL", "ETH"))
        self.assertEqual((sol["coin"], eth["coin"]), ("SOL", "ETH"))
        self.assertEqual((sol["is_eth"], eth["is_eth"]), (0, 1))
        self.assertAlmostEqual(sol["peer_return_1m_bps"], -400)
        with chdir(self.path.parent), patch("builtins.print"), patch("sys.argv", [
            "ml.features", "--database", str(self.path), "--pair", "sol", "xrp",
        ]):
            main()
            with Path("Private/features_history_1m_sol_xrp.csv").open() as stream:
                rows = list(csv.DictReader(stream))
        self.assertEqual([r["coin"] for r in rows], ["SOL", "XRP"] * 2)
        self.assertEqual([r["is_xrp"] for r in rows], ["0", "1"] * 2)
        self.assertNotIn("is_eth", rows[0])
        self.assertEqual(tuple(rows[0])[6:-1], FEATURE_COLUMNS[1:])

    def test_reject_invalid_pairs(self):
        for pair in (("BTC", "BTC"), ("BTC", "DOGE"), ("ETH",)):
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, "distinct assets"):
                list(examples(self.db, pair=pair))

    def test_later_prices_and_outcomes_cannot_change_features(self):
        initial = list(examples(self.db))
        with self.db:
            self.db.execute("UPDATE snapshots SET spot_usd=1, yes_bid_cents=0 WHERE observed_at>?", (START+300,))
            self.db.execute("UPDATE markets SET settlement_price_usd=99,result='no' WHERE coin='BTC'")
        changed = list(examples(self.db))
        self.assertNotEqual(initial[0]["label_yes"], changed[0]["label_yes"])
        for before, after in zip(initial, changed, strict=True):
            self.assertEqual({k: before[k] for k in FEATURE_COLUMNS}, {k: after[k] for k in FEATURE_COLUMNS})

    def test_future_observation_with_rounded_bucket_is_excluded(self):
        # The sampler can wake milliseconds after a checkpoint and round its bucket down.
        self.db.execute("""UPDATE snapshots SET bucket_ts=?, observed_at=?, spot_ts=?, book_ts=?
            WHERE source='live_5s' AND ticker LIKE 'BTC%' AND bucket_ts=?""",
            (START+300, START+300.001, START+300, START+300, START+295))
        self.assertEqual(list(examples(self.db, LIVE)), [])
        self.assertEqual(len(list(examples(self.db, HISTORY))), 2)

    def test_missing_peer_checkpoint_and_unresolved_outcome(self):
        self.add_pair(START + 900)
        self.db.execute("UPDATE snapshots SET quality='stale_spot' WHERE ticker LIKE 'ETH%' AND bucket_ts=?",
                        (START+120,))
        self.db.execute("UPDATE markets SET result=NULL, status='active' WHERE open_ts=? AND coin='BTC'",
                        (START+900,))
        skipped = Counter()
        self.assertEqual(list(examples(self.db, skipped=skipped)), [])
        self.assertEqual(skipped, {"missing or stale checkpoint": 1, "unresolved outcome": 1})
        btc, eth = examples(self.db, require_labels=False)
        self.assertIsNone(btc["label_yes"])
        self.assertEqual(eth["open_ts"], START + 900)

    def test_flat_prices_and_no_volume_are_finite(self):
        self.db.execute("UPDATE snapshots SET spot_usd=100, market_volume_1m=0")
        for row in examples(self.db):
            self.assertTrue(all(math.isfinite(row[key]) for key in FEATURE_COLUMNS))
            self.assertEqual(row["return_correlation"], 0)
            self.assertEqual(row["last_minute_volume_share"], 0)
            self.assertEqual(row["volatility_bps"], 0)

    def test_export_order_and_columns(self):
        self.add_pair(START - 900)
        path = self.path.with_suffix(".csv")
        labels, skipped = export(self.path, path)
        self.assertEqual(labels, {0: 2, 1: 2})
        self.assertFalse(skipped)
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([int(r["open_ts"]) for r in rows], [START-900, START-900, START, START])
        self.assertEqual([r["coin"] for r in rows], ["BTC", "ETH"] * 2)
        self.assertEqual(tuple(rows[0])[5:-1], FEATURE_COLUMNS)
        self.assertNotIn("label_yes", FEATURE_COLUMNS)
        self.assertNotIn("settlement_price_usd", rows[0])
