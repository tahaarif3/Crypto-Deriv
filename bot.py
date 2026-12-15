"""Discord interface for the 15-minute scanner and manual trade journal."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from datetime import UTC, datetime
from typing import Literal

import aiohttp
import discord
from discord import app_commands

from alerts import check_alert_headers, money, number, record_alert_response
from config import Config, load_config
from database import Database
from delivery import ScalpDelivery, destination
from fees import fill_price
from market import COINS, DATASET_COINS, ET, MarketScanner
from ml.collect import sample_live, track_settlements
from ml.export_windows import WINDOWS_PER_DAY, export_windows, recent_coverage
from ml.windows import track_windows
from performance import recaps, report
from performance.spot import SpotRecorder
from performance.tracker import Tracker

LOG = logging.getLogger("crypto_scanner.discord")


def metric_text(stats) -> str:
    return (
        f"{stats['completed']} completed · {stats['wins']} wins · {stats['win_rate']:.1f}% win rate\n"
        f"Gross {money(stats['gross'], signed=True)} · fees {money(stats['fees'])} · "
        f"net **{money(stats['net'], signed=True)}**\n"
        f"Robinhood net at standard {money(stats['net_standard'], signed=True)} · at Gold {money(stats['net_gold'], signed=True)}\n"
        f"Avg win {money(stats['average_winner'], signed=True)} · avg loss {money(stats['average_loser'], signed=True)} · "
        f"expectancy {money(stats['expectancy'], signed=True)} / trade"
    )


async def private(interaction: discord.Interaction, message: str):
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


async def explain_error(interaction: discord.Interaction, error: Exception):
    error = getattr(error, "original", error)
    if isinstance(error, ValueError):
        await private(interaction, str(error))
        return
    LOG.error("Interaction %s failed", interaction.id, exc_info=error)
    await private(interaction, "The operation encountered an error. Check /history before retrying a fill.")


async def authorized(interaction: discord.Interaction, user_id: int) -> bool:
    if interaction.user.id == user_id:
        return True
    await private(interaction, "Only the configured Discord user can use this scanner.")
    return False


class OwnerTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await authorized(interaction, self.client.config.user_id)

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        await explain_error(interaction, error)


class EntryModal(discord.ui.Modal, title="Paper / manual entry log"):
    def __init__(self, client: ScannerBot, alert: dict):
        super().__init__(timeout=300)
        self.client, self.alert = client, alert
        self.ticker = discord.ui.TextInput(label="Ticker", default=alert["ticker"], max_length=100)
        self.side = discord.ui.TextInput(label="Side", default=alert["side"], max_length=4)
        self.size = discord.ui.TextInput(label="Filled contracts", default=str(alert["contracts"]), max_length=8)
        self.price = discord.ui.TextInput(label="Actual fill price (cents)", default=number(alert["entry_cents"]), max_length=8)
        for item in (self.ticker, self.side, self.size, self.price):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        if not await authorized(interaction, self.client.config.user_id):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.ticker.value.strip() != self.alert["ticker"] or self.side.value.strip().lower() != self.alert["side"].lower():
            raise ValueError("The ticker and side must match this alert. Use /log for another contract.")
        if not self.size.value.isascii() or not self.size.value.isdigit() or int(self.size.value) < 1:
            raise ValueError("Enter a positive whole number of filled contracts.")
        trade_id = await self.client.db.log_trade(
            self.alert["coin"], self.alert["side"], int(self.size.value), fill_price(self.price.value),
            self.client.config.gold, ticker=self.alert["ticker"], alert_id=self.alert["id"], request_id=str(interaction.id),
        )
        await private(interaction, await self.client.trade_receipt(trade_id))

    async def on_error(self, interaction, error):
        await explain_error(interaction, error)


class AlertActions(discord.ui.View):
    """One persistent handler for every historical alert, including after a restart."""

    def __init__(self, client: ScannerBot):
        super().__init__(timeout=None)
        self.client = client

    async def interaction_check(self, interaction):
        return await authorized(interaction, self.client.config.user_id)

    async def alert_for(self, interaction):
        message = interaction.message
        if (message is None
                or message.author.id != self.client.user.id or not message.embeds):
            raise ValueError("This alert could not be identified.")
        footer = message.embeds[0].footer.text or ""
        raw_id = footer.split(" · ", 1)[0].removeprefix("Alert #")
        if not raw_id.isdecimal():
            raise ValueError("This alert is missing its journal ID.")
        alert = await self.client.db.get_alert(int(raw_id))
        if not alert or alert["message_id"] not in (None, message.id):
            raise ValueError("This message does not match a stored alert.")
        if alert["message_id"] is None:
            if message.channel.id != destination(self.client):
                raise ValueError("This message is outside the configured scalp channel.")
            # A delivered message is proof of delivery after an interrupted send.
            await self.client.db.mark_sent(alert["id"], message.id, now=message.created_at.timestamp())
        return alert

    @discord.ui.button(label="Log Entry", emoji="✅", style=discord.ButtonStyle.success, custom_id="crypto15:entry")
    async def entry(self, interaction, button):
        alert = await self.alert_for(interaction)
        if alert["decision"]:
            raise ValueError(f"This alert is already {alert['decision']}.")
        await interaction.response.send_modal(EntryModal(self.client, alert))

    @discord.ui.button(label="Skipped", emoji="🚫", style=discord.ButtonStyle.secondary, custom_id="crypto15:skip")
    async def skip(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        alert = await self.alert_for(interaction)
        skipped = await self.client.db.skip_alert(alert["id"])
        await private(interaction, f"Recorded skip for alert #{alert['id']}." if skipped else "This alert already has a decision.")

    async def on_error(self, interaction, error, item):
        await explain_error(interaction, error)


class ScannerBot(discord.Client):
    def __init__(self, config: Config):
        trace = aiohttp.TraceConfig()
        trace.on_request_headers_sent.append(check_alert_headers)
        trace.on_request_end.append(record_alert_response)
        super().__init__(intents=discord.Intents(guilds=True), allowed_mentions=discord.AllowedMentions.none(), http_trace=trace)
        self.config = config
        self.strategy = config.strategy
        self.settings_lock = asyncio.Lock()
        self.db = Database(config.database_path)
        self.scanner = MarketScanner(config.kalshi_base_url)
        self.scanner.recorder = SpotRecorder(self.db)
        self.performance = Tracker(self.db, self.scanner.recorder, config.kalshi_base_url)
        self.scalp = ScalpDelivery(self, AlertActions)
        self.tree = OwnerTree(self)
        register_commands(self)
        report.register(self)
        self.workers: list[asyncio.Task] = []
        self.started = datetime.now(UTC)

    async def setup_hook(self):
        await self.db.open()
        await self.performance.setup()
        await recaps.setup(self.db, time.time())
        self.strategy = self.config.strategy.with_saved_settings(await self.db.get_config())
        self.add_view(AlertActions(self))
        await self.tree.sync()
        self.workers.append(asyncio.create_task(self.scan_forever(), name="market-feeds"))
        if self.config.ml_collection_enabled:
            self.workers.append(asyncio.create_task(sample_live(self.db, self.scanner), name="ml-snapshots"))
            self.workers.append(asyncio.create_task(
                track_settlements(self.db, self.config.kalshi_base_url), name="ml-settlements"))
            self.workers.append(asyncio.create_task(track_windows(self.db), name="spot-windows"))
        self.workers.append(asyncio.create_task(self.scalp.deliver_forever(), name="scalp-delivery"))
        self.workers.append(asyncio.create_task(self.scanner.recorder.run(), name="paper-spot"))
        self.workers.append(asyncio.create_task(self.performance.run(), name="performance"))
        self.workers.append(asyncio.create_task(recaps.run(self), name="performance-recaps"))

    async def close(self):
        for task in self.workers:
            task.cancel()
        if self.workers:
            await asyncio.gather(*self.workers, return_exceptions=True)
        try:
            await super().close()
        finally:
            await self.db.close()

    async def on_ready(self):
        LOG.info("Connected as %s", self.user)

    async def scan_forever(self):
        while True:
            try:
                await self.scanner.run(self.scalp.on_snapshot)
            except Exception:
                LOG.exception("Scanner stopped unexpectedly; restarting")
            await asyncio.sleep(5)

    async def trade_receipt(self, trade_id):
        row = await self.db.get_trade(trade_id)
        return (
            f"Manual journal (Robinhood fee estimate) · **#{trade_id} {row['coin']} {row['side']}** · {row['status']}\n"
            f"{row['contracts']} entered at {number(row['entry_cents'])}¢ · {row['remaining']} open\n"
            f"Gross on exited lots {money(row['gross'], signed=True)} · estimated fees {money(row['fees'])} · "
            f"net to date {money(row['net'], signed=True)}"
        )


def register_commands(bot: ScannerBot) -> None:
    @bot.tree.command(description="Preview SURGE alerts and paper FLIPs across BTC, ETH, SOL and XRP.")
    async def scan(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await bot.scalp.scan_embed(), ephemeral=True)

    @bot.tree.command(description="Download completed BTC, ETH, SOL and XRP 15-minute windows as a private CSV.")
    @app_commands.describe(days="Days to include, from 1 to 30 (default 1)")
    async def dataset(interaction: discord.Interaction, days: app_commands.Range[int, 1, 30] = 1):
        await interaction.response.defer(ephemeral=True, thinking=True)
        with io.StringIO(newline="") as output:
            count = await asyncio.to_thread(export_windows, bot.db.path, output, days)
            if not count:
                await private(interaction, "No completed windows have been recorded for those dates yet.")
                return
            with io.BytesIO(output.getvalue().encode("utf-8")) as data:
                expected = WINDOWS_PER_DAY * len(DATASET_COINS) * days
                message = f"{count} of {expected} possible rows for {', '.join(DATASET_COINS)}. Times are UTC."
                await interaction.followup.send(message,
                                                file=discord.File(data, filename="crypto-15min-windows.csv"),
                                                ephemeral=True)

    @bot.tree.command(description="Show market feeds, saved 15-minute windows, recent snapshots and alert delivery.")
    async def status(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        snap = bot.scanner.snapshot(now)
        embed = discord.Embed(title="Scalp scanner status", description=bot.scalp.status(), timestamp=now)
        polled = discord.utils.format_dt(snap.polled_at, "R") if snap.polled_at else "waiting"
        embed.add_field(name="Last Kalshi poll", value=polled, inline=False)
        embed.add_field(name="Performance recaps", value=recaps.status(bot), inline=False)
        for coin in COINS:
            spot = snap.spots.get(coin)
            age = f"{(now - spot.time).total_seconds():.1f}s ago" if spot else "waiting"
            market = snap.markets.get(coin)
            detail = snap.errors.get(coin) or (market.ticker if market else "Waiting for contract")
            span = number(snap.range_60s.get(coin))
            velocity = number(snap.velocity_30s.get(coin))
            embed.add_field(name=coin, value=f"{detail} · Coinbase {age}\n60s range {span} USD · "
                            f"30s change {velocity} USD", inline=False)
        coverage = await asyncio.to_thread(recent_coverage, bot.db.path, now.timestamp())
        saved = []
        for coin, (windows, results, latest) in coverage.items():
            age = f"{int(now.timestamp() - latest)}s ago" if latest is not None else "none in 15m"
            saved.append(f"{coin} · {windows}/{WINDOWS_PER_DAY} windows · {results} results · last snapshot {age}")
        if not bot.config.ml_collection_enabled:
            saved.append("In-bot recording is disabled.")
        embed.add_field(name="Dataset · last 24 completed hours", value="\n".join(saved), inline=False)
        embed.set_footer(text="Alert only · conservative Kalshi taker fees on entry and exit · "
                         f"risk cap {money(bot.strategy.max_risk_usd)}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name="log", description="Journal a paper/manual fill or settlement. Use trade_id to close an open position.")
    @app_commands.describe(
        coin="Coin for a new entry", side="Up = Yes; Down = No",
        contracts="Entry quantity, or quantity to close (defaults to all remaining on close)",
        entry_cents="Actual entry price in cents, e.g. 50", exit_cents="Actual sale price in cents",
        settled_win="For settlement only: True for a win, False for a loss",
        notes="Optional journal note", ticker="Optional Kalshi ticker for a new trade",
        trade_id="ID from /history for a partial exit, full exit or settlement",
    )
    async def log_fill(
        interaction: discord.Interaction,
        coin: Literal["BTC", "ETH", "SOL", "XRP"] | None = None, side: Literal["Up", "Down"] | None = None,
        contracts: app_commands.Range[int, 1, 2147483647] | None = None,
        entry_cents: float | None = None, exit_cents: float | None = None,
        settled_win: bool | None = None, notes: str = "", ticker: str | None = None, trade_id: int | None = None,
    ):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if trade_id is not None:
            if any(value is not None for value in (coin, side, entry_cents, ticker)):
                raise ValueError("To close by trade_id use the exit price or settlement, optional exit quantity and notes.")
            trade_id = await bot.db.close_trade(
                trade_id, contracts=contracts, exit_cents=exit_cents, settled_win=settled_win,
                notes=notes, request_id=str(interaction.id),
            )
        else:
            if coin is None or side is None or contracts is None or entry_cents is None:
                raise ValueError("A new journal entry needs coin, side, contracts and entry_cents.")
            trade_id = await bot.db.log_trade(
                coin, side, contracts, entry_cents, bot.config.gold, ticker=ticker, exit_cents=exit_cents,
                settled_win=settled_win, notes=notes, request_id=str(interaction.id),
            )
        await private(interaction, await bot.trade_receipt(trade_id))

    @bot.tree.command(description="Show the first 100 completed journal trades and cumulative net performance.")
    async def pnl(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        sample = await bot.db.metrics(sample=True)
        total = await bot.db.metrics()
        embed = discord.Embed(title=f"Validation sample · {sample['completed']} / 100 trades")
        embed.add_field(name="First 100 completed positions", value=metric_text(sample), inline=False)
        if total["completed"] > sample["completed"]:
            embed.add_field(name="All completed positions", value=metric_text(total), inline=False)
        embed.add_field(
            name="Journal totals",
            value=f"{total['open']} positions open · estimated fees across all entries and exits {money(total['fees_paid'])}",
            inline=False,
        )
        embed.set_footer(text="Completed positions only. Estimated fees use the Robinhood tier recorded at entry.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(description="Summarize alerts, journal activity and closed-position P&L for today's Eastern session.")
    async def summary(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        midnight = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
        stats = await bot.db.metrics(since=int(midnight.timestamp()))
        embed = discord.Embed(title=f"Session summary · {midnight:%b %d, %Y} ET")
        embed.add_field(name="Positions completed today", value=metric_text(stats), inline=False)
        embed.add_field(
            name="Session activity",
            value=f"{stats['sent']} alerts · {stats['skipped']} marked skipped · {stats['open']} positions currently open\n"
                  f"Estimated fees on today's orders {money(stats['fees_paid'])}",
            inline=False,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(description="Show recent journal entries, open quantities and net P&L to date.")
    @app_commands.describe(limit="Number of recent positions to show (1–25)")
    async def history(interaction: discord.Interaction, limit: app_commands.Range[int, 1, 25] = 10):
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await bot.db.history(limit)
        if not rows:
            await private(interaction, "No journal entries yet.")
            return
        lines = ["ID    Coin Side  Qty Open Entry¢       Net   State"]
        for row in rows:
            lines.append(
                f"{row['id']:<5} {row['coin']:<4} {row['side']:<4} {row['contracts']:>3} "
                f"{row['remaining']:>4} {number(row['entry_cents']):>6} {money(row['net'], signed=True):>9}   {row['status']}"
            )
        embed = discord.Embed(title=f"Recent journal · {len(rows)} positions", description="```\n" + "\n".join(lines) + "\n```")
        embed.set_footer(text="Net includes proceeds on exited lots and all estimated fees to date.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(description="Inspect scalp rules, pause alerts or set the flat $2–$5 risk cap.")
    @app_commands.describe(
        max_risk_usd="Maximum modeled entry cost including a conservative fee allowance",
        alerts_enabled="Enable or pause automatic Discord pings",
    )
    async def config(interaction: discord.Interaction, max_risk_usd: app_commands.Range[float, 2, 5] | None = None,
                     alerts_enabled: bool | None = None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        changes = {"max_risk_usd": max_risk_usd, "alerts_enabled": alerts_enabled}
        changes = {name: value for name, value in changes.items() if value is not None}
        async with bot.settings_lock:
            if changes:
                settings = bot.strategy.with_updates(changes)
                values = settings.as_strings()
                await bot.db.set_config({f"scalp_{name}": values[name] for name in changes})
                bot.strategy = settings
                bot.scalp.updated.set()
        embed = discord.Embed(title="Scalp configuration saved" if changes else "Scalp configuration",
                              description=f"{bot.scalp.status()}\nFlat risk cap {money(bot.strategy.max_risk_usd)}.")
        embed.add_field(name="FLIP · paper only", value="02:00–12:30 left · ask 45–58¢ · cross and two 5s advances. "
                        "One sample per coin per window, even when alerts are paused.", inline=False)
        embed.add_field(name="SURGE · Discord", value="03:30–11:30 left · ask 60–75¢ · ≥0.05% past strike · "
                        "three 5s advances and confirming 30s move.", inline=False)
        embed.add_field(name="Liquidity and limits", value="≥$250 at both best prices · spread ≤2¢ BTC/ETH "
                        "or ≤3¢ SOL/XRP · 60s range must cover modeled +14¢ move.\n"
                        "One SURGE per coin per contract window · four alerts per rolling 15 minutes.", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        config = load_config()
    except ValueError as error:
        raise SystemExit(f"Configuration error: {error}") from None
    ScannerBot(config).run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
