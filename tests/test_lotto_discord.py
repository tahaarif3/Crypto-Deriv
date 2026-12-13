import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import ScannerBot
from config import Config, Strategy
from market import Book, Market, Snapshot, Spot

NOW = datetime(2026, 11, 28, 18, 14, 0, tzinfo=UTC)


def market_pair(ask_size=D("20.4")):
    end = NOW + timedelta(seconds=75)
    btc = Market("BTC", "KXBTC15M-W", D(10000), end - timedelta(minutes=15), end,
                 D(0), Book(D(14), D(84), D(10), ask_size))
    eth = Market("ETH", "KXETH15M-W", D(1000), btc.open_time, end, D(0), Book(D(50), D(49), D(7), D(8)))
    bars = {}
    for coin, prices in (("BTC", ("9993", "9994", "9995", "9996")),
                         ("ETH", ("999.8", "999.9", "1000.1", "1000.2"))):
        bars[coin] = tuple(Spot(D(price), NOW - timedelta(seconds=ago))
                           for price, ago in zip(prices, (17, 12, 7, 2), strict=True))
    spots = {coin: Spot(ticks[-1].price, NOW) for coin, ticks in bars.items()}
    return Snapshot({"BTC": btc, "ETH": eth}, spots, {}, NOW, samples=bars)


class LottoDiscordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = Config("unused", 10, 2, "http://localhost", False, ":memory:", Strategy(alerts_enabled=False), 20)
        self.bot = ScannerBot(config)
        await self.bot.db.open()
        self.addAsyncCleanup(self.bot.close)
        self.snap = market_pair()
        self.bot.scanner.snapshot = Mock(return_value=self.snap)
        self.channel = Mock()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=314))
        self.bot.get_partial_messageable = Mock(return_value=self.channel)
        clock = patch("strategies.lotto.datetime", wraps=datetime)
        clock.start().now.return_value = NOW
        self.addCleanup(clock.stop)

    async def test_independent_lotto_only_channel_exact_fees_and_dedup(self):
        await self.bot.lotto.send("ETH")
        await asyncio.gather(self.bot.lotto.send("BTC"), self.bot.lotto.send("BTC"))
        self.bot.get_partial_messageable.assert_called_once_with(20)
        self.channel.send.assert_awaited_once()
        args, kwargs = self.channel.send.await_args
        self.assertEqual(args, ("<@2>",))
        self.assertIsNone(kwargs["view"])
        card = kwargs["embed"]
        self.assertEqual(card.title, "[LOTTO] BTC Yes Strike Pin Breakout · 16¢")
        text = "\n".join(field.value for field in card.fields)
        for evidence in ("01:15", "−$4 (-0.040000%)", "13 contracts × 16¢", "$2.34", "+$10.66",
                         "6.25× premium", "−$2.34", "Four completed 5s closes", "sell 6 and hold 7"):
            self.assertIn(evidence, text)
        stats = await self.bot.db.metrics()
        self.assertEqual((stats["sent"], stats["completed"]), (0, 0))

    async def test_live_preflight_drops_lost_ask_releases_and_sizes_down_to_depth(self):
        self.bot.scanner.snapshot.side_effect = [self.snap, market_pair(D("0.9"))]
        await self.bot.lotto.send("BTC")
        self.channel.send.assert_not_awaited()
        self.assertTrue(await self.bot.db.lotto_alert_allowed("KXBTC15M-W", "Up"))
        self.bot.scanner.snapshot.side_effect = None
        self.bot.scanner.snapshot.return_value = market_pair(D("1.9"))
        await self.bot.lotto.send("BTC")
        card = self.channel.send.await_args.kwargs["embed"]
        self.assertIn("One whole contract", card.fields[-1].value)

    async def test_lotto_route_and_ephemeral_preview(self):
        command = self.bot.tree.get_command("lotto").callback
        call = Mock()
        call.response.send_message = AsyncMock()
        call.channel_id = 10
        await command(call)
        self.assertIn("configured lotto channel", call.response.send_message.await_args.args[0])
        call.channel_id = 20
        await command(call)
        result = call.response.send_message.await_args
        self.assertEqual(result.kwargs["embeds"][0].title, "[LOTTO] BTC Yes Strike Pin Breakout · 16¢")
        self.assertTrue(result.kwargs["ephemeral"])
        self.assertTrue(await self.bot.db.lotto_alert_allowed("KXBTC15M-W", "Up"))
        self.bot.scanner.snapshot.return_value = replace(self.snap, samples={})
        await command(call)
        self.assertIn("No qualifying lotto signal. No ping.", call.response.send_message.await_args.args[0])
        self.bot.scanner.snapshot.return_value = self.snap
        for channel_id in (None, 10, -4):
            self.bot.config = replace(self.bot.config, lotto_channel_id=channel_id)
            await self.bot.lotto.send("BTC")
        self.bot.get_partial_messageable.assert_not_called()

    async def test_split_describes_remaining_risk_at_each_fill(self):
        snap = market_pair(D(3))
        btc = replace(snap.markets["BTC"], book=Book(D(13), D(85), D(10), D(3)))
        self.bot.scanner.snapshot.return_value = replace(snap, markets={**snap.markets, "BTC": btc})
        await self.bot.lotto.send("BTC")
        split = self.channel.send.await_args.kwargs["embed"].fields[-1]
        self.assertIn("free-roll at 55¢", split.name)
        self.assertIn("$0.03 unrecovered", split.value)
        self.assertIn("covers all-in cost", split.value)

    async def test_ambiguous_http_response_vetoes_library_retry_even_when_quote_stays_valid(self):
        paths = []

        async def handler(request):
            paths.append(request.path)
            return web.Response(status=500)

        app = web.Application()
        app.router.add_post("/channels/20/messages", handler)
        async with TestServer(app) as server, aiohttp.ClientSession(trace_configs=[self.bot.http.http_trace]) as session:
            endpoint = str(server.make_url("/")).rstrip("/")
            gate = asyncio.Event()
            gate.set()
            with patch.object(discord.http.Route, "BASE", endpoint), \
                    patch.object(self.bot.http, "_HTTPClient__session", session), \
                    patch.object(self.bot.http, "_global_over", gate):
                async def send(*args, **kwargs):
                    return await self.bot.http.request(
                        discord.http.Route("POST", "/channels/{channel_id}/messages", channel_id=20),
                        json={"content": "test"},
                    )

                self.channel.send.side_effect = send
                await self.bot.lotto.send("BTC")
                await self.bot.lotto.send("BTC")
        self.assertEqual(paths, ["/channels/20/messages"])
        self.assertFalse(await self.bot.db.lotto_alert_allowed("KXBTC15M-W", "Up"))
        self.assertTrue(await self.bot.db.lotto_alert_allowed("KXBTC15M-W", "Down"))
