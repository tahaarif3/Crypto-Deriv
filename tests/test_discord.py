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
from delivery import destination
from market import Book, Market, Spot, Snapshot
from ml.collect import live_rows
from performance import store
from strategies import scalp


def live_snapshot(now, *coins, flip=False):
    markets, spots, samples = {}, {}, {}
    for coin in coins:
        spread = 2 if coin == "BTC" else 1
        ask = 50 if flip else 65
        prices = [999] * 11 + [1001, 1002] if flip else [1000] * 9 + [1000.5, 1001, 1001.5, 1002]
        markets[coin] = Market(coin, f"KX{coin}15M-T", D(1000), now - timedelta(minutes=5),
                               now + timedelta(minutes=10), D(0),
                               Book(D(ask - spread), D(100 - ask), D(1000), D(1000)), book_time=now)
        spots[coin] = Spot(D(1002), now)
        samples[coin] = tuple(Spot(D(x), now - timedelta(seconds=63 - i * 5))
                              for i, x in enumerate(prices))
    return Snapshot(markets, spots, {}, now, samples, dict.fromkeys(coins, D(10)),
                    {coin: D(x) for coin, x in zip(coins, (1, 2, 4, 3))})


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
        clock = patch("delivery._now")
        clock.start().return_value = self.now
        self.addCleanup(clock.stop)
        self.snapshot = live_snapshot(self.now, "ETH")
        self.bot.scanner.snapshot = Mock(return_value=self.snapshot)
        self.bot.is_ready = Mock(return_value=True)
        self.route = Mock(spec=discord.TextChannel)
        self.route.id, self.route.name = 1, "15min-scalp"
        self.route.guild.text_channels = [self.route]
        self.route.is_news.return_value = False
        self.route.permissions_for.return_value = discord.Permissions.all()
        self.bot.get_channel = Mock(return_value=self.route)
        self.channel = Mock()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=982, created_at=self.now))
        self.bot.get_partial_messageable = Mock(return_value=self.channel)

    async def test_delivery_cooldown_and_journal_buttons_after_restart(self):
        persistent = AlertActions(self.bot)
        self.bot.add_view(persistent)

        async def send_message(*args, view, **kwargs):
            # Messageable.send registers message-bound callbacks after a successful POST.
            self.bot._connection.store_view(view, 982)
            return SimpleNamespace(id=982, created_at=self.now)

        self.channel.send.side_effect = send_message
        preview = await self.bot.scalp.scan_embed()
        self.assertIn("SURGE qualified", preview.fields[1].value)
        await self.bot.scalp.process()
        await self.bot.scalp.process()
        self.channel.send.assert_awaited_once()
        args, kwargs = self.channel.send.call_args
        self.assertEqual(args, ("<@2>",))
        embed = kwargs["embed"]
        self.assertIn("[SURGE] ETH Yes", embed.title)
        self.assertEqual((await self.bot.db.alert_for_message(982))["sent_at"], self.now.timestamp())
        self.assertTrue(kwargs["view"].is_finished())
        self.assertIn("suppressed", (await self.bot.scalp.scan_embed()).fields[1].value)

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
        self.assertEqual(modal.side.default, "Up")
        self.assertEqual(modal.size.default, "3")
        self.assertEqual(modal.price.default, "64")
        await modal.on_submit(call)
        self.assertEqual((await replacement.db.history())[0]["remaining"], 3)
        await restored.skip.callback(call)
        self.assertIn("already", call.followup.send.await_args.args[0])
        self.assertFalse(await restored.interaction_check(interaction(9)))

    async def test_paper_flip_has_no_discord_post_or_alert_slot_and_surge_still_sends(self):
        await self.bot.performance.setup()
        now = self.now.timestamp()
        snap = live_snapshot(self.now, "ETH", flip=True)
        self.bot.scanner.snapshot.return_value = snap
        signal = scalp.assess(snap, "ETH", self.now).signal
        self.assertIn("Paper-only", (await self.bot.scalp.scan_embed()).fields[1].value)
        self.assertEqual(await store.results(self.bot.db, now - 1, now + 1), [])
        await self.bot.scalp.process()
        await self.bot.scalp.process()
        self.assertIsNone(self.bot.scalp._current(signal, 1))
        await self.bot.scalp.send(signal, 1)
        self.channel.send.assert_not_awaited()
        self.assertTrue(await self.bot.db.scalp_allowed("ETH", signal.window_close))
        paper, = await store.results(self.bot.db, now - 1, now + 1)
        self.assertEqual((paper["mode"], paper["alert_id"], paper["maker"]), ("FLIP", None, "49"))
        self.bot.scanner.snapshot.return_value = self.snapshot
        await self.bot.scalp.process()
        self.channel.send.assert_awaited_once()
        await store.sync_alerts(self.bot.db)
        rows = await store.results(self.bot.db, now - 1, now + 1)
        self.assertEqual({(r["mode"], bool(r["alert_id"])) for r in rows}, {("FLIP", False), ("SURGE", True)})

    async def test_paused_collects_flips_and_preserves_legacy_flip(self):
        await self.bot.performance.setup()
        now = self.now.timestamp()
        await self.bot.tree.get_command("config").callback(interaction(), alerts_enabled=False)
        snap = live_snapshot(self.now, "BTC", "ETH", "SOL", "XRP", flip=True)
        self.bot.scanner.snapshot.return_value = snap
        aid = await self.bot.db.reserve_scalp("ETH", int(now + 600), "Up", "KXETH15M-T", 4, 49, "FLIP", now=now)
        await self.bot.scalp.process()
        await self.bot.db.mark_sent(aid, 481, now=now)
        await store.sync_alerts(self.bot.db)
        rows = await store.results(self.bot.db, now - 1, now + 1)
        self.assertEqual({r["coin"]: r["alert_id"] for r in rows},
                         {"ETH": aid, "BTC": None, "SOL": None, "XRP": None})
        self.channel.send.assert_not_awaited()

    async def test_definitive_delivery_failure(self):
        self.channel.send.side_effect = discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "")
        with self.assertLogs("crypto_scanner.delivery", level="ERROR"):
            await self.bot.scalp.process()
        window = int(self.snapshot.markets["ETH"].close_time.timestamp())
        self.assertTrue(await self.bot.db.scalp_allowed("ETH", window))

    async def test_trace_vetoes_invalidated_discord_posts_and_internal_retries(self):
        for response_status in (None, 429, 500):
            with self.subTest(first_response=response_status):
                await self.assert_stale_post_vetoed(response_status)

    async def assert_stale_post_vetoed(self, response_status):
        # Exercise the real discord.py rate limiter, retry loop and aiohttp tracing.
        # The only HTTP destination is this test server. No login or credential is used.
        window = int(self.snapshot.markets["ETH"].close_time.timestamp())
        self.bot.scanner.snapshot.return_value = self.snapshot
        invalid = replace(self.snapshot, markets={})
        requests = []
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def handle(request):
            requests.append(request.path)
            self.bot.scanner.snapshot.return_value = invalid
            return web.Response(body=b'{"retry_after":0.01,"global":true}', content_type="application/json",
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
                job = asyncio.create_task(self.bot.scalp.process())
                async with asyncio.timeout(5):
                    await entered.wait()
                    if response_status is None:
                        self.bot.scanner.snapshot.return_value = invalid
                    gate.set()
                    await job
                    self.assertTrue(gate.is_set())
        self.assertEqual(len(requests), 0 if response_status is None else 1)
        # A failed preflight or an explicit 429 permits a fresh alert.
        # After a 500 the service might already have received the message.
        self.assertEqual(await self.bot.db.scalp_allowed("ETH", window), response_status != 500)

    async def test_thin_book_after_reservation_releases_slot(self):
        invalid = replace(self.snapshot, markets={})
        self.bot.scanner.snapshot.side_effect = [self.snapshot, invalid]
        await self.bot.scalp.process()
        self.channel.send.assert_not_awaited()
        self.assertTrue(await self.bot.db.scalp_allowed("ETH", int(self.snapshot.markets["ETH"].close_time.timestamp())))

    async def test_automatic_discovery_never_uses_another_channel(self):
        self.route.name = "15min-alter"
        self.assertIsNone(destination(self.bot))
        self.bot.config = replace(self.config, channel_id=None, guild_id=123)
        guild = SimpleNamespace(text_channels=[self.route])
        self.bot.get_guild = Mock(return_value=guild)
        await self.bot.scalp.process()
        self.channel.send.assert_not_awaited()
        self.route.name = "15min-scalp"
        guild.text_channels.append(self.route)
        self.assertIsNone(destination(self.bot))
        guild.text_channels.pop()
        self.route.permissions_for.return_value.embed_links = False
        self.assertIsNone(destination(self.bot))
        self.route.permissions_for.return_value.embed_links = True
        await self.bot.scalp.process()
        self.bot.get_partial_messageable.assert_called_once_with(1)
        self.channel.send.assert_awaited_once()

    async def test_simultaneous_priority_uses_only_remaining_rolling_slots(self):
        now = self.now.timestamp()
        for coin in ("ETH", "XRP"):
            aid = await self.bot.db.reserve_scalp(coin, int(now - 300), "Down", "EARLIER", 4, 49,
                                                 "FLIP", now=now - 600)
            await self.bot.db.mark_sent(aid, aid, now=now - 590)
        self.bot.scanner.snapshot.return_value = live_snapshot(self.now, "BTC", "ETH", "SOL", "XRP")
        self.channel.send.side_effect = [SimpleNamespace(id=i, created_at=self.now) for i in (111, 112)]
        await self.bot.scalp.process()
        self.assertEqual([call.kwargs["embed"].title.split()[1] for call in self.channel.send.await_args_list],
                         ["SOL", "XRP"])

    async def test_setup_hook_restores_persistent_view_and_only_declares_expected_commands(self):
        with patch.object(self.bot.tree, "sync", new=AsyncMock()), patch.object(self.bot, "scan_forever", new=AsyncMock()), \
             patch.object(self.bot.scalp, "deliver_forever", new=AsyncMock()), \
             patch("bot.recaps.run", new=AsyncMock()) as recaps, \
             patch("bot.sample_live", new=AsyncMock()), patch("bot.track_settlements", new=AsyncMock()), \
             patch("bot.track_windows", new=AsyncMock()) as windows:
            await self.bot.setup_hook()
        windows.assert_called_once_with(self.bot.db)
        recaps.assert_called_once_with(self.bot)
        self.assertEqual(len(self.bot.persistent_views), 1)
        commands = {cmd.name: cmd.to_dict(self.bot.tree) for cmd in self.bot.tree.get_commands()}
        self.assertEqual(set(commands), {"scan", "status", "pnl", "config", "summary", "history", "log", "dataset",
                                         "performance"})
        self.assertTrue(all(len(c["description"]) <= 100 for c in commands.values()))

    async def test_dataset_downloads_only_completed_public_windows(self):
        command = self.bot.tree.get_command("dataset").callback
        empty = interaction()
        await command(empty)
        self.assertIn("No completed windows", empty.followup.send.await_args.args[0])
        last = int(self.now.timestamp()) // 900 * 900 - 900
        candle = dict(window_start=last, spot_open=100, spot_high=102, spot_low=99, spot_close=101)
        await self.bot.db.save_spot_windows("BTC", [candle, dict(candle, window_start=last - 86400)])
        await self.bot.db.save_spot_windows("ETH", [dict(candle, spot_close=99)])
        await self.bot.db.save_spot_windows("SOL", [dict(candle, spot_close=100)])
        await self.bot.db.save_spot_windows("XRP", [
            dict(window_start=last, spot_open=1.2, spot_high=1.2005, spot_low=1.1995, spot_close=1.2001)
        ])
        call = interaction()
        async def inspect_download(message, *, file, ephemeral):
            self.assertTrue(ephemeral)
            self.assertIn("4 of 384", message)
            rows = list(csv.DictReader(io.StringIO(file.fp.read().decode())))
            self.assertEqual([r["coin"] for r in rows], ["BTC", "ETH", "SOL", "XRP"])
            self.assertEqual([r["spot_direction"] for r in rows], ["up", "down", "flat", "up"])
            self.assertEqual([float(r["spot_change_pct"]) for r in rows], [1, -1, 0, .00833333])
            self.assertEqual([float(r["spot_range_pct"]) for r in rows], [3, 3, 3, .08333333])
            self.assertEqual(rows[0]["kalshi_result"], "")
            self.assertEqual(rows[0]["start_utc"], datetime.fromtimestamp(last, UTC).isoformat())
        call.followup.send.side_effect = inspect_download
        await command(call)
        call.followup.send.assert_awaited_once()

    async def test_status_counts_saved_data_independent_of_alerts(self):
        now = datetime.now(UTC)
        ts = int(now.timestamp()) // 900 * 900 - 900
        await self.bot.db.save_spot_windows("SOL", [
            dict(window_start=start, spot_open=100, spot_high=102, spot_low=99, spot_close=101)
            for start in (ts, ts - 86400)
        ])
        await self.bot.db.save_dataset(*live_rows(live_snapshot(now, "XRP"), now.timestamp()))
        call = interaction()
        await self.bot.tree.get_command("status").callback(call)
        payload = call.followup.send.await_args.kwargs
        self.assertTrue(payload["ephemeral"])
        saved = payload["embed"].fields[-1].value
        self.assertIn("15min-performance", payload["embed"].fields[1].value)
        self.assertIn("SOL · 1/96 windows · 0 results · last snapshot none", saved)
        self.assertRegex(saved, r"XRP · 0/96 windows · 0 results · last snapshot \d+s ago")
        self.channel.send.assert_not_awaited()

    async def test_pause_survives_restart_and_previews_use_no_slot(self):
        config = self.bot.tree.get_command("config").callback
        await config(interaction(), alerts_enabled=False, max_risk_usd=4)
        settings = Strategy().with_saved_settings(await self.bot.db.get_config())
        self.assertEqual(settings, Strategy(D(4), False))
        await self.bot.scalp.process()
        call = interaction()
        await self.bot.tree.get_command("scan").callback(call)
        self.assertTrue(call.followup.send.await_args.kwargs["ephemeral"])
        preview = call.followup.send.await_args.kwargs["embed"]
        self.assertIn("paused", preview.description)
        self.assertEqual([field.name for field in preview.fields], ["BTC", "ETH", "SOL", "XRP"])
        self.channel.send.assert_not_awaited()
        await config(interaction(), alerts_enabled=True)
        await self.bot.scalp.process()
        self.channel.send.assert_awaited_once()

    async def test_manual_trade_commands(self):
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
