"""Discord interface for the 15-minute scanner and manual trade journal."""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import UTC, datetime
from typing import Literal

import aiohttp
import discord
from discord import app_commands

from alerts import check_alert_headers, money, number, record_alert_response
from config import Config, load_config
from database import Database
from fees import fill_price
from market import COINS, ET, MarketScanner, Snapshot, completed_samples
from ml.collect import sample_live, track_settlements
from ml.export_windows import export_windows
from ml.windows import track_windows
from strategies import fade, lotto

LOG = logging.getLogger("crypto_scanner.discord")


def metric_text(stats) -> str:
    return (
        f"{stats['completed']} completed · {stats['wins']} wins · {stats['win_rate']:.1f}% win rate\n"
        f"Gross {money(stats['gross'], signed=True)} · fees {money(stats['fees'])} · "
        f"net **{money(stats['net'], signed=True)}**\n"
        f"Net at standard {money(stats['net_standard'], signed=True)} · at Gold {money(stats['net_gold'], signed=True)}\n"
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
        if (message is None or message.channel.id != self.client.config.channel_id
                or message.author.id != self.client.user.id or not message.embeds):
            raise ValueError("This alert could not be identified.")
        footer = message.embeds[0].footer.text or ""
        raw_id = footer.split(" · ", 1)[0].removeprefix(fade.ALERT_PREFIX)
        if not raw_id.isdecimal():
            raise ValueError("This alert is missing its journal ID.")
        alert = await self.client.db.get_alert(int(raw_id))
        if not alert or alert["message_id"] not in (None, message.id):
            raise ValueError("This message does not match a stored alert.")
        if alert["message_id"] is None:
            # A delivered message is proof of delivery after an interrupted send.
            await self.client.db.mark_sent(alert["id"], message.id)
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
        self.fade = fade.FadeDelivery(self, AlertActions)
        self.lotto = lotto.LottoDelivery(self)
        self.strategies = (self.fade, self.lotto)
        self.scanner = MarketScanner(
            config.kalshi_base_url, on_tick=self.fade.tracker.on_tick,
            on_reset=self.fade.tracker.reset,
        )
        self.tree = OwnerTree(self)
        register_commands(self)
        if self.lotto.channel_id:
            self.lotto.register_command()
        self.workers: list[asyncio.Task] = []
        self.started = datetime.now(UTC)

    async def setup_hook(self):
        await self.db.open()
        self.strategy = self.config.strategy.with_saved_settings(await self.db.get_config())
        await self.db.observe_signal(None)
        self.add_view(AlertActions(self))
        await self.tree.sync()
        self.workers.append(asyncio.create_task(self.scan_forever(), name="market-feeds"))
        if self.config.ml_collection_enabled:
            self.workers.append(asyncio.create_task(sample_live(self.db, self.scanner), name="ml-snapshots"))
            self.workers.append(asyncio.create_task(
                track_settlements(self.db, self.config.kalshi_base_url), name="ml-settlements"))
            self.workers.append(asyncio.create_task(track_windows(self.db), name="spot-windows"))
        for strategy in self.strategies:
            for worker in strategy.workers():
                self.workers.append(asyncio.create_task(worker, name=f"{strategy.name}-{worker.__name__}"))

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

    def on_poll(self, snap: Snapshot, now: datetime):
        for strategy in self.strategies:
            try:
                strategy.on_poll(snap, now)
            except Exception:
                LOG.exception("%s poll failed", strategy.name)

    async def scan_forever(self):
        while True:
            try:
                await self.scanner.run(self.fade.observe_snapshot, on_poll=self.on_poll)
            except Exception:
                LOG.exception("Scanner stopped unexpectedly; restarting")
            await asyncio.sleep(5)

    async def trade_receipt(self, trade_id):
        row = await self.db.get_trade(trade_id)
        return (
            f"Paper / manual journal · **#{trade_id} {row['coin']} {row['side']}** · {row['status']}\n"
            f"{row['contracts']} entered at {number(row['entry_cents'])}¢ · {row['remaining']} open\n"
            f"Gross on exited lots {money(row['gross'], signed=True)} · fees paid {money(row['fees'])} · "
            f"net to date {money(row['net'], signed=True)}"
        )


def register_commands(bot: ScannerBot) -> None:
    @bot.tree.command(description="Inspect current BTC and ETH markets and the divergence gates.")
    async def scan(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await bot.fade.scan_embed(), ephemeral=True)

    @bot.tree.command(description="Download completed BTC and ETH 15-minute windows as a private CSV.")
    @app_commands.describe(days="Days to include, from 1 to 30 (default 1)")
    async def dataset(interaction: discord.Interaction, days: app_commands.Range[int, 1, 30] = 1):
        await interaction.response.defer(ephemeral=True, thinking=True)
        with io.StringIO(newline="") as output:
            count = await asyncio.to_thread(export_windows, bot.db.path, output, days)
            if not count:
                await private(interaction, "No completed windows have been recorded for those dates yet.")
                return
            with io.BytesIO(output.getvalue().encode("utf-8")) as data:
                await interaction.followup.send(f"{count} of {192 * days} possible BTC and ETH rows. Times are UTC.",
                                                file=discord.File(data, filename="crypto-15min-windows.csv"),
                                                ephemeral=True)

    @bot.tree.command(description="Show market feed health, alert delivery and active fee assumptions.")
    async def status(interaction: discord.Interaction):
        snap = bot.fade.snapshot()
        now = datetime.now(UTC)
        strategy = bot.strategy
        embed = discord.Embed(title="Scanner status", timestamp=now)
        kalshi = discord.utils.format_dt(snap.polled_at, "R") if snap.polled_at else "waiting"
        embed.add_field(name="Kalshi · last completed poll", value=kalshi, inline=False)
        ticks = []
        for coin in COINS:
            spot = snap.spots.get(coin)
            age = f"{(now - spot.time).total_seconds():.1f}s ago" if spot else "waiting"
            ticks.append(f"{coin} {age}")
        embed.add_field(name="Coinbase · latest trades", value=" · ".join(ticks), inline=False)
        for coin in COINS:
            state = [fade.arms_text(snap, coin), f"5s velocity · {fade.velocity_text(completed_samples(snap, coin, now))}"]
            market = snap.markets.get(coin)
            if market:
                state.append(f"Theta · {fade.theta_text(market.close_time, now, strategy)}")
            embed.add_field(name=coin, value="\n".join(state), inline=False)
        check = fade.assess(snap, strategy, bot.config.gold, now)
        if check.plan:
            signal, plan = check.evaluation.signal, check.plan
            eligibility = (
                f"{signal.target.coin} {signal.side} at {number(signal.entry_cents)}¢ · "
                f"spread {number(signal.target.book.spread)}¢ · {number(signal.bid_depth)} on the exit bid "
                f"for {plan.contracts} contracts\nConditional settlement EV {money(plan.settlement_ev_usd, signed=True)} · "
                f"net at anchor bid {money(plan.convergence_pnl.net, signed=True)} · stop {number(plan.stop_cents)}¢"
            )
        else:
            eligibility = "\n".join(check.reasons)
        embed.add_field(name="Current setup", value=eligibility[:1024] or "Waiting for markets", inline=False)
        if snap.errors:
            embed.add_field(name="Feed issues", value="\n".join(map(str, snap.errors.values()))[:1024], inline=False)
        mode = "enabled" if bot.strategy.alerts_enabled else "paused"
        embed.add_field(name=f"Alerts {mode}", value=bot.fade.status, inline=False)
        if bot.lotto.channel_id:
            lotto_status = f"<#{bot.lotto.channel_id}>\n" + "\n".join(f"{coin} · {bot.lotto.status[coin]}" for coin in COINS)
        else:
            lotto_status = "Disabled · set a dedicated lotto channel ID to enable."
        embed.add_field(name="Lotto alerts", value=lotto_status, inline=False)
        embed.add_field(name="ML collection", value="5s snapshots, 15-minute OHLC and Kalshi settlements · /dataset"
                        if bot.config.ml_collection_enabled else "Disabled", inline=False)
        tier = "Gold" if bot.config.gold else "standard"
        embed.add_field(name="Journal", value=f"Manual fills · {tier} fee model", inline=False)
        embed.add_field(name="Process started", value=discord.utils.format_dt(bot.started, "R"))
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="log", description="Journal a paper/manual fill or settlement. Use trade_id to close an open position.")
    @app_commands.describe(
        coin="Coin for a new entry", side="Up = Yes; Down = No",
        contracts="Entry quantity, or quantity to close (defaults to all remaining on close)",
        entry_cents="Actual entry price in cents, e.g. 26", exit_cents="Actual sale price in cents",
        settled_win="For settlement only: True for a win, False for a loss",
        notes="Optional journal note", ticker="Optional Kalshi ticker for a new trade",
        trade_id="ID from /history for a partial exit, full exit or settlement",
    )
    async def log_fill(
        interaction: discord.Interaction,
        coin: Literal["BTC", "ETH"] | None = None, side: Literal["Up", "Down"] | None = None,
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
            value=f"{total['open']} positions open · fees paid across all entries and exits {money(total['fees_paid'])}",
            inline=False,
        )
        embed.set_footer(text="Gross, net and win rate above use fully closed positions. Actual net uses the tier recorded at entry.")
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
                  f"Fees paid on today's orders {money(stats['fees_paid'])}",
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
        embed.set_footer(text="Net includes proceeds on exited lots and all fees paid to date.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(description="Inspect live thresholds or save new alert settings.")
    @app_commands.describe(
        min_divergence_cents="Base arming gap in cents. Expanded buys can arm one cent closer.",
        entry_min_cents="Lower bound of the near-ATM executable trigger (42–52¢)",
        entry_max_cents="Upper bound of the near-ATM executable trigger (42–52¢)",
        max_risk_usd="Maximum modeled entry cost including fees",
        alerts_enabled="Enable or pause automatic Discord pings",
        expanded_buys="Use earlier Up/Yes fade signals for BTC and ETH",
    )
    async def config(
        interaction: discord.Interaction, min_divergence_cents: int | None = None, max_risk_usd: float | None = None,
        entry_min_cents: int | None = None, entry_max_cents: int | None = None, alerts_enabled: bool | None = None,
        expanded_buys: bool | None = None,
    ):
        await interaction.response.defer(ephemeral=True, thinking=True)
        changes = {
            "min_divergence_cents": min_divergence_cents, "max_risk_usd": max_risk_usd,
            "entry_min_cents": entry_min_cents, "entry_max_cents": entry_max_cents, "alerts_enabled": alerts_enabled,
            "expanded_buys": expanded_buys,
        }
        changes = {name: value for name, value in changes.items() if value is not None}
        async with bot.settings_lock:
            settings = bot.strategy
            if changes:
                settings = settings.with_updates(changes)
                values = settings.as_strings()
                await bot.db.set_config({name: values[name] for name in changes})
                bot.strategy = settings
                bot.fade.updated.set()
        embed = discord.Embed(title="Live configuration saved" if changes else "Live configuration")
        embed.description = "\n".join(f"`{name}`  {value}" for name, value in settings.as_strings().items())
        embed.add_field(
            name="Watch and trigger",
            value=f"Arm at {settings.arm_min_cents}–{settings.arm_max_cents}¢, then wait for a retrace to "
                  f"{settings.entry_min_cents}–{settings.entry_max_cents}¢ and confirmed spot momentum.",
            inline=False,
        )
        if settings.expanded_buys:
            embed.add_field(name="Up/Yes confirmation", value="The newest five-second close must exceed both "
                            "previous closes and spot must still hold that price. The anchor must stay above strike.",
                            inline=False)
        embed.add_field(
            name="Time and liquidity",
            value=f"{settings.min_remaining_seconds}–{min(810, settings.max_remaining_seconds)}s to close · "
                  f"35¢ minimum inside 10 minutes · target spread ≤ {settings.max_spread_cents}¢ · "
                  "exit-side top bid must cover the modeled position.",
            inline=False,
        )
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
