import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from database import Database
from market import ET
from performance import recaps, store
from performance.models import Outcome

CLOSE = int(datetime(2026, 12, 15, 12, tzinfo=ET).timestamp())


class RecapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "scanner.sqlite3")
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        await store.setup(self.db, CLOSE-800)
        await recaps.setup(self.db, CLOSE-800)
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id, self.channel.name = 17, "15min-performance"
        self.channel.is_news.return_value = False
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=101))
        self.edit = AsyncMock()
        self.channel.get_partial_message.return_value = SimpleNamespace(edit=self.edit)
        self.scalp = Mock(spec=discord.TextChannel)
        self.scalp.id, self.scalp.name = 3, "15min-scalp"
        self.guild = SimpleNamespace(id=9, me=Mock(), text_channels=[self.scalp, self.channel])
        self.scalp.guild = self.guild
        self.client = SimpleNamespace(db=self.db, user=SimpleNamespace(id=44), is_ready=Mock(return_value=True),
                                      config=SimpleNamespace(channel_id=3, guild_id=9),
                                      get_channel=Mock(return_value=self.scalp), get_guild=Mock(return_value=self.guild))

    async def alert(self, coin="BTC", close=CLOSE, sent=True):
        alert_id = await self.db.reserve_scalp(coin, close, "Up", f"KX{coin}15M-{close}", 3, 64,
                                               "SURGE", strike=1000, now=close-451)
        if sent:
            await self.db.mark_sent(alert_id, 9000 + alert_id, now=close-450)
        return alert_id

    async def grade(self, alert_id):
        await store.sync_alerts(self.db)
        async with self.db._transaction() as conn:
            row = await self.db._one(conn, "SELECT * FROM perf_signals WHERE alert_id=?", (alert_id,))
        outcomes = [Outcome("baseline", 0, "closed", "target", CLOSE-300, CLOSE-400, CLOSE-300,
                            Decimal(79), Decimal(".45"), Decimal(".12"), Decimal(".33")),
                    Outcome("baseline", 2, "unfilled", "target"),
                    Outcome("hold", 0, "open")]
        await store.save(self.db, row, now=CLOSE, end=CLOSE, due=0, quality="live", done=False, outcomes=outcomes)

    async def test_only_alerted_windows_and_no_historical_backlog(self):
        await self.alert(close=CLOSE-900)
        await recaps.tick(self.client, CLOSE-800)
        await self.alert("BTC", sent=False)
        aid = await self.alert("ETH", sent=False)
        await self.db.mark_ambiguous(aid)
        signal = SimpleNamespace(coin="SOL", mode="FLIP", ticker="KXSOL15M-T", side="Down",
                                 contracts=4, maker_cents=49, strike=100, window_close=CLOSE)
        await store.paper_flip(self.db, signal, CLOSE-400)
        await recaps.tick(self.client, CLOSE+30)
        await recaps.tick(self.client, CLOSE+930)
        self.channel.send.assert_not_awaited()

    async def test_multiple_pings_one_recap_filtered_by_window_no_reposts(self):
        await self.grade(await self.alert("XRP", close=CLOSE-900))
        await self.grade(await self.alert())
        await self.grade(await self.alert("ETH"))
        await recaps.tick(self.client, CLOSE+29)
        self.channel.send.assert_not_awaited()
        await recaps.tick(self.client, CLOSE+30)
        await recaps.tick(self.client, CLOSE+60)
        await self.db.close()
        await self.db.open()
        await recaps.setup(self.db, CLOSE+80)
        await recaps.tick(self.client, CLOSE+90)
        await recaps.tick(self.client, CLOSE+930)
        self.channel.send.assert_awaited_once()
        args = self.channel.send.await_args.kwargs
        self.assertTrue(args["silent"])
        self.assertEqual(args["allowed_mentions"].to_dict()["parse"], [])
        self.assertIn("2/2 wins", args["embed"].description)
        self.assertIn("+$0.66", args["embed"].description)
        self.assertIn("3/3 wins", args["embed"].fields[1].value)
        self.assertNotIn("XRP", args["embed"].fields[0].value)
        self.assertNotIn("pending", str(args["embed"].to_dict()))
        self.edit.assert_not_awaited()

    async def test_pending_is_edited_after_close_even_during_a_quiet_window(self):
        aid = await self.alert()
        await recaps.tick(self.client, CLOSE+30)
        self.assertIn("1 pending", self.channel.send.await_args.kwargs["embed"].description)
        await self.grade(aid)
        await recaps.tick(self.client, CLOSE+930)
        await recaps.tick(self.client, CLOSE+960)
        self.channel.send.assert_awaited_once()
        self.edit.assert_awaited_once()
        self.channel.get_partial_message.assert_called_once_with(101)
        self.assertIn("1/1 wins", self.edit.await_args.kwargs["embed"].description)

    async def test_never_falls_back_and_discovers_new_channel_without_restart(self):
        await self.alert()
        self.guild.text_channels.remove(self.channel)
        await recaps.tick(self.client, CLOSE+30)
        self.assertIn("Waiting", recaps.status(self.client))
        self.guild.text_channels.extend([self.channel, self.channel])
        await recaps.tick(self.client, CLOSE+60)
        self.guild.text_channels.pop()
        self.channel.permissions_for.return_value.embed_links = False
        await recaps.tick(self.client, CLOSE+90)
        self.channel.permissions_for.return_value.embed_links = True
        self.client.config.guild_id = 32
        await recaps.tick(self.client, CLOSE+120)
        self.channel.send.assert_not_awaited()
        self.client.config.guild_id = 9
        self.client.config.channel_id = None
        await recaps.tick(self.client, CLOSE+150)
        self.channel.send.assert_awaited_once()
        self.scalp.send.assert_not_called()

    async def test_recovers_uncertain_discord_receipt_without_a_second_post(self):
        await self.grade(await self.alert())
        self.channel.send.side_effect = TimeoutError()
        with self.assertLogs("crypto_scanner.recaps", level="ERROR"):
            await recaps.tick(self.client, CLOSE+30)
        embed = self.channel.send.await_args.kwargs["embed"]

        async def history(**kwargs):
            yield SimpleNamespace(id=988, author=self.client.user, embeds=[embed])

        self.channel.history = history
        await recaps.tick(self.client, CLOSE+60)
        await recaps.tick(self.client, CLOSE+90)
        self.channel.send.assert_awaited_once()
        self.channel.get_partial_message.assert_called_once_with(988)
        self.edit.assert_awaited_once()
