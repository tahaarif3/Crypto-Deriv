"""Loopback tests for the paper tracker's public Kalshi feed."""

import asyncio
import unittest
from datetime import UTC, datetime
from decimal import Decimal as D
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from performance.models import Event
from performance.trades import TradeSource


TICKER = "KXBTC15M-TEST"
START = 1_800_000_000


def trade(offset, **overrides):
    row = dict(ticker=TICKER, trade_id=str(offset), count_fp="3.50", is_block_trade=False,
               yes_price_dollars="0.5470", no_price_dollars="0.4530",
               created_time=datetime.fromtimestamp(START + offset, UTC).isoformat(),
               taker_outcome_side="yes", taker_side="yes")
    return {**row, **overrides}


def page(*rows, cursor=""):
    return dict(trades=list(rows), cursor=cursor)


class TradeSourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.responses = []
        self.requests = []

        async def get(request):
            self.requests.append((asyncio.get_running_loop().time(), dict(request.query)))
            item = self.responses.pop(0)
            return item if isinstance(item, web.Response) else web.json_response(item)

        app = web.Application()
        app.router.add_get("/markets/trades", get)
        server = await self.enterAsyncContext(TestServer(app))
        session = await self.enterAsyncContext(aiohttp.ClientSession())
        self.source = TradeSource(session, str(server.make_url("/")))
        self.enterContext(patch("performance.trades.PAGE_INTERVAL", 0.0))

    async def test_boundaries_sort_side_decimal_block_and_overlap(self):
        latest = trade(2, taker_side="no", taker_outcome_side="no")
        pages = [page(trade(2.1), latest, trade(1.5, is_block_trade=True), cursor="a+/b"),
                 page(latest, trade(1), trade(.81), trade(.80))]
        self.responses.extend(pages * 2)
        yes = await self.source.fetch(TICKER, "Up", START + .8, START + 2)
        self.assertEqual(yes, [
            Event(START + .81, "buy", D("54.70"), D("3.50")),
            Event(START + 1, "buy", D("54.70"), D("3.50")),
            Event(START + 2, "sell", D("54.70"), D("3.50")),
        ])
        params = dict(limit="1000", is_block_trade="false", ticker=TICKER,
                      min_ts=str(START), max_ts=str(START + 3))
        self.assertEqual(self.requests[0][1], params)
        self.assertEqual(self.requests[1][1], dict(params, cursor="a+/b"))
        no = await self.source.fetch(TICKER, "Down", START + 1, START + 2.5)
        self.assertEqual(no, [
            Event(START + 2, "buy", D("45.30"), D("3.50")),
            Event(START + 2.1, "sell", D("45.30"), D("3.50")),
        ])

    async def test_empty_is_valid_but_broken_pages_never_return_partial_rows(self):
        self.responses.append(page())
        self.assertEqual(await self.source.fetch(TICKER, "Up", START, START + 3), [])
        for broken in (
            {}, {"trades": []}, page(cursor="repeat"), page(trade(2, ticker="KXSOL15M-OTHER")),
            page(trade(1, count_fp="8")), page(trade(2, trade_id="")),
            page(trade(2, taker_side="no")), page(trade(2, is_block_trade="false")),
            page(trade(2, count_fp=0)), page(trade(2, yes_price_dollars="NaN")),
            page(trade(2, no_price_dollars="0.50")),
            page(trade(2, created_time="2027-03-01T10:00:00")), web.Response(status=206),
        ):
            with self.subTest(response=broken), self.assertRaises(ValueError):
                self.responses.extend([page(trade(1), cursor="repeat"), broken])
                await self.source.fetch(TICKER, "Up", START, START + 3)

    async def test_pacing_is_shared_across_fetches(self):
        async def stamp():
            await self.source._pace()
            return asyncio.get_running_loop().time()

        with patch("performance.trades.PAGE_INTERVAL", .03):
            a, b, c = sorted(await asyncio.gather(stamp(), stamp(), stamp()))
        self.assertGreaterEqual(min(b - a, c - b), .025)

    async def test_server_cooldown_prevents_more_requests_without_blocking(self):
        self.responses.append(web.Response(status=429, headers={"Retry-After": "60"}))
        with self.assertRaises(aiohttp.ClientResponseError):
            await self.source.fetch(TICKER, "Up", START, START + 3)
        with self.assertRaises(TimeoutError):
            await self.source.fetch(TICKER, "Up", START, START + 3)
        self.assertEqual(len(self.requests), 1)

    async def test_network_retries_resume_same_page_and_eventually_fail(self):
        self.responses.extend([page(trade(1), cursor="b"),
                               web.Response(status=429, headers={"Retry-After": "3"}), page(trade(2))])
        with patch.object(self.source, "_pace", new=AsyncMock()), patch("asyncio.sleep", new=AsyncMock()) as sleep:
            rows = await self.source.fetch(TICKER, "Up", START, START + 3)
            self.assertEqual(len(rows), 2)
            self.assertEqual(self.requests[1][1], self.requests[2][1])
            sleep.assert_any_await(3)
            for status, attempts in ((400, 1), (503, 3)):
                self.responses.extend(web.Response(status=status) for _ in range(attempts))
                with self.assertRaises(aiohttp.ClientResponseError):
                    await self.source.fetch(TICKER, "Up", START, START + 3)
                self.assertEqual(self.responses, [])

    async def test_invalid_fetches_do_not_reach_the_network(self):
        for args in [("", "Up", 1, 2), (TICKER, "yes", 1, 2), (TICKER, "Up", 2, 2),
                     (TICKER, "Up", 2, float("inf"))]:
            with self.assertRaises(ValueError):
                await self.source.fetch(*args)
        self.assertEqual(self.requests, [])
