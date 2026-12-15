import csv
import io
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import ScannerBot
from config import Config, Strategy
from database import Database
from market import ET
from performance import report, store
from performance.models import Event
from performance.spot import SpotRecorder
from performance.tracker import Tracker, observations, pack, unpack

T = 1797280401.0
CLOSE = 1797281100


class TrackingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.sqlite3"
        self.db = Database(self.path)
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.recorder = SpotRecorder(self.db)
        self.recorder.history = AsyncMock(return_value=([], True))
        self.tracker = Tracker(self.db, self.recorder, "http://localhost")
        with patch("performance.tracker.time.time", return_value=T - 60):
            await self.tracker.setup()
        self.source = SimpleNamespace(fetch=AsyncMock(return_value=[]))

    async def confirmed(self, coin="BTC", when=T):
        aid = await self.db.reserve_scalp(coin, CLOSE, "Up", f"KX{coin}15M-T", 3, 62, "SURGE",
                                          now=when-1, strike=D("100.05"))
        await self.db.mark_sent(aid, 1000 + aid, now=when)
        await store.sync_alerts(self.db)
        return aid

    async def rows(self):
        return await store.results(self.db, T - 1, CLOSE + 1)

    async def test_only_confirmed_sends_with_discord_timestamp_and_immutable_plan(self):
        await self.confirmed()
        await self.db.reserve_scalp("ETH", CLOSE, "Down", "KXETH15M-T", 4, 53, "FLIP", now=T)
        uncertain = await self.db.reserve_scalp("SOL", CLOSE, "Down", "KXSOL15M-T", 4, 53, "FLIP", now=T)
        await self.db.mark_ambiguous(uncertain)
        await store.sync_alerts(self.db)
        row, = await self.rows()
        self.assertEqual((row["sent_at"], row["coin"], row["status"]), (T, "BTC", None))
        self.assertIsNone(await store.next_job(self.db, T+9))
        self.assertEqual(store.plan_for(await store.next_job(self.db, T+10)).strike, D("100.05"))
        await self.db.mark_sent(uncertain, 90123, now=T+1)
        await store.sync_alerts(self.db)
        self.assertEqual(len(await self.rows()), 2)

    async def test_restart_and_retry_do_not_double_count_fills(self):
        await self.confirmed()
        self.source.fetch.return_value = [Event(T+3, "sell", D(62), D(3))]
        job = await store.next_job(self.db, T+30)
        await self.tracker.step(job, self.source, T+30)
        rows = [r for r in await self.rows() if r["variant"] == "baseline"]
        self.assertEqual([r["status"] for r in rows], ["open", "open", "waiting", "waiting"])
        await self.db.close()
        await self.db.open()
        await self.tracker.setup()
        job = await store.next_job(self.db, T+45)
        self.assertEqual(job["through"], T+20)
        await store.failed(self.db, job, T+45)
        self.assertIsNone(await store.next_job(self.db, T+50))
        job = await store.next_job(self.db, T+56)
        self.source.fetch.return_value = [Event(T+25, "buy", D(77), D(4))]
        await self.tracker.step(job, self.source, T+56)
        self.source.fetch.assert_awaited_with("KXBTC15M-T", "Up", T+20, T+46)
        rows = [r for r in await self.rows() if r["variant"] == "baseline"]
        self.assertEqual([r["status"] for r in rows], ["closed", "closed", "unfilled", "unfilled"])
        self.assertEqual(D(rows[0]["net"]), D(".33"))
        self.assertEqual(rows[0]["trigger"], "target")
        self.assertFalse(await self.db.history())

    async def test_history_missing_evidence_is_unknown_not_a_loss(self):
        await self.confirmed()
        self.tracker.started = T + 1
        self.recorder.history.return_value = [], False
        job = await store.next_job(self.db, CLOSE+20)
        await self.tracker.step(job, self.source, CLOSE+20)
        self.source.fetch.assert_not_awaited()
        self.assertEqual({r["status"] for r in await self.rows()}, {"unknown"})
        self.assertIsNone(await store.next_job(self.db, CLOSE+50))

    async def test_experiments_are_prospective_and_restart_does_not_move_start(self):
        await self.confirmed("ETH", when=T-61)
        await self.confirmed()
        await self.tracker.setup()
        self.recorder.history.return_value = [], False
        self.source.fetch.return_value = [Event(T+1, "sell", D(61), D(3)), Event(T+2, "buy", D(83), D(3))]
        for _ in range(2):
            job = await store.next_job(self.db, T+26)
            self.assertEqual(bool(job["experiments"]), job["coin"] == "BTC")
            await self.tracker.step(job, self.source, T+26)
        rows = await store.results(self.db, T-100, CLOSE+1)
        self.assertEqual(len([r for r in rows if r["coin"] == "BTC"]), 28)
        self.assertEqual(len([r for r in rows if r["coin"] == "ETH"]), 4)
        self.assertEqual({r["variant"] for r in rows if r["coin"] == "ETH"}, {"baseline"})

    async def test_hold_waits_across_restart_without_more_trades_or_guessed_settlement(self):
        await self.confirmed()
        self.source.fetch.return_value = [Event(T+1, "sell", D(61), D(3)), Event(T+3, "buy", D(83), D(3))]
        job = await store.next_job(self.db, T+30)
        await self.tracker.step(job, self.source, T+30)
        self.assertIsNone(await store.next_job(self.db, CLOSE-1))
        rows = await self.rows()
        self.assertEqual(len(rows), 28)
        self.assertEqual(await store.results(self.db, T-1, CLOSE+1, scope="paper"), [])
        display = await store.results(self.db, T-1, CLOSE+1, scope="alerts", delay=5)
        self.assertEqual(len(display), 10)
        self.assertTrue(all(r["variant"] == "baseline" or r["delay"] == 5 for r in display))
        open_hold, = [r for r in rows if r["status"] == "open"]
        self.assertEqual((open_hold["variant"], open_hold["delay"]), ("hold", 0))
        async with self.db._transaction() as conn:
            self.assertEqual((await self.db._one(conn, "SELECT COUNT(*) FROM perf_chunks"))[0], 0)
        await self.db.close()
        await self.db.open()
        await self.tracker.setup()
        job = await store.next_job(self.db, CLOSE+20)
        await self.tracker.step(job, self.source, CLOSE+20)
        self.assertEqual(rows, await self.rows())
        api = SimpleNamespace(get=AsyncMock(return_value={"market": dict(
            ticker="KXBTC15M-T", status="finalized", result="no", floor_strike=100.05,
            open_time=datetime.fromtimestamp(CLOSE-900, ET).isoformat(),
            close_time=datetime.fromtimestamp(CLOSE, ET).isoformat())}))
        job = await store.next_job(self.db, CLOSE+55)
        await self.tracker._check_result(job, api, CLOSE+55)
        await self.tracker.step(job, self.source, CLOSE+55)
        self.source.fetch.assert_awaited_once()
        self.recorder.history.assert_awaited_once()
        self.assertIsNone(await store.next_job(self.db, CLOSE+150))
        settled = await self.rows()
        self.assertEqual({r["settlement"] for r in settled}, {"no"})
        hold, = [r for r in settled if r["variant"] == "hold" and r["delay"] == 0]
        self.assertEqual((hold["status"], hold["trigger"], D(hold["net"])), ("closed", "settlement", D("-1.92")))
        self.assertEqual([r["net"] for r in rows if r["variant"] != "hold"],
                         [r["net"] for r in settled if r["variant"] != "hold"])

    async def test_archive_replays_real_trades_and_intra_sample_exit(self):
        await self.confirmed()
        self.tracker.started = T+1
        job = await store.next_job(self.db, CLOSE+20)
        events = [Event(T+1, "sell", D(61), D(3)), Event(T+2.5, "spot", D("100.04")),
                  Event(T+3, "sell", D(58), D(3)), Event(T+10, "buy", D(81), D(3))]
        blob = pack(events)
        self.assertEqual(list(unpack(blob)), events)
        async with self.db._transaction(write=True) as conn:
            await conn.execute("INSERT INTO perf_chunks VALUES (?,?,?)", (job["id"], CLOSE, blob))
        await self.tracker.step(job, self.source, CLOSE+20)
        rows = await self.rows()
        first = next(r for r in rows if r["variant"]=="baseline" and r["delay"]==0)
        self.assertEqual(first["trigger"], "recross")
        self.assertEqual(first["quality"], "archive")
        self.assertEqual(D(first["net"]), D("-.24"))

    async def test_quotes_use_book_timestamp_correct_depth_and_side(self):
        await self.confirmed()
        job = await store.next_job(self.db, T+15)
        plan = store.plan_for({**job, "side":"Down"})
        r = dict(observed_at=T+12, spot_ts=T+8, book_ts=T+9, spot_usd=101,
                 no_bid_cents=58, no_ask_cents=60, yes_depth=5, no_depth=50)
        expected = [Event(T+9, "bid", D(58), D(50)), Event(T+9, "ask", D(60), D(5))]
        self.assertEqual(list(observations(plan, [r], spot_fallback=False)), expected)
        self.assertEqual(list(observations(plan, [dict(r, book_ts=T)], spot_fallback=False)), [])

    async def test_private_report_filters_date_and_includes_delays_in_csv(self):
        await self.confirmed()
        job = await store.next_job(self.db, T+30)
        self.source.fetch.return_value = [Event(T+3, "sell", D(61), D(3)), Event(T+8, "buy", D(77), D(3))]
        await self.tracker.step(job, self.source, T+30)
        bot = ScannerBot(Config("fake", 1, 2, "http://localhost", False, str(self.path), Strategy()))
        self.addAsyncCleanup(bot.close)
        await bot.db.open()
        command = bot.tree.get_command("performance")
        self.assertIsNotNone(command)
        response = SimpleNamespace(defer=AsyncMock())
        async def check(*, embed, file, ephemeral):
            self.assertTrue(ephemeral)
            self.assertIn("100.0%", embed.fields[0].value)
            self.assertLess(len(embed), 6000)
            records = list(csv.DictReader(io.StringIO(file.fp.read().decode())))
            self.assertEqual([r["delay_seconds"] for r in records if r["variant"]=="baseline"], ["0","2","5","10"])
        send = AsyncMock(side_effect=check)
        call = SimpleNamespace(response=response, followup=SimpleNamespace(send=send))
        with patch("performance.report.datetime", wraps=datetime) as dt:
            dt.now.return_value = datetime.fromtimestamp(T+60, ET)
            await command.callback(call, export=True)
        send.assert_awaited_once()

    def test_bounds_use_local_midnight_during_dst(self):
        now = datetime(2026, 3, 9, 11, tzinfo=ET)
        s, e = report.bounds("yesterday", now)
        self.assertEqual(e.timestamp()-s.timestamp(), 23*3600)
        s, e = report.bounds("week", now)
        self.assertEqual(e - s, timedelta(days=7))
        self.assertEqual((s.day, e.day), (3, 10))
