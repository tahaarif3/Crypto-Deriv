import asyncio
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from websockets.asyncio.server import serve

from config import Strategy
from market import (
    Book,
    Market,
    MarketScanner,
    Spot,
    active_market,
    parse_orderbook,
)
from strategies.fade import FadeSnapshot as Snapshot, FadeTracker, advance_arms, assess, evaluate, theta_rejection

NOW = datetime(2026, 1, 15, 17, 35, tzinfo=UTC)
OPEN = NOW - timedelta(minutes=5)
CLOSE = OPEN + timedelta(minutes=15)


def snapshot():
    btc = Market("BTC", "KXBTC15M-A", D(10000), OPEN, CLOSE, D(25000), Book(D(50), D(49), D(7), D(4)))
    eth = Market("ETH", "KXETH15M-A", D(1000), OPEN, CLOSE, D(2500), Book(D(72), D(26), D(5), D(9)))
    return Snapshot({"BTC": btc, "ETH": eth}, {"BTC": Spot(D(10000), NOW), "ETH": Spot(D("1000.45"), NOW)}, {}, NOW)


def change_market(snap, coin, **changes):
    return replace(snap, markets={**snap.markets, coin: replace(snap.markets[coin], **changes)})


class PublicDataTest(unittest.TestCase):
    def test_reciprocal_book_uses_highest_bid_and_fractional_depth(self):
        book = parse_orderbook({"orderbook_fp": {
            "yes_dollars": [["0.5150", "4.56"], ["0.5100", "17.10"], ["0.5200", "0.00"]],
            "no_dollars": [["0.4700", "8.30"]],
        }})
        self.assertEqual((book.yes_bid, book.yes_ask, book.no_bid, book.no_ask),
                         (D("51.5"), D(53), D(47), D("48.5")))
        self.assertEqual((book.spread, book.yes_depth, book.no_depth), (D("1.5"), D("4.56"), D("8.3")))
        legacy = parse_orderbook({"orderbook": {"yes": [[51, 2]], "no": None}})
        self.assertIsNone(legacy.yes_ask)
        self.assertIsNone(legacy.spread)
        self.assertEqual(legacy.no_ask, 49)

    def test_handover_and_current_fixed_point_fields(self):
        def row(start, end, suffix):
            return {"ticker": "KXBTC15M-" + suffix, "open_time": start.isoformat(), "close_time": end.isoformat(),
                        "floor_strike": 10000.12, "volume_fp": "25000.01", "yes_bid_dollars": "0.48",
                        "yes_ask_dollars": "0.50", "no_bid_dollars": "0.50", "no_ask_dollars": "0.52"}
        past = row(OPEN - timedelta(minutes=15), OPEN, "old")
        present = row(OPEN, CLOSE, "active")
        future = row(CLOSE, CLOSE + timedelta(minutes=15), "future")
        market = active_market([past, future, present], "BTC", OPEN)
        self.assertEqual((market.ticker, market.strike, market.volume),
                         ("KXBTC15M-active", D("10000.12"), D("25000.01")))
        self.assertEqual((market.yes_bid, market.yes_ask, market.no_bid, market.no_ask), (48, 50, 50, 52))
        self.assertIsNone(active_market([past, future], "BTC", OPEN))

    def test_bad_numeric_feed_is_rejected(self):
        for price in ("NaN", "Infinity", "1.1", "-0.01"):
            with self.subTest(price=price), self.assertRaises(ValueError):
                parse_orderbook({"orderbook_fp": {"yes_dollars": [[price, "1"]]}})


def trigger_snapshot(side="Down", remaining=600, *, target=None):
    # A five-second aligned reference instant makes the closed bins unambiguous.
    snap = snapshot()
    target = target or ("ETH" if side == "Down" else "BTC")
    anchor = "BTC" if target == "ETH" else "ETH"
    target_strike, anchor_strike = snap.markets[target].strike, snap.markets[anchor].strike
    near = D("-0.0001") if side == "Down" else D("0.0001")
    anchor_price = anchor_strike * (1 + near)
    closed = NOW + timedelta(seconds=remaining)
    opened = closed - timedelta(minutes=15)
    for coin in snap.markets:
        snap = change_market(snap, coin, open_time=opened, close_time=closed)
    arm_time = NOW - timedelta(seconds=20)
    cheap = Book(D(72), D(26)) if side == "Down" else Book(D(26), D(72))
    snap = change_market(snap, target, book=cheap)
    snap = change_market(snap, anchor, book=Book(D(50), D(49)))
    sign = 1 if side == "Down" else -1
    stretch = target_strike * (1 + D("0.0005") * sign)
    snap = replace(snap, polled_at=arm_time,
                   spots={target: Spot(stretch, arm_time), anchor: Spot(anchor_price, arm_time)})
    arms = advance_arms(snap, Strategy(), arm_time)
    samples = {coin: [] for coin in snap.markets}
    for seconds, fraction in ((-12, "0.0004"), (-7, "0.0003"), (-2, "0.0002")):
        instant = NOW + timedelta(seconds=seconds)
        samples[target].append(Spot(target_strike * (1 + D(fraction) * sign), instant))
        samples[anchor].append(Spot(anchor_price, instant))
    book = Book(D(55), D(43), D(7), D("8.25")) if side == "Down" else Book(D(43), D(55), D("9.5"), D(7))
    snap = change_market(snap, target, book=book)
    return replace(snap, polled_at=NOW, arms=arms,
                   samples={coin: tuple(ticks) for coin, ticks in samples.items()},
                   spots={coin: Spot(ticks[-1].price, NOW) for coin, ticks in samples.items()})


class StrategyTest(unittest.TestCase):
    def test_bullish_break_above_both_closes_and_live_confirmation(self):
        for coin in ("BTC", "ETH"):
            snap = trigger_snapshot("Up", target=coin)
            self.assertIsNotNone(assess(snap, Strategy(), False, NOW).plan)
            unit = snap.markets[coin].strike * D("0.00001")
            ticks = snap.samples[coin]
            start = ticks[0].price
            # Changes in units from the first close, with all three prices still below strike.
            for moves, live_move, qualifies in (
                ((0, -1, 1), 1, True),    # Middle dip, fresh high holds.
                ((0, 0, 1), 2, True),     # Middle plateau, fresh high advances.
                ((0, 2, 1), 1, False),    # Up overall but below the middle peak.
                ((0, 1, 1), 1, False),    # Ties the middle peak.
                ((0, -2, 0), 0, False),   # Ties the first close.
                ((0, -2, -1), -1, False), # Recovers only part of the dip.
                ((0, -1, 1), 0, False),   # The live price gave back the fresh high.
            ):
                with self.subTest(coin=coin, moves=moves, live_move=live_move):
                    bars = tuple(replace(tick, price=start + unit * step) for tick, step in zip(ticks, moves))
                    changed = replace(snap, samples={**snap.samples, coin: bars},
                                      spots={**snap.spots, coin: Spot(start + unit * live_move, NOW)})
                    decision = assess(changed, Strategy(expanded_buys=True), False, NOW)
                    if qualifies:
                        self.assertIsNotNone(decision.plan, decision.reasons)
                        self.assertEqual((decision.evaluation.signal.target.coin, decision.evaluation.signal.side),
                                         (coin, "Up"))
                    else:
                        self.assertIsNone(decision.evaluation.signal)
                        self.assertIsNone(decision.plan)
                    self.assertIsNone(assess(changed, Strategy(), False, NOW).plan)

    def test_down_still_needs_two_consecutive_falling_closes(self):
        snap = trigger_snapshot("Down")
        ticks = snap.samples["ETH"]
        # Mirror the qualifying Up dip: middle price rises before the third makes a new low.
        bars = (ticks[0], replace(ticks[1], price=ticks[0].price + D(".01")), ticks[2])
        changed = replace(snap, samples={**snap.samples, "ETH": bars})
        self.assertIsNotNone(assess(snap, Strategy(), False, NOW).plan)
        for enabled in (True, False):
            self.assertIsNone(assess(changed, Strategy(expanded_buys=enabled), False, NOW).plan)

    def test_expanded_btc_buy_combines_extension_gap_and_bounded_positive_anchor(self):
        settings = Strategy(expanded_buys=True, arm_max_cents=39, eth_overextended_pct=D(".035"))
        normal = replace(settings, expanded_buys=False)
        later = trigger_snapshot("Up", target="BTC")
        arm_time = NOW - timedelta(seconds=20)
        early = change_market(later, "BTC", book=Book(D(38), D(60)))  # 39¢ passive entry.
        early = change_market(early, "ETH", book=Book(D(50), D(49)))  # 11¢ initial gap.
        early = replace(early, arms={}, polled_at=arm_time,
                        spots={"BTC": Spot(D(9996), arm_time), "ETH": Spot(D("1000.3"), arm_time)})
        key = (early.markets["BTC"].ticker, "Up")
        arms = advance_arms(early, settings, arm_time)
        self.assertEqual((arms[key].target_delta, arms[key].anchor_delta, arms[key].gap_cents),
                         (D("-.040"), D(".030"), 11))
        self.assertNotIn(key, advance_arms(early, normal, arm_time))

        def set_spot(snap, coin, price):
            return replace(snap, spots={**snap.spots, coin: replace(snap.spots[coin], price=D(price))})

        for bad in (set_spot(early, "BTC", "9996.01"), set_spot(early, "ETH", "1000.3001"),
                    set_spot(early, "ETH", "999.7499"), change_market(early, "ETH", book=Book(D(49), D(50)))):
            self.assertNotIn(key, advance_arms(bad, settings, arm_time))
        self.assertIn(key, advance_arms(set_spot(early, "ETH", "999.75"), settings, arm_time))
        # Even a configured 1¢ divergence still needs a full 1¢ under the expanded profile.
        floor = replace(settings, min_divergence_cents=1, anchor_min_cents=38)
        for quote, allowed in (("39.99", False), ("40", True)):
            snap = change_market(early, "ETH", book=Book(D(quote), 99 - D(quote)))
            self.assertEqual(key in advance_arms(snap, floor, arm_time), allowed)

        anchor_bars = tuple(replace(t, price=D(p)) for t, p in
                            zip(later.samples["ETH"], ("1000.26", "1000.28", "1000.30")))
        later = replace(set_spot(later, "ETH", "1000.3"), arms=arms,
                        samples={**later.samples, "ETH": anchor_bars})
        decision = assess(later, settings, False, NOW)
        self.assertEqual((decision.evaluation.signal.target.coin, decision.plan.entry_cents), ("BTC", 44))
        self.assertIsNone(assess(later, normal, False, NOW).plan)
        for price in ("1000", "999.99", "1000.301"):
            with self.subTest(anchor=price):
                bad = set_spot(later, "ETH", price)
                self.assertIsNone(assess(bad, settings, False, NOW).plan)
                tracker = FadeTracker(lambda: settings)
                tracker.arms = dict(arms)
                tracker.on_tick(later.markets["ETH"], later.spots["ETH"], bad.spots["ETH"])
                self.assertNotIn(key, tracker.arms)
        self.assertNotIn(key, advance_arms(set_spot(later, "ETH", "1000.301"), settings, NOW))
        for index in range(3):
            bad_bars = list(anchor_bars)
            bad_bars[index] = replace(bad_bars[index], price=D("999.99"))
            bad = replace(later, samples={**later.samples, "ETH": tuple(bad_bars)})
            self.assertIsNone(assess(bad, settings, False, NOW).plan)
        for bad in (replace(later, arms={}), set_spot(later, "BTC", "10000"),
                    change_market(later, "BTC", book=Book(D(43), D(54), D(10), D(10))),
                    change_market(later, "BTC", book=Book(D(43), D(55), D(3), D(10))),
                    change_market(later, "ETH", book=Book(D(47), D(52)))):
            self.assertIsNone(assess(bad, settings, False, NOW).plan)

    def test_expanded_profile_preserves_eth_stretch_and_down_arming_limits(self):
        settings = Strategy(expanded_buys=True, arm_max_cents=39, eth_overextended_pct=D(".035"))
        for coin, side, delta, anchor_delta, gap, qualifies in (
            ("ETH", "Up", "-.0349", ".01", 11, False),
            ("ETH", "Up", "-.035", ".01", 11, True),
            ("BTC", "Down", ".04", "-.01", 12, False),
            ("BTC", "Down", ".05", "-.01", 11, False),
            ("BTC", "Down", ".05", "-.030", 12, False),
            ("BTC", "Down", ".05", "-.025", 12, True),
        ):
            with self.subTest(coin=coin, side=side, delta=delta, anchor=anchor_delta, gap=gap):
                other = "BTC" if coin == "ETH" else "ETH"
                snap = snapshot()
                target = Book(D(39), D(60)) if side == "Up" else Book(D(60), D(39))
                ref = D(39 + gap)
                anchor = Book(ref, 99 - ref) if side == "Up" else Book(99 - ref, ref)
                snap = change_market(change_market(snap, coin, book=target), other, book=anchor)
                snap = replace(snap, spots={
                    name: Spot(snap.markets[name].strike * (1 + D(pct) / 100), NOW)
                    for name, pct in ((coin, delta), (other, anchor_delta))
                })
                self.assertEqual((snap.markets[coin].ticker, side) in advance_arms(snap, settings, NOW), qualifies)

    def test_wider_eth_arm_still_requires_a_later_42_cent_entry(self):
        settings = Strategy(arm_max_cents=39, eth_overextended_pct=D("0.035"))
        arm_time = NOW - timedelta(seconds=20)
        early = change_market(snapshot(), "ETH", book=Book(D(60), D(38)))
        early = change_market(early, "BTC", book=Book(D(47), D(52)))
        early = replace(early, polled_at=arm_time,
                        spots={"ETH": Spot(D("1000.35"), arm_time), "BTC": Spot(D(9999), arm_time)})
        self.assertFalse(advance_arms(early, Strategy(), arm_time))
        arms = advance_arms(early, settings, arm_time)
        arm = arms[(early.markets["ETH"].ticker, "Down")]
        self.assertEqual((arm.price_cents, arm.target_delta, arm.gap_cents), (39, D("0.035"), 13))
        self.assertIsNone(assess(replace(early, arms=arms), settings, False, arm_time).plan)

        later = replace(trigger_snapshot(), arms=arms)
        for price, eligible in ((D(39), False), (D("41.99"), False), (D(42), True)):
            with self.subTest(entry=price):
                book = Book(99 - price, price, D(7), D(9))  # A 1¢ spread leaves the passive limit at the bid.
                result = assess(change_market(later, "ETH", book=book), settings, False, NOW)
                if eligible:
                    self.assertEqual(result.evaluation.signal.arm, arm)
                    self.assertEqual(result.plan.entry_cents, price)
                else:
                    self.assertIsNone(result.evaluation.signal)
                    self.assertIsNone(result.plan)

    def test_cheap_quote_arms_but_never_fires(self):
        snap = snapshot()
        arms = advance_arms(snap, Strategy(), NOW)
        arm = arms[(snap.markets["ETH"].ticker, "Down")]
        self.assertEqual((arm.price_cents, arm.gap_cents), (27, 22))
        self.assertIsNone(evaluate(replace(snap, arms=arms), Strategy(), NOW).signal)
        near = replace(trigger_snapshot(), arms={})
        self.assertIsNone(evaluate(near, Strategy(), NOW).signal)
        self.assertFalse(advance_arms(near, Strategy(), NOW))

    def test_later_primary_and_secondary_trigger_after_original_gap_disappears(self):
        for side, coin, gap, depth in (("Down", "ETH", 5, "8.25"), ("Up", "BTC", 6, "9.5")):
            with self.subTest(side=side):
                snap = trigger_snapshot(side)
                signal = evaluate(snap, Strategy(), NOW).signal
                self.assertEqual((signal.target.coin, signal.side, signal.entry_cents, signal.gap_cents),
                                 (coin, side, 44, gap))
                self.assertEqual((signal.arm.price_cents, signal.bid_depth, len(signal.samples)), (27, D(depth), 3))
                self.assertEqual(signal.valid_until, NOW + timedelta(seconds=5))

    def test_arm_uses_same_side_anchor_bid_less_actual_passive_limit(self):
        snap = change_market(snapshot(), "ETH", book=Book(D(66), D(32)))
        snap = change_market(snap, "BTC", book=Book(D(55), D(44)))
        self.assertFalse(advance_arms(snap, Strategy(), NOW))
        snap = change_market(snap, "BTC", book=Book(D(54), D(45)))
        arms = advance_arms(snap, Strategy(), NOW)
        self.assertEqual(next(iter(arms.values())).gap_cents, 12)
        snap = change_market(snap, "ETH", book=Book(D(75), D(23)))
        self.assertEqual(next(iter(advance_arms(snap, Strategy(), NOW).values())).price_cents, 24)

    def test_hard_theta_gate_uses_real_seconds(self):
        for remaining, price, allowed in (
            (239.99, 52, False), (240, 35, True), (389.99, 34, False), (389.99, 35, True),
            (390, 34, False), (390, 35, True), (600, 34, False), (600.01, 34, True),
            (810, 42, True), (810.01, 52, False),
        ):
            with self.subTest(remaining=remaining, price=price):
                self.assertEqual(theta_rejection(remaining, D(price), Strategy()) is None, allowed)
        for remaining, allowed in ((239.99, False), (240, True), (810, True), (810.01, False)):
            self.assertEqual(bool(evaluate(trigger_snapshot(remaining=remaining), Strategy(), NOW).signal), allowed)

    def test_reject_stale_or_missing_bins_and_latest_reversal(self):
        snap = trigger_snapshot()
        original = snap.samples["ETH"]
        def with_bars(coin, bars):
            return replace(snap, samples={**snap.samples, coin: bars})
        for bad in (
            with_bars("ETH", original[:2]),
            with_bars("ETH", tuple(replace(t, time=t.time - timedelta(seconds=5)) for t in original)),
            with_bars("ETH", (original[0], replace(original[1], price=original[0].price), original[2])),
            with_bars("ETH", (original[0], replace(original[1], time=original[0].time), original[2])),
            with_bars("BTC", (replace(snap.samples["BTC"][0], price=D(10000)), *snap.samples["BTC"][1:])),
            replace(snap, spots={**snap.spots, "ETH": Spot(D("1000.21"), NOW)}),
            replace(snap, spots={**snap.spots, "ETH": Spot(D("999.99"), NOW)}),
            replace(snap, spots={**snap.spots, "BTC": Spot(D(10000), NOW)}),
            replace(snap, spots={**snap.spots, "BTC": Spot(D(9990), NOW)}),
            replace(snap, polled_at=NOW - timedelta(seconds=9)),
            replace(snap, spots={**snap.spots, "ETH": Spot(D("1000.19"), NOW - timedelta(seconds=16))}),
        ):
            with self.subTest(snapshot=bad):
                self.assertIsNone(evaluate(bad, Strategy(), NOW).signal)

    def test_spread_liquidity_pair_and_price_bounds_at_trigger(self):
        snap = trigger_snapshot()
        for scenario in (
            change_market(snap, "ETH", book=Book(D(54), D(43))),
            change_market(snap, "ETH", book=Book(D(57), D(43))),
            change_market(snap, "BTC", book=Book(D(55), D(52))),
            change_market(snap, "BTC", book=Book(D(14), D(85))),
            change_market(snap, "BTC", book=Book(D(50))),
            change_market(snap, "ETH", volume=D("2499.99")),
            change_market(snap, "BTC", volume=D("24999.99")),
            change_market(snap, "ETH", ticker="KXETH15M-B"),
            change_market(snap, "BTC", ticker="KXBTC15M-B"),
            change_market(snap, "ETH", close_time=CLOSE + timedelta(minutes=1)),
            change_market(snap, "ETH", book=Book(D(46), D(52))),
            change_market(snap, "ETH", book=Book(D(58), D(40))),
        ):
            with self.subTest(snapshot=scenario):
                self.assertIsNone(evaluate(scenario, Strategy(), NOW).signal)
        for yes, no, desired in ((57, 41, 42), (47, 51, 52)):
            result = evaluate(change_market(snap, "ETH", book=Book(D(yes), D(no))), Strategy(), NOW)
            self.assertEqual(result.signal.entry_cents, desired)

    def test_arms_drop_when_window_market_or_data_quality_changes(self):
        snap = trigger_snapshot()
        for bad in (
            replace(snap, errors={"Coinbase": "disconnected"}), replace(snap, spots={}),
            change_market(snap, "ETH", ticker="KXETH15M-B"), change_market(snap, "BTC", ticker="KXBTC15M-B"),
            change_market(snap, "BTC", book=Book()), change_market(snap, "ETH", volume=D(0)),
            replace(snap, spots={**snap.spots, "ETH": Spot(D("999.99"), NOW)}),
            replace(snap, spots={**snap.spots, "BTC": Spot(D(9990), NOW)}),
        ):
            with self.subTest(snapshot=bad):
                self.assertFalse(advance_arms(bad, Strategy(), NOW))
        self.assertFalse(evaluate(replace(snap, spots={}), Strategy(), NOW).coherent)
        self.assertTrue(evaluate(change_market(snap, "ETH", volume=D(0)), Strategy(), NOW).coherent)

    def test_exchange_event_time_closes_and_intra_poll_arm_invalidation(self):
        tracker = FadeTracker()
        scanner = MarketScanner("https://example.invalid", on_tick=tracker.on_tick, on_reset=tracker.reset)
        snap = trigger_snapshot()
        scanner._markets = dict(snap.markets)
        tracker.arms = dict(snap.arms)
        for seconds, value in ((-6, "9999"), (-5, "9999.3"), (-2, "9999.4"), (-3, "9999.2")):
            scanner._record_tick("BTC", Spot(D(value), NOW + timedelta(seconds=seconds)), NOW)
        self.assertEqual([s.price for s in scanner.snapshot().samples["BTC"]], [D(9999), D("9999.4")])
        self.assertTrue(tracker.arms)
        scanner._record_tick("BTC", Spot(D(10001), NOW), NOW)
        self.assertFalse(tracker.arms)


class FeedTest(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_consumer_cannot_miss_arming_or_momentum(self):
        tracker = FadeTracker()
        scanner = MarketScanner("https://example.invalid", on_tick=tracker.on_tick, on_reset=tracker.reset)
        clock = NOW - timedelta(seconds=19)
        markets = dict(snapshot().markets)
        blocked, release = asyncio.Event(), asyncio.Event()
        confirmed = asyncio.get_running_loop().create_future()
        notifications = []

        def notify(snap, now):
            tracker.on_poll(snap, now)
            notifications.append(scanner.snapshot().polled_at)

        async def discover(_session, coin):
            return markets[coin]

        async def consume(snap):
            if not blocked.is_set():
                blocked.set()
                await release.wait()
            signal = evaluate(tracker.snapshot(snap), Strategy(), clock).signal
            if signal and not confirmed.done():
                confirmed.set_result(signal)

        async def publish(seconds, price):
            nonlocal clock
            clock = NOW + timedelta(seconds=seconds)
            scanner._record_tick("ETH", Spot(D(price), clock), clock)
            scanner._record_tick("BTC", Spot(D(9999), clock), clock)
            while scanner.snapshot().polled_at != clock:
                await asyncio.sleep(0.005)

        scanner._discover = discover
        scanner._coinbase = AsyncMock()
        with patch("market._now", side_effect=lambda: clock), patch("market.POLL_SECONDS", 0.02):
            running = asyncio.create_task(scanner.run(consume, on_poll=notify))
            try:
                async with asyncio.timeout(3):
                    await blocked.wait()
                    await publish(-16, "1000.5")
                    self.assertTrue(tracker.arms)
                    markets["ETH"] = replace(markets["ETH"], book=Book(D(55), D(43), D(7), D(9)))
                    for seconds, price in ((-12, "1000.4"), (-7, "1000.3"), (-2, "1000.2"), (0, "1000.19")):
                        await publish(seconds, price)
                    for seconds in (-16, -12, -7, -2, 0):
                        self.assertIn(NOW + timedelta(seconds=seconds), notifications)
                    release.set()
                    self.assertEqual((await confirmed).entry_cents, 44)
            finally:
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await running

    async def test_public_scanner_from_both_network_feeds_to_callback(self):
        opened = datetime.now(UTC) - timedelta(minutes=5)
        closed = opened + timedelta(minutes=15)
        async def markets(request):
            self.assertEqual(request.query["status"], "open")
            ticker = request.query["series_ticker"] + "-mock"
            return web.json_response({"markets": [{"ticker": ticker, "status": "active",
                "open_time": opened.isoformat(), "close_time": closed.isoformat(), "floor_strike": 1000,
                "volume_fp": "25000.00"}], "cursor": ""})

        async def orderbook(request):
            yes, no = ("0.72", "0.26") if "ETH" in request.match_info["ticker"] else ("0.50", "0.49")
            return web.json_response({"orderbook_fp": {"yes_dollars": [[yes, "4.13"]], "no_dollars": [[no, "7.91"]]}})

        async def tick(stream):
            subscription = json.loads(await stream.recv())
            self.assertEqual(set(subscription["product_ids"]), {"ETH-USD", "BTC-USD"})
            self.assertEqual(subscription["channels"], ["ticker"])
            for coin, price in (("ETH", "1000.52"), ("BTC", "1000")):
                await stream.send(json.dumps({"type": "ticker", "product_id": coin + "-USD",
                                              "time": datetime.now(UTC).isoformat(), "price": price}))
            await stream.wait_closed()

        received = asyncio.get_running_loop().create_future()
        async def consume(snap):
            snap = tracker.snapshot(snap)
            if snap.arms and not received.done():
                self.assertIsNone(evaluate(snap, Strategy()).signal)
                received.set_result(next(iter(snap.arms.values())))

        app = web.Application()
        app.add_routes([web.get("/markets", markets), web.get("/markets/{ticker}/orderbook", orderbook)])
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        tracker = FadeTracker()
        scanner = MarketScanner(f"http://127.0.0.1:{runner.addresses[0][1]}",
                                on_tick=tracker.on_tick, on_reset=tracker.reset)
        async with serve(tick, "127.0.0.1", 0) as ws_server:
            endpoint = f"ws://127.0.0.1:{ws_server.sockets[0].getsockname()[1]}"
            with patch("market.COINBASE_URL", endpoint), patch("market.POLL_SECONDS", 0.1):
                running = asyncio.create_task(scanner.run(consume, on_poll=tracker.on_poll))
                try:
                    self.assertEqual((await asyncio.wait_for(received, 5)).side, "Down")
                    self.assertFalse(scanner.snapshot().errors)
                finally:
                    running.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await running

    async def test_rate_limit_survives_rollover_and_retries(self):
        scanner = MarketScanner("https://example.invalid")
        rate_limited = aiohttp.ClientResponseError(None, (), status=429, headers={"Retry-After": "60"})
        scanner._discover = AsyncMock(side_effect=[rate_limited, snapshot().markets["ETH"]])
        with self.assertLogs("market", "WARNING"):
            self.assertIsNone(await scanner._poll_coin(None, "ETH", False))
        self.assertIsNone(await scanner._poll_coin(None, "ETH", True))
        self.assertEqual(scanner._discover.await_count, 1)
        self.assertIn("429", scanner.snapshot().errors["ETH"])
        scanner._retry["ETH"].after = 0
        self.assertIsNotNone(await scanner._poll_coin(None, "ETH", False))
        self.assertNotIn("ETH", scanner.snapshot().errors)

    async def test_websocket_reconnect_discards_ticks_from_disconnected_session(self):
        scanner = MarketScanner("https://example.invalid")
        connections = 0
        restored = asyncio.Event()

        async def feed(socket):
            nonlocal connections
            connections += 1
            await socket.recv()
            coin = "ETH" if connections == 1 else "BTC"
            await socket.send(json.dumps({"type": "ticker", "product_id": coin + "-USD",
                                          "price": "1000", "time": datetime.now(UTC).isoformat()}))
            if connections == 1:
                await socket.close()
            else:
                await socket.send(json.dumps({"type": "subscriptions", "channels": []}))
                restored.set()
                await socket.wait_closed()

        async with serve(feed, "127.0.0.1", 0) as server:
            endpoint = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            with patch("market.COINBASE_URL", endpoint), self.assertLogs("market", "WARNING"):
                running = asyncio.create_task(scanner._coinbase())
                try:
                    async with asyncio.timeout(5):
                        await restored.wait()
                        while "BTC" not in scanner.snapshot().spots:
                            await asyncio.sleep(0.01)
                    self.assertNotIn("ETH", scanner.snapshot().spots)
                    self.assertNotIn("Coinbase", scanner.snapshot().errors)
                finally:
                    running.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await running
