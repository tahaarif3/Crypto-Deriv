import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from market import Book, Market, Snapshot, Spot
from strategies.scalp import assess, rank_key, scalp_embed

NOW = datetime(2026, 12, 14, 16, 5, tzinfo=UTC)


def setup(coin="BTC", mode="FLIP", side="Up", *, ask=None, spread=1, remaining=301,
          offsets=None, live=None, velocity=None, strike="1000"):
    strike = D(strike)
    sign = 1 if side == "Up" else -1
    if offsets is None:
        offsets = (["-0.06"] * 10 + ["-0.04", "0.01", "0.03"] if mode == "FLIP" else
                   ["0.1"] * 9 + ["0.44", "0.46", "0.48", "0.50"])
    bars = tuple(Spot(strike + sign * D(str(offset)), NOW - timedelta(seconds=61 - i * 5))
                 for i, offset in enumerate(offsets))
    spot = Spot(strike + sign * D(str(live)), NOW) if live is not None else Spot(bars[-1].price, NOW)
    ask = D(ask if ask is not None else 50 if mode == "FLIP" else 65)
    bid = ask - D(spread)
    levels = (bid, 100 - ask) if side == "Up" else (100 - ask, bid)
    book = Book(*levels, D(1000), D(1000))
    close = NOW + timedelta(seconds=remaining)
    market = Market(coin, f"KX{coin}15M-TEST", strike, close - timedelta(minutes=15), close, D(0), book,
                    book_time=NOW)
    return Snapshot({coin: market}, {coin: spot}, {}, NOW, {coin: bars},
                    {coin: D(1)}, {coin: sign * D("0.2") if velocity is None else D(str(velocity))})


def signal(snapshot, coin="BTC"):
    result = assess(snapshot, coin, NOW)
    if result.signal is None:
        raise AssertionError(result.reason)
    return result.signal


class ScalpTest(unittest.TestCase):
    def test_flip_two_confirmed_moves_after_crossing_both_directions(self):
        for side in ("Up", "Down"):
            with self.subTest(side=side):
                snap = setup(side=side)
                found = signal(snap)
                self.assertEqual((found.mode, found.side, found.maker_cents), ("FLIP", side, 49))
                self.assertEqual(found.valid_until, NOW + timedelta(seconds=5))
                for closes in (["0.03", "0.04", "0.05"], ["-0.05", "-0.02", "0.03"], ["-0.05", "0.05", "0.04"]):
                    self.assertIsNone(assess(setup(side=side, offsets=["-0.06"] * 10 + closes), "BTC", NOW).signal)
        yes_to_no = setup(side="Down", offsets=["-0.06"] * 10 + ["0", "0.01", "0.03"])
        self.assertEqual(signal(yes_to_no).side, "Down")
        no_to_yes = setup(offsets=["-0.06"] * 10 + ["0", "0.01", "0.03"])
        self.assertIsNone(assess(no_to_yes, "BTC", NOW).signal)
        self.assertIsNone(assess(setup(side="Down", live=0), "BTC", NOW).signal)

    def test_surge_requires_directional_displacement_three_advances_and_sufficient_extension(self):
        for side in ("Up", "Down"):
            with self.subTest(side=side):
                found = signal(setup(mode="SURGE", side=side))
                self.assertEqual((found.mode, found.side), ("SURGE", side))
                for velocity in (0, -1 if side == "Up" else 1):
                    self.assertIsNone(assess(setup(mode="SURGE", side=side, velocity=velocity), "BTC", NOW).signal)
                for offsets in (["0.3", "0.6", "0.55", "0.65"], ["-0.1", "0.1", "0.5", "0.9"]):
                    self.assertIsNone(assess(setup(mode="SURGE", side=side, offsets=["0"] * 9 + offsets),
                                             "BTC", NOW).signal)
                self.assertIsNone(assess(setup(mode="SURGE", side=side, live="0.4999"), "BTC", NOW).signal)

    def test_time_and_price_edges(self):
        for mode, minimum, maximum, low, high in (("FLIP", 120, 750, 45, 58), ("SURGE", 210, 690, 60, 75)):
            with self.subTest(mode=mode):
                self.assertIsNotNone(signal(setup(mode=mode, ask=low, remaining=minimum)))
                self.assertIsNotNone(signal(setup(mode=mode, ask=high, remaining=maximum)))
                for remaining in (minimum - .01, maximum + .01):
                    self.assertIsNone(assess(setup(mode=mode, remaining=remaining), "BTC", NOW).signal)
        for ask in (44, 59, 76):
            self.assertIsNone(assess(setup(ask=ask), "BTC", NOW).signal)

    def test_independent_feeds_and_two_sided_dollar_liquidity(self):
        for coin, maximum in (("BTC", 2), ("ETH", 2), ("SOL", 3), ("XRP", 3)):
            snap = setup(coin, spread=maximum)
            found = signal(replace(snap, errors={"DOGE": "unrelated feed is down"}, polled_at=None), coin)
            self.assertEqual(found.maker_cents, 50 - maximum + 1)
            self.assertIsNone(found.sweep)
            self.assertIsNone(assess(setup(coin, spread=maximum + 1), coin, NOW).signal)
            market = snap.markets[coin]
            stale = replace(market, book_time=NOW - timedelta(seconds=9))
            self.assertIsNone(assess(replace(snap, markets={coin: stale}), coin, NOW).signal)
        for side in ("Up", "Down"):
            snap = setup(side=side, ask=51, spread=1)
            market = snap.markets["BTC"]
            for bid_contracts, ask_contracts, expected in ((500, 491, True), (499, 491, False), (500, 490, False)):
                b, a = D(bid_contracts), D(ask_contracts)
                y, n = (b, a) if side == "Up" else (a, b)
                book = replace(market.book, yes_depth=y, no_depth=n)
                check = assess(replace(snap, markets={"BTC": replace(market, book=book)}), "BTC", NOW)
                self.assertEqual(bool(check.signal), expected, (side, bid_contracts, ask_contracts))

    def test_realized_move_filter_responds_to_both_range_and_independent_volatility(self):
        snap = setup()
        needed = signal(snap).required_move
        self.assertGreater(needed, 0)
        self.assertIsNotNone(signal(replace(snap, range_60s={"BTC": needed})))
        self.assertIn("Dead chop", assess(replace(snap, range_60s={"BTC": needed / 2}), "BTC", NOW).reason)
        choppy = setup(offsets=["-0.5", "0.5"] * 5 + ["-0.04", "0.01", "0.03"])
        self.assertIn("Dead chop", assess(choppy, "BTC", NOW).reason)
        bars = snap.samples["BTC"]
        self.assertIsNotNone(signal(replace(snap, samples={"BTC": bars[:2] + bars[-3:]})))
        self.assertIsNone(assess(replace(snap, samples={"BTC": bars[:-2] + bars[-1:]}), "BTC", NOW).signal)
        self.assertIsNone(assess(replace(snap, velocity_30s={}), "BTC", NOW).signal)

    def test_price_plan_fee_cap_stop_split_and_optional_sweep(self):
        found = signal(setup(remaining=239))
        self.assertEqual((found.contracts, found.maker.all_in_usd, found.maker.target_net_usd,
                          found.maker.stop_net_usd), (4, D("2.04"), D("0.44"), D("-0.56")))
        self.assertEqual((found.sweep.contracts, found.sweep.all_in_usd, found.sweep.target_net_usd),
                         (4, D("2.08"), D("0.40")))
        self.assertEqual((found.target_cents, found.stop_cents, found.split), (64, 39, True))
        self.assertFalse(signal(setup(remaining=240)).split)
        self.assertFalse(signal(setup(remaining=239, live=0)).split)
        self.assertEqual(signal(setup(mode="SURGE", ask=75)).target_cents, 88)
        embed = scalp_embed(found, NOW, 17)
        self.assertEqual(embed.title, "[FLIP] BTC Yes · Maker 49¢ / Ask 50¢ (03:59 left)")
        self.assertTrue(embed.footer.text.startswith("Alert #17 · "))
        text = "\n".join(field.value for field in embed.fields)
        self.assertIn("hold 2", text)
        self.assertIn("$2.50", text)
        self.assertIn("3 consecutive losses", text)
        self.assertIn("5% daily drawdown", text)
        for ask, mode, count in ((75, "SURGE", 3), (48, "FLIP", 5)):
            odd = signal(setup(mode=mode, ask=ask, remaining=239))
            self.assertEqual(odd.contracts, count)
            exit_plan = next(field.value for field in scalp_embed(odd, NOW).fields if field.name == "Exit plan")
            self.assertIn(f"enter {count - 1} of {count}", exit_plan)
            self.assertIn(f"Sell {count // 2} at target and hold {count // 2}", exit_plan)

    def test_ranking_and_xrp_spot_precision(self):
        up = signal(setup(velocity=".002"))
        strong_down = signal(setup(side="Down", velocity="-.2"))
        wide = signal(setup(spread=2, velocity="1"))
        self.assertEqual(sorted((wide, up, strong_down), key=rank_key, reverse=True), [strong_down, up, wide])
        tiny = setup("XRP", strike="1.123456", offsets=["-.000010"] * 10 + ["-.000006", ".000001", ".000002"],
                     velocity=".000032")
        text = "\n".join(field.value for field in scalp_embed(signal(tiny, "XRP"), NOW).fields)
        self.assertIn("$1.123456", text)
        self.assertIn("+$0.000002", text)


if __name__ == "__main__":
    unittest.main()
