import asyncio
import csv
import io
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import AlertActions, ScannerBot
from config import Config, Strategy
from market import Book, Market, Spot
from strategies.fade import FadeSnapshot as Snapshot, advance_arms


def live_snapshot(now):
    opened, closes = now - timedelta(minutes=5), now + timedelta(minutes=10)
    btc = Market("BTC", "KXBTC15M-T", D(10000), opened, closes, D(25000), Book(D(44), D(55), D(19), D(12)))
    eth = Market("ETH", "KXETH15M-T", D(1000), opened, closes, D(2500), Book(D(73), D(25), D(10), D(11)))
    earlier = now - timedelta(seconds=25)
    cheap = Snapshot({"BTC": btc, "ETH": eth}, {"BTC": Spot(D(9999), earlier), "ETH": Spot(D(1001), earlier)}, {}, earlier)
    arms = advance_arms(cheap, Strategy(), earlier)
    eth = replace(eth, book=Book(D(55), D(43), D(10), D(7)))
    samples = {
        "BTC": tuple(Spot(D(9999), now - timedelta(seconds=s)) for s in (15, 10, 5)),
        "ETH": tuple(Spot(D(p), now - timedelta(seconds=s))
                     for p, s in (("1000.8", 15), ("1000.6", 10), ("1000.4", 5))),
    }
    return Snapshot({"BTC": btc, "ETH": eth}, {"BTC": Spot(D(9999), now), "ETH": Spot(D("1000.3"), now)}, {}, now, samples=samples, arms=arms)


def interaction(user_id=2, interaction_id=880001):
    call = Mock()
    call.id = interaction_id
    call.user.id = user_id
    call.response.defer = AsyncMock()
    call.response.is_done.return_value = True
    call.followup.send = AsyncMock()
    call.response.send_modal = AsyncMock()
    return call


class DiscordIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Config("unused", 1, 2, "http://localhost", False, str(Path(directory.name) / "bot.db"), Strategy())
        self.bot = ScannerBot(self.config)
        await self.bot.db.open()
        self.addAsyncCleanup(self.bot.close)
        # Freeze within one UTC sample interval, away from its rollover during an async test.
        self.now = datetime.fromtimestamp(int(datetime.now(UTC).timestamp()) // 5 * 5 + 2, UTC)
        clock = patch("strategies.fade.datetime", wraps=datetime)
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)
        self.snapshot = live_snapshot(self.now)
        self.bot.fade.snapshot = Mock(return_value=self.snapshot)
        self.channel = Mock()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=982))
        self.bot.get_partial_messageable = Mock(return_value=self.channel)

    async def test_delivery_cooldown_and_journal_buttons_after_restart(self):
        persistent = AlertActions(self.bot)
        self.bot.add_view(persistent)

        async def send_message(*args, view, **kwargs):
            # Messageable.send registers message-bound callbacks after a successful POST.
            self.bot._connection.store_view(view, 982)
            return SimpleNamespace(id=982)

        self.channel.send.side_effect = send_message
        self.bot.fade.tracker.arms = dict(self.snapshot.arms)
        await self.bot.fade.observe_snapshot(self.snapshot)
        self.assertIn("· TRADE", (await self.bot.fade.scan_embed()).title)
        await self.bot.fade.send_if_qualified()
        await self.bot.fade.send_if_qualified()
        self.channel.send.assert_awaited_once()
        args, kwargs = self.channel.send.call_args
        self.assertEqual(args, ("<@2>",))
        embed = kwargs["embed"]
        self.assertEqual(embed.color, discord.Color.red())
        self.assertIn("Down", embed.title)
        self.assertIn("$1.84", embed.fields[3].value)
        self.assertIn("26¢", embed.description)
        self.assertIn("Velocity passed", embed.description)
        self.assertIn("Theta passed", embed.description)
        self.assertIn("exit bid depth 7", embed.fields[1].value)
        self.assertIn("Settlement EV", embed.fields[3].value)
        self.assertIn("anchor bid", embed.fields[3].value)
        self.assertIn("stop at signal time", embed.fields[5].value)
        self.assertTrue(kwargs["view"].is_finished())
        self.assertIn("NO TRADE", (await self.bot.fade.scan_embed()).title)

        call = interaction()
        call.message = SimpleNamespace(channel=SimpleNamespace(id=1), author=SimpleNamespace(id=99), id=982, embeds=[embed])
        with patch.object(persistent, "_dispatch_item", return_value=None) as dispatch:
            self.bot._connection._view_store.dispatch_view(discord.ComponentType.button.value, "crypto15:entry", call)
            dispatch.assert_called_once_with(persistent.entry, call)

        await self.bot.close()
        replacement = ScannerBot(self.config)
        await replacement.db.open()
        self.addAsyncCleanup(replacement.close)
        restored = AlertActions(replacement)
        replacement.add_view(restored)
        self.assertTrue(restored.is_persistent())
        replacement._connection.user = SimpleNamespace(id=99)
        await restored.entry.callback(call)
        modal = call.response.send_modal.await_args.args[0]
        self.assertEqual(modal.ticker.default, "KXETH15M-T")
        self.assertEqual(modal.side.default, "Down")
        self.assertEqual(modal.size.default, "4")
        self.assertEqual(modal.price.default, "44")
        await modal.on_submit(call)
        self.assertEqual((await replacement.db.history())[0]["remaining"], 4)
        await restored.skip.callback(call)
        self.assertIn("already", call.followup.send.await_args.args[0])
        self.assertFalse(await restored.interaction_check(interaction(9)))

    async def test_definitive_delivery_failure(self):
        self.channel.send.side_effect = discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "")
        with self.assertRaises(discord.HTTPException):
            await self.bot.fade.send_if_qualified()
        window = int(self.snapshot.markets["ETH"].close_time.timestamp())
        self.assertTrue(await self.bot.db.alert_allowed("ETH", window, "Down"))

    async def test_trace_vetoes_invalidated_discord_posts_and_internal_retries(self):
        for response_status in (None, 429, 500):
            with self.subTest(first_response=response_status):
                await self.assert_stale_post_vetoed(response_status)

    async def assert_stale_post_vetoed(self, response_status):
        # Exercise the real discord.py rate limiter, retry loop and aiohttp tracing.
        # The only HTTP destination is this test server. No login or credential is used.
        window = int(self.snapshot.markets["ETH"].close_time.timestamp())
        self.bot.fade.snapshot.return_value = self.snapshot
        invalid = replace(self.snapshot, arms={})
        requests = []
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def handle(request):
            requests.append(request.path)
            self.bot.fade.snapshot.return_value = invalid
            return web.Response(body=b'{"retry_after":0.01}', content_type="application/json",
                                status=response_status or 500, headers={"Via": "test"})

        app = web.Application()
        app.router.add_post("/channels/1/messages", handle)
        async with TestServer(app) as server, aiohttp.ClientSession(trace_configs=[self.bot.http.http_trace]) as session:
            endpoint = str(server.make_url("/")).rstrip("/")
            with patch.object(discord.http.Route, "BASE", endpoint), \
                    patch.object(self.bot.http, "_HTTPClient__session", session), \
                    patch.object(self.bot.http, "_global_over", gate):
                async def send(*args, **kwargs):
                    entered.set()
                    return await self.bot.http.request(
                        discord.http.Route("POST", "/channels/{channel_id}/messages", channel_id=1),
                        json={"content": "fixture"},
                    )

                self.channel.send.side_effect = send
                job = asyncio.create_task(self.bot.fade.send_if_qualified())
                async with asyncio.timeout(5):
                    await entered.wait()
                    if response_status is None:
                        self.bot.fade.snapshot.return_value = invalid
                    gate.set()
                    await job
        self.assertEqual(len(requests), 0 if response_status is None else 1)
        # A failed preflight or an explicit 429 permits a fresh alert.
        # After a 500 the service might already have received the message.
        self.assertEqual(await self.bot.db.alert_allowed("ETH", window, "Down"), response_status != 500)

    async def test_failed_liquidity_and_fee_gates_after_database_wait_release_the_reservation(self):
        for coin, book, reason in (
            ("ETH", Book(D(55), D(43), D(20), D(3)), "depth"),
            ("BTC", Book(D(53), D(46), D(20), D(20)), "EV"),
            ("BTC", Book(D(52), D(47), D(20), D(20)), "convergence"),
        ):
            with self.subTest(reason=reason):
                markets = dict(self.snapshot.markets)
                markets[coin] = replace(markets[coin], book=book)
                changed = replace(self.snapshot, markets=markets)
                self.bot.fade.snapshot.side_effect = [self.snapshot, changed]
                await self.bot.fade.send_if_qualified()
                self.channel.send.assert_not_awaited()
                self.bot.fade.snapshot.side_effect = [self.snapshot, changed]
                embed = await self.bot.fade.scan_embed()
                self.assertIn("NO TRADE", embed.title)
                self.assertIn(reason, embed.description)
                window = int(markets[coin].close_time.timestamp())
                self.assertTrue(await self.bot.db.alert_allowed("ETH", window, "Down"))

    async def test_near_atm_without_cheap_arm_shows_watch_state(self):
        self.bot.fade.snapshot.return_value = replace(self.snapshot, arms={})
        await self.bot.fade.send_if_qualified()
        self.channel.send.assert_not_awaited()
        embed = await self.bot.fade.scan_embed()
        self.assertIn("NO TRADE", embed.title)
        self.assertIn("Watching for a cheap divergence", embed.fields[0].value)

    async def test_setup_hook_restores_persistent_view_and_only_declares_expected_commands(self):
        with patch.object(self.bot.tree, "sync", new=AsyncMock()), patch.object(self.bot, "scan_forever", new=AsyncMock()), \
             patch.object(self.bot.fade, "deliver_forever", new=AsyncMock()), patch.object(self.bot.fade, "refresh_clocks", new=AsyncMock()), \
             patch("bot.sample_live", new=AsyncMock()), patch("bot.track_settlements", new=AsyncMock()), \
             patch("bot.track_windows", new=AsyncMock()) as windows:
            await self.bot.setup_hook()
        windows.assert_called_once_with(self.bot.db)
        self.assertEqual(len(self.bot.persistent_views), 1)
        commands = {cmd.name: cmd.to_dict(self.bot.tree) for cmd in self.bot.tree.get_commands()}
        self.assertEqual(set(commands), {"scan", "status", "pnl", "config", "summary", "history", "log", "dataset"})
        self.assertTrue(all(len(c["description"]) <= 100 for c in commands.values()))

    async def test_dataset_downloads_only_completed_public_windows(self):
        command = self.bot.tree.get_command("dataset").callback
        empty = interaction()
        await command(empty)
        self.assertIn("No completed windows", empty.followup.send.await_args.args[0])
        last = int(self.now.timestamp()) // 900 * 900 - 900
        candle = dict(window_start=last, spot_open=100, spot_high=102, spot_low=99, spot_close=101)
        await self.bot.db.save_spot_windows("BTC", [candle, dict(candle, window_start=last - 86400)])
        call = interaction()
        async def inspect_download(message, *, file, ephemeral):
            self.assertTrue(ephemeral)
            self.assertIn("1 of 192", message)
            rows = list(csv.DictReader(io.StringIO(file.fp.read().decode())))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["coin"], "BTC")
            self.assertEqual(rows[0]["spot_direction"], "up")
            self.assertEqual(rows[0]["kalshi_result"], "")
            self.assertEqual(rows[0]["start_utc"], datetime.fromtimestamp(last, UTC).isoformat())
        call.followup.send.side_effect = inspect_download
        await command(call)
        call.followup.send.assert_awaited_once()

    async def test_owner_can_switch_buy_profile_and_persist_it_across_restarts(self):
        config_command = self.bot.tree.get_command("config").callback
        for enabled in (True, False):
            call = interaction()
            await config_command(call, expanded_buys=enabled)
            self.assertIs(self.bot.strategy.expanded_buys, enabled)
            saved = self.config.strategy.with_saved_settings(await self.bot.db.get_config())
            self.assertEqual(saved, replace(self.config.strategy, expanded_buys=enabled))
            embed = call.followup.send.await_args.kwargs["embed"]
            self.assertIn(f"`expanded_buys`  {str(enabled).lower()}", embed.description)

    async def test_gates_and_manual_trade_commands(self):
        self.bot.strategy = replace(self.bot.strategy, alerts_enabled=False)
        paused = await self.bot.fade.scan_embed()
        self.assertIn("· TRADE", paused.title)
        self.assertIn("alerts are paused", paused.description)
        await self.bot.fade.send_if_qualified()
        self.channel.send.assert_not_awaited()
        self.bot.strategy = replace(self.bot.strategy, alerts_enabled=True, max_risk_usd=D(1))
        await self.bot.fade.send_if_qualified()
        self.channel.send.assert_not_awaited()
        new = self.bot.tree.get_command("log").callback
        await new(interaction(interaction_id=1), coin="ETH", side="Down", contracts=8, entry_cents=26)
        await new(interaction(interaction_id=2), trade_id=1, contracts=4, exit_cents=43)
        close = interaction(interaction_id=3)
        await new(close, trade_id=1, settled_win=False)
        self.assertIn("closed", close.followup.send.await_args.args[0])
        for name in ("status", "history", "pnl", "summary", "scan", "config"):
            with self.subTest(name=name):
                call = interaction()
                call.response.send_message = AsyncMock()
                await self.bot.tree.get_command(name).callback(call)
                payload = (call.response.send_message.await_args or call.followup.send.await_args).kwargs["embed"]
                self.assertTrue(0 < len(payload) < 6000)
