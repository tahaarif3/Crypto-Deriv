import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from strategies.lotto import evaluate_lotto
from market import Book, Market, MarketScanner, Snapshot, Spot, completed_samples

NOW = datetime(2026, 11, 28, 18, 14, tzinfo=UTC)


def ask_book(side, ask=17, spread=2):
    ask, spread = D(str(ask)), D(str(spread))
    own, opposite = ask - spread, 100 - ask
    prices = (own, opposite) if side == "Up" else (opposite, own)
    return Book(*prices, yes_depth=D("8.75"), no_depth=D("6.25"))


def series(snap, coin, deltas, live=None):
    strike = snap.markets[coin].strike
    def spot(pct, seconds):
        return Spot(strike * (1 + D(str(pct)) / 100), NOW + timedelta(seconds=seconds))
    bars = tuple(spot(d, seconds) for d, seconds in zip(deltas, (-17, -12, -7, -2), strict=True))
    latest = spot(deltas[-1] if live is None else live, 0)
    return replace(snap, spots={**snap.spots, coin: latest}, samples={**snap.samples, coin: bars})


def setup(coin="BTC", side="Up", seconds=90):
    other = "ETH" if coin == "BTC" else "BTC"
    closed = NOW + timedelta(seconds=seconds)
    markets = {c: Market(c, f"KX{c}15M-A", D(strike), closed - timedelta(minutes=15), closed,
                         D(0), ask_book(side) if c == coin else Book()) for c, strike in (("BTC", 10000), ("ETH", 1000))}
    snap = Snapshot(markets, {}, {}, NOW)
    direction = 1 if side == "Up" else -1
    snap = series(snap, coin, [direction * D(x) for x in ("-.07", "-.06", "-.05", "-.04")])
    return series(snap, other, [direction * D(x) for x in ("-.003", "-.001", ".002", ".003")])


def change_market(snap, coin="BTC", **updates):
    return replace(snap, markets={**snap.markets, coin: replace(snap.markets[coin], **updates)})


class LottoTest(unittest.TestCase):
    def result(self, snap):
        return evaluate_lotto(snap, NOW)

    def test_both_coins_both_sides_without_fade_setup_or_volume(self):
        for coin in ("BTC", "ETH"):
            for side in ("Up", "Down"):
                with self.subTest(coin=coin, side=side):
                    decision = self.result(setup(coin=coin, side=side))
                    self.assertTrue(decision.coherent)
                    self.assertEqual(len(decision.signals), 1)
                    signal = decision.signals[0]
                    self.assertEqual((signal.target.coin, signal.side, signal.ask_cents), (coin, side, 17))
                    self.assertEqual(signal.ask_depth, D("6.25") if side == "Up" else D("8.75"))
                    self.assertEqual(signal.distance_pct, D("-.04") if side == "Up" else D(".04"))
                    self.assertEqual(signal.speed_pct_per_second, D(".002"))
                    self.assertEqual(signal.seconds_to_strike, 20)
                    self.assertEqual(signal.valid_until, NOW + timedelta(seconds=5))
                    self.assertIn("crossed", decision.reasons[coin])

    def test_exact_time_price_spread_and_distance_edges(self):
        for seconds, allowed in ((44.999, False), (45, True), (150, True), (150.001, False)):
            with self.subTest(seconds=seconds):
                self.assertEqual(bool(self.result(setup(seconds=seconds)).signals), allowed)
        for ask, spread, allowed in ((9.99, 1, False), (10, 2, True), (20, 2, True), (20.01, 1, False),
                                      (17, 0, True), (17, -1, False), (17, 2.01, False)):
            with self.subTest(ask=ask, spread=spread):
                self.assertEqual(bool(self.result(change_market(setup(), book=ask_book("Up", ask, spread))).signals),
                                 allowed)
        for distance, allowed in ((".02999", False), (".030", True), (".060", True), (".06001", False)):
            final = -D(distance)
            snap = series(setup(), "BTC", [final - shift for shift in map(D, (".03", ".02", ".01", "0"))])
            self.assertEqual(bool(self.result(snap).signals), allowed)

    def test_runway_includes_exact_boundary_and_sets_send_deadline(self):
        # Four closes cover 15 seconds. A 0.01% move and 0.04% left imply 60s to strike.
        deltas = ["-.050", "-.047", "-.044", "-.040"]
        for remaining, allowed in ((59.999, False), (60, True), (61, True)):
            snap = series(setup(seconds=remaining), "BTC", deltas)
            decision = self.result(snap)
            self.assertEqual(bool(decision.signals), allowed)
            if allowed:
                self.assertEqual(decision.signals[0].valid_until, NOW + timedelta(seconds=remaining - 60))
            else:
                self.assertIn("to strike", decision.reasons["BTC"])

    def test_missing_or_reversing_target_evidence_suppresses_entry(self):
        snap = setup()
        for deltas, live in (
            (["-.04", "-.06", "-.05", "-.04"], "-.04"),
            (["-.07", "-.05", "-.05", "-.04"], "-.04"),
            (["-.07", "-.06", "-.05", "-.04"], "-.04001"),
        ):
            self.assertFalse(self.result(series(snap, "BTC", deltas, live)).signals)
        for coin in ("BTC", "ETH"):
            missing = list(snap.samples[coin])
            del missing[1]
            changed = replace(snap, samples={**snap.samples, coin: tuple(missing)})
            self.assertFalse(self.result(changed).signals)

    def test_anchor_must_demonstrate_an_aligned_cross_or_imminent_break(self):
        for deltas, live, reason in (
            ([".45", ".45", ".45", ".45"], ".45", None),
            ([".45", ".45", ".44", ".45"], ".451", "beyond"),
            ([".01", ".02", ".03", ".04"], ".039", None),
            (["-.1", "-.08", "-.06", "-.04"], "-.04", None),
            (["-.10", "-.07", "-.04", "-.01"], "-.01", "approaching"),
            (["-.10", "-.07", "-.04", "-.01"], "-.011", None),
            (["-.10", "-.07", "-.04", "0"], "0", "approaching"),
            (["-.02", ".01", ".01", ".01"], ".01", "crossed"),
            (["-.02", ".01", ".01", "-.01"], "-.01", None),
        ):
            with self.subTest(deltas=deltas, live=live):
                decision = self.result(series(setup(), "ETH", deltas, live))
                self.assertEqual(bool(decision.signals), reason is not None)
                if reason:
                    self.assertIn(reason, decision.signals[0].anchor_confirmation)

    def test_witnessed_anchor_cross_can_pull_back_while_still_across(self):
        for side, sign in (("Up", 1), ("Down", -1)):
            crossed = [sign * D(delta) for delta in ("-.01", "-.003", ".004", ".007")]
            for offset, allowed in ((".006", True), ("0", False), ("-.001", False)):
                with self.subTest(side=side, offset=offset):
                    snap = series(setup(side=side), "ETH", crossed, sign * D(offset))
                    decision = self.result(snap)
                    self.assertEqual(bool(decision.signals), allowed)
                    if allowed:
                        self.assertIn("crossed", decision.signals[0].anchor_confirmation)

    def test_current_or_future_observations_cannot_backfill_a_closed_interval(self):
        snap = setup()
        bars = snap.samples["BTC"][1:]
        for offset in (0, 1, 5):
            incomplete = Spot(D(9996), NOW + timedelta(seconds=offset))
            newer = replace(snap, samples={**snap.samples, "BTC": (*bars, incomplete)})
            self.assertFalse(self.result(newer).signals)
        future = NOW + timedelta(microseconds=1)
        for ahead in (replace(snap, polled_at=future),
                      replace(snap, spots={**snap.spots, "ETH": replace(snap.spots["ETH"], time=future)})):
            self.assertFalse(self.result(ahead).coherent)

    def test_neither_coin_masks_an_independent_target(self):
        snap = setup(seconds=90)
        for coin in ("BTC", "ETH"):
            snap = series(snap, coin, ["-.85", "-.62", "-.34", "-.04"])
            snap = change_market(snap, coin, book=ask_book("Up"))
        self.assertEqual({s.target.coin for s in self.result(snap).signals}, {"BTC", "ETH"})
        only_eth = self.result(change_market(snap, "BTC", book=Book()))
        self.assertEqual([s.target.coin for s in only_eth.signals], ["ETH"])

    def test_stale_feed_or_mismatched_windows_are_incoherent(self):
        snap = setup()
        for invalid in (
            replace(snap, errors={"Coinbase": "Disconnected"}), replace(snap, spots={}),
            replace(snap, polled_at=NOW - timedelta(seconds=8.001)),
            replace(snap, spots={**snap.spots, "ETH": replace(snap.spots["ETH"], time=NOW - timedelta(seconds=16))}),
            change_market(snap, "ETH", open_time=snap.markets["ETH"].open_time + timedelta(seconds=1)),
            change_market(snap, "BTC", close_time=NOW),
        ):
            decision = self.result(invalid)
            self.assertFalse(decision.coherent)
            self.assertFalse(decision.signals)

    def test_live_buffer_retains_four_completed_bars_plus_current(self):
        scanner = MarketScanner("https://example.invalid")
        for offset in (-17, -12, -7, -2, 0):
            moment = NOW + timedelta(seconds=offset)
            scanner._record_tick("ETH", Spot(D(1000 + offset), moment), moment)
        self.assertEqual(len(completed_samples(scanner.snapshot(), "ETH", NOW, count=4)), 4)
        self.assertEqual(len(completed_samples(scanner.snapshot(), "ETH", NOW)), 3)
