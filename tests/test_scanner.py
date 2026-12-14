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

from market import (
    COINS, DATASET_COINS, MAX_BOOK_AGE_SECONDS, PRODUCTS, SERIES,
    Market, MarketScanner, Spot, active_market, completed_samples, parse_orderbook,
)

START = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)


def listing(coin, opened=START):
    return dict(ticker=SERIES[coin] + "-" + str(int(opened.timestamp())), status="active",
                open_time=opened.isoformat(), close_time=(opened + timedelta(minutes=15)).isoformat(),
                strike_type="greater_or_equal", floor_strike="0.7211", volume_fp="100.50")


class FeedsTest(unittest.TestCase):
    def test_exact_series_and_window_handover(self):
        self.assertEqual(COINS, ("BTC", "ETH", "SOL", "XRP"))
        for coin in COINS:
            self.assertEqual(PRODUCTS[f"{coin}-USD"], coin)
            old = listing(coin, START - timedelta(minutes=15))
            new = {**listing(coin), "yes_bid_dollars": ""}
            future = listing(coin, START + timedelta(minutes=15))
            other = {**new, "ticker": "KXBADDATA-15M"}
            bad_duration = {**new, "close_time": (START + timedelta(minutes=30)).isoformat()}
            self.assertIsNone(active_market([old, future, other, bad_duration], coin, START))
            valid = active_market([new, future, old], coin, START)
            self.assertEqual((valid.ticker, valid.strike, valid.volume), (new["ticker"], D(".7211"), D("100.5")))
            for values in ({"floor_strike": ""}, {"floor_strike": 0}, {"strike_type": None}, {"strike_type": "greater"}):
                with self.subTest(coin=coin, values=values), self.assertRaises(ValueError):
                    active_market([{**new, **values}], coin, START)

    def test_complementary_books_depth_and_blanks(self):
        book = parse_orderbook({"orderbook_fp": {"yes_dollars": [[".51", 4], [".515", "3.25"], [".52", 0]],
                                                "no_dollars": [[".47", ".80"], [".47", ".25"]]}})
        self.assertEqual((book.yes_bid, book.yes_ask, book.no_bid, book.no_ask, book.yes_depth, book.no_depth),
                         (D("51.5"), 53, 47, D("48.5"), D("3.25"), D("1.05")))
        blank = parse_orderbook({"orderbook": {"yes": [[51, 2]], "no": None}})
        self.assertIsNone(blank.yes_ask)
        self.assertIsNone(blank.spread)
        for price in ("NaN", "Infinity", "1.1", "-0.01"):
            with self.subTest(price=price), self.assertRaises(ValueError):
                parse_orderbook({"orderbook_fp": {"yes_dollars": [[price, "1"]]}})

    def test_trade_extrema_raw_asof_velocity_and_completed_samples(self):
        scanner = MarketScanner("")
        trades = [(i, 100 + i) for i in range(0, 71, 5)]
        trades.extend([(8, 1000), (11, 204), (12, 96), (39, 151), (41, 150)])
        for t, price in sorted(trades):
            stamp = START + timedelta(seconds=t)
            scanner._record_tick("SOL", Spot(D(price), stamp), stamp)
            if t == 0:
                self.assertFalse(scanner.snapshot(stamp).velocity_30s)
            if t == 30:
                self.assertEqual(scanner.snapshot(stamp).velocity_30s, {"SOL": D(30)})
            if t == 60:
                self.assertEqual(scanner.snapshot(stamp).range_60s, {"SOL": D(904)})
        now = START + timedelta(seconds=70)
        snap = scanner.snapshot(now)
        self.assertEqual(snap.range_60s, {"SOL": D(108)})  # Drop the out-of-window high at :08.
        self.assertEqual(snap.velocity_30s["SOL"], 30)  # The last trade at/before :40 is the :40 trade.
        self.assertEqual(len(completed_samples(snap, "SOL", now, 13)), 13)
        price = D(130)
        now += timedelta(seconds=2)
        scanner._record_tick("SOL", Spot(price, now), now)
        self.assertEqual(scanner.snapshot(now).velocity_30s["SOL"], -20)  # :42 uses the :41 trade.
        self.assertEqual(scanner.snapshot(now).range_60s["SOL"], 74)
        self.assertFalse(scanner.snapshot(now + timedelta(seconds=16)).range_60s)

    def test_id_gaps_heartbeat_and_malformed_trade_affect_only_one_coin(self):
        scanner = MarketScanner("")
        for coin in ("ETH", "XRP"):
            for i in range(14):
                stamp = START + timedelta(seconds=i * 5)
                scanner._record_tick(coin, Spot(D(100 + i), stamp), stamp, i + 1)
        now = START + timedelta(seconds=65)
        self.assertEqual(scanner.snapshot(now).range_60s, {"ETH": 12, "XRP": 12})
        scanner._coinbase_message({"type": "heartbeat", "last_trade_id": 15, "product_id": "XRP-USD"}, now)
        self.assertEqual(scanner.snapshot(now).range_60s, {"ETH": 12})
        self.assertFalse(scanner._record_tick("XRP", Spot(D(1000), now), now, 14))
        scanner._record_tick("XRP", Spot(D(115), now), now, 15)
        self.assertEqual(scanner.snapshot(now).range_60s["XRP"], 14)
        scanner._record_tick("XRP", Spot(D(120), now), now, 18)
        snap = scanner.snapshot(now)
        self.assertEqual(snap.range_60s, {"ETH": 12})
        self.assertEqual(len(snap.samples["XRP"]), 1)
        self.assertNotIn("XRP", snap.velocity_30s)
        scanner._coinbase_message({"type": "match", "product_id": "XRP-USD", "price": "NaN"}, now)
        self.assertNotIn("XRP", scanner.snapshot(now).spots)
        self.assertEqual(scanner.snapshot(now).range_60s, {"ETH": 12})

    def test_sparse_bins_do_not_create_prices(self):
        scanner = MarketScanner("")
        for i, second in enumerate((0, 15, 45, 61)):
            stamp = START + timedelta(seconds=second)
            scanner._record_tick("XRP", Spot(D(4 - i), stamp), stamp, i + 1)
        snap = scanner.snapshot(stamp)
        self.assertEqual(snap.range_60s["XRP"], 2)
        self.assertEqual(snap.velocity_30s["XRP"], -2)
        self.assertEqual(completed_samples(snap, "XRP", stamp), ())

    def test_dated_books_do_not_renew_at_publish_or_survive_close(self):
        scanner = MarketScanner("")
        book = active_market([listing("XRP")], "XRP", START)
        scanner._markets["XRP"] = replace(book, book_time=START)
        scanner._polled_at = START + timedelta(seconds=MAX_BOOK_AGE_SECONDS + 1)
        self.assertIn("XRP", scanner.snapshot(START).markets)
        self.assertNotIn("XRP", scanner.snapshot(scanner._polled_at).markets)
        scanner._markets["XRP"] = replace(book, book_time=book.close_time - timedelta(seconds=1))
        self.assertNotIn("XRP", scanner.snapshot(book.close_time).markets)


class NetworkTest(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_survives_rollover(self):
        scanner = MarketScanner("")
        retry = aiohttp.ClientResponseError(None, (), status=429, headers={"Retry-After": "60"})
        market = active_market([listing("ETH")], "ETH", START)
        scanner._discover = AsyncMock(side_effect=[retry, market])
        with self.assertLogs("market", "WARNING"):
            self.assertIsNone(await scanner._poll_coin(None, "ETH", False))
        self.assertIsNone(await scanner._poll_coin(None, "ETH", True))
        self.assertEqual(scanner._discover.await_count, 1)
        scanner._retry["ETH"].after = 0
        self.assertEqual(await scanner._poll_coin(None, "ETH", False), market)

    async def test_slow_rest_product_does_not_hold_other_rounds(self):
        scanner = MarketScanner("")
        received, stalled = [], asyncio.Event()
        published = asyncio.Event()

        async def get(_session, coin, rollover):
            if coin == "SOL":
                await stalled.wait()
            now = datetime.now(UTC)
            return Market(coin, coin, D(1), now - timedelta(seconds=5), now + timedelta(minutes=5), D(0), book_time=now)

        async def accept(snap):
            received.append(set(snap.markets))
            if len(received) == 3:
                published.set()

        scanner._poll_coin = get
        with patch("market.POLL_SECONDS", .02):
            task = asyncio.create_task(scanner._poll(None, accept))
            try:
                await asyncio.wait_for(published.wait(), 1)
                self.assertEqual(received[:3], [set(COINS) - {"SOL"}] * 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_four_public_feeds_and_product_disconnect(self):
        scanner_ready = asyncio.Event()
        drop_xrp = asyncio.Event()
        xrp_dropped = asyncio.Event()
        opened = datetime.now(UTC) - timedelta(minutes=5)
        subscriptions = {}

        async def markets(request):
            ticker = request.query["series_ticker"]
            coin = next(c for c in COINS if SERIES[c] == ticker)
            return web.json_response({"markets": [listing(coin, opened)]})

        async def books(request):
            return web.json_response({"orderbook_fp": {"yes_dollars": [[".50", "3"]], "no_dollars": [[".48", "2"]]}})

        async def socket(ws):
            subscribed = json.loads(await ws.recv())
            product, = subscribed["product_ids"]
            coin = PRODUCTS[product]
            subscriptions[coin] = set(subscribed["channels"])
            event = dict(product_id=product, trade_id=804, time=datetime.now(UTC).isoformat(), price="10.5")
            if coin in DATASET_COINS:
                await ws.send(json.dumps(dict(event, type="ticker", volume_24h="100")))
            await ws.send(json.dumps(dict(event, type="last_match")))
            if coin == "XRP":
                await drop_xrp.wait()
                await ws.close()
            else:
                await ws.wait_closed()

        async def accept(snap):
            if set(snap.spots) == set(COINS) and set(snap.markets) == set(COINS):
                self.assertEqual(set(snap.dataset_spots), set(DATASET_COINS))
                scanner_ready.set()
            if set(snap.spots) == set(COINS) - {"XRP"} and "XRP" in snap.errors:
                xrp_dropped.set()

        app = web.Application()
        app.add_routes([web.get("/markets", markets), web.get("/markets/{ticker}/orderbook", books)])
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        scanner = MarketScanner(f"http://127.0.0.1:{runner.addresses[0][1]}")
        async with serve(socket, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            with patch("market.COINBASE_URL", url), patch("market.POLL_SECONDS", .05), patch("market.KALSHI_REQUEST_INTERVAL", .001):
                worker = asyncio.create_task(scanner.run(accept))
                try:
                    await asyncio.wait_for(scanner_ready.wait(), 3)
                    self.assertEqual(subscriptions, {c: {"matches", "heartbeat", "ticker"} if c in DATASET_COINS
                                                     else {"matches", "heartbeat"} for c in COINS})
                    with self.assertLogs("market", "WARNING"):
                        drop_xrp.set()
                        await asyncio.wait_for(xrp_dropped.wait(), 1)
                finally:
                    drop_xrp.set()
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
