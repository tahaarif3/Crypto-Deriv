"""Discord interface for the 15-minute scanner and manual trade journal."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands

from config import Config, Strategy, load_config
from database import Database
from discord_alerts import (
    check_alert_headers,
    money,
    number,
    post_alert,
    record_alert_response,
    timer_text,
)
from fee_engine import Plan, execution_plan, fill_price, invalidation_price
from lotto_discord import LottoDelivery
from scanner import (
    Evaluation,
    MarketScanner,
    Snapshot,
    Spot,
    completed_samples,
    distance_pct,
    evaluate,
)

LOG = logging.getLogger("crypto_scanner.discord")
ET = ZoneInfo("America/New_York")
COINS = ("BTC", "ETH")
ALERT_PREFIX = "Alert #"


@dataclass(frozen=True)
class Assessment:
    evaluation: Evaluation
    plan: Plan | None
    reasons: tuple[str, ...]


def assess(snapshot: Snapshot, strategy: Strategy, gold: bool, now: datetime) -> Assessment:
    """Run identical evidence, sizing, exit-liquidity and value checks for every consumer."""
    evaluation = evaluate(snapshot, strategy, now)
    signal = evaluation.signal
    if signal is None:
        return Assessment(evaluation, None, evaluation.reasons)
    decision = execution_plan(
        signal.entry_cents, strategy.max_risk_usd, gold,
        anchor_bid_cents=signal.anchor.book.bid(signal.side), spread_cents=signal.target.book.spread,
        bid_depth=signal.bid_depth, remaining_seconds=(signal.target.close_time - now).total_seconds(),
    )
    return Assessment(evaluation, decision.plan, (*evaluation.reasons, decision.reason))


def velocity_text(samples: tuple[Spot, ...]) -> str:
    if len(samples) < 3:
        return "Waiting for three consecutive completed 5s samples"
    first, middle, last = samples[-3:]
    elapsed = Decimal(str((last.time - first.time).total_seconds()))
    trail = " → ".join(money(s.price) for s in (first, middle, last))
    if elapsed <= 0:
        return f"{trail} · timestamps overlap"
    velocity = (last.price - first.price) / elapsed
    return f"{trail} · {money(velocity, signed=True)}/s over {number(elapsed)}s"


def theta_text(close_time: datetime, now: datetime, strategy: Strategy) -> str:
    seconds = (close_time - now).total_seconds()
    minutes, tail = divmod(max(0, math.ceil(seconds)), 60)
    clock = f"{minutes:02}:{tail:02}"
    if seconds < strategy.min_remaining_seconds or seconds > min(810, strategy.max_remaining_seconds):
        return f"{clock} remaining · outside entry window"
    if seconds < 390:
        return f"{clock} remaining · late window, 35¢ minimum"
    if seconds <= 600:
        return f"{clock} remaining · 06:30–10:00 window, 35¢ minimum"
    return f"{clock} remaining · early entry window"


def arms_text(snapshot: Snapshot, coin: str) -> str:
    market = snapshot.markets.get(coin)
    if market is None:
        return "Waiting for contract"
    arms = [a for a in snapshot.arms.values() if a.ticker == market.ticker]
    if not arms:
        return "Watching for a cheap divergence"
    return "\n".join(
        f"{arm.side} armed at {number(arm.price_cents)}¢ · gap {number(arm.gap_cents)}¢ · "
        f"{discord.utils.format_dt(arm.time, 'T')}" for arm in arms
    )


def market_text(snapshot: Snapshot, coin: str, now: datetime, strategy: Strategy) -> str:
    market = snapshot.markets.get(coin)
    spot = snapshot.spots.get(coin)
    if not market:
        return "Waiting for an active 15-minute contract."
    book = market.book
    spot_text = "Spot pending" if not spot else f"Spot {money(spot.price)}"
    if spot and market.strike:
        delta = distance_pct(market, spot)
        spot_text += f" ({delta:+.4f}%, tick {(now - spot.time).total_seconds():.0f}s ago)"
    strike = money(market.strike) if market.strike else "pending"
    lines = [f"`{market.ticker}`", f"{spot_text} · strike {strike}"]
    if book:
        lines += [
            f"Yes {number(book.yes_bid)}/{number(book.yes_ask)}¢ · No {number(book.no_bid)}/{number(book.no_ask)}¢",
            f"Spread {number(book.spread)}¢ · bid depth Y/N {number(book.yes_depth)}/{number(book.no_depth)}",
        ]
        if book.spread is not None and book.spread > strategy.max_spread_cents:
            lines.append(f"⚠ Spread exceeds {strategy.max_spread_cents}¢")
    else:
        lines.append("Order book pending")
    lines.append(f"Volume {number(market.volume)} · close {discord.utils.format_dt(market.close_time, 't')}")
    return "\n".join(lines)


def make_alert(snapshot, signal, plan, strategy, gold, alert_id: int | None, now) -> discord.Embed:
    market, anchor, entry = signal.target, signal.anchor, signal.entry_cents
    window = f"{market.open_time.astimezone(ET):%I:%M %p}–{market.close_time.astimezone(ET):%I:%M %p %Z}"
    embed = discord.Embed(
        title=f"{market.coin} {signal.side} reversal · near-ATM trigger",
        description=(
            f"{window}\nArmed at {number(signal.arm.price_cents)}¢ ({number(signal.arm.gap_cents)}¢ gap) "
            f"at {discord.utils.format_dt(signal.arm.time, 'T')} → **{number(entry)}¢** trigger "
            f"({number(signal.gap_cents)}¢ current gap).\n"
            f"Theta passed · {theta_text(market.close_time, now, strategy)}\n"
            f"Velocity passed · {velocity_text(signal.samples)} · {anchor.coin} stayed "
            f"{'below' if signal.side == 'Down' else 'above'} strike"
        ),
        color=discord.Color.green() if signal.side == "Up" else discord.Color.red(),
        timestamp=now,
    )
    embed.add_field(name="Window clock", value=timer_text(market.close_time, now), inline=False)
    for label, leg in (("Target", market), ("Anchor", anchor)):
        details = market_text(snapshot, leg.coin, now, strategy)
        if leg is market:
            details += f"\n{signal.side} exit bid depth {number(signal.bid_depth)} contracts · modeled lot {plan.contracts}"
        embed.add_field(name=f"{label} · {leg.coin}", value=details, inline=False)
    half = plan.contracts // 2
    tier = "Gold" if gold else "standard"
    embed.add_field(
        name=f"Hypothetical passive entry · {'Yes' if signal.side == 'Up' else 'No'} / {signal.side}",
        value=(
            f"Buy {plan.contracts} at **{number(entry)}¢** · {money(plan.all_in_usd)} all-in "
            f"({money(plan.entry_fee_usd)} entry fee, {tier})\n"
            f"Sell all at **{number(plan.target_cents)}¢** → {money(plan.target_pnl.net, signed=True)} net\n"
            f"Target range {number(entry + 16)}–{number(entry + 19)}¢ → "
            f"{money(plan.targets[16].net, signed=True)} to {money(plan.targets[19].net, signed=True)} net\n"
            f"Settlement EV {money(plan.settlement_ev_usd, signed=True)} assuming the anchor bid implies "
            f"a {plan.anchor_probability:.1%} settlement chance. Net if sold at the anchor bid "
            f"{money(plan.convergence_pnl.net, signed=True)} after both fees."
        ),
        inline=False,
    )
    embed.add_field(
        name="Split exit",
        value=(
            f"Sell {half} at {number(entry + 17)}¢ and hold {half} to settlement. "
            f"Total net on win {money(plan.hybrid_win.net, signed=True)} · loss {money(plan.hybrid_loss.net, signed=True)}"
        ),
        inline=False,
    )
    tolerance = strategy.anchor_max_pct / 100
    low, high = anchor.strike * (1 - tolerance), anchor.strike * (1 + tolerance)
    anchor_band = (f"{money(low)} ≤ spot < {money(anchor.strike)}" if signal.side == "Down"
                   else f"{money(anchor.strike)} < spot ≤ {money(high)}")
    late_stop = invalidation_price(entry, 240, market.book.spread)
    embed.add_field(
        name="Invalidation",
        value=(
            f"Time/spread-adjusted stop at signal time **{number(plan.stop_cents)}¢** → "
            f"{money(plan.stop_pnl.net, signed=True)} net if filled.\n"
            f"With the same spread the stop tightens to {number(late_stop)}¢ at 04:00.\n"
            f"Anchor confirmation requires {anchor.coin} {anchor_band}. "
            f"Unfilled stop can lose the full {money(plan.all_in_usd)}."
        ),
        inline=False,
    )
    prefix = f"{ALERT_PREFIX}{alert_id} · " if alert_id is not None else ""
    embed.set_footer(text=prefix + "Coinbase spot proxy · quotes at signal time")
    return embed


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
        raw_id = footer.split(" · ", 1)[0].removeprefix(ALERT_PREFIX)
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
        self.scanner = MarketScanner(config.kalshi_base_url, settings=lambda: self.strategy)
        self.tree = OwnerTree(self)
        register_commands(self)
        self.lotto = LottoDelivery(self)
        if self.lotto.channel_id:
            self.lotto.register_command()
        self.workers: list[asyncio.Task] = []
        self.updated = asyncio.Event()
        self.started = datetime.now(UTC)
        self.delivery_status = "Waiting for a qualifying window"
        self.clocks: dict[int, tuple[discord.Message, discord.Embed, datetime]] = {}

    async def setup_hook(self):
        await self.db.open()
        self.strategy = self.config.strategy.with_saved_settings(await self.db.get_config())
        await self.db.observe_signal(None)
        self.add_view(AlertActions(self))
        await self.tree.sync()
        for worker in (self.scan_forever, self.deliver_forever, self.refresh_clocks):
            self.workers.append(asyncio.create_task(worker(), name=worker.__name__))
        if self.lotto.channel_id:
            for coin in COINS:
                self.workers.append(asyncio.create_task(self.lotto.run(coin), name=f"lotto-{coin}"))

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

    async def observe_snapshot(self, snapshot: Snapshot):
        check = assess(snapshot, self.strategy, self.config.gold, datetime.now(UTC))
        if check.evaluation.coherent:
            window = int(snapshot.markets["BTC"].close_time.timestamp())
            signal = check.evaluation.signal if check.plan else None
            await self.db.observe_signal(window, signal.target.coin if signal else None, signal.side if signal else None)
        else:
            await self.db.observe_signal(None)
        self.updated.set()

    async def scan_forever(self):
        while True:
            try:
                await self.scanner.run(self.observe_snapshot, on_poll=self.lotto.notify if self.lotto.channel_id else None)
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

    async def deliver_forever(self):
        delay = 2
        while True:
            await self.updated.wait()
            self.updated.clear()
            await self.wait_until_ready()
            try:
                await self.send_if_qualified()
                delay = 2
            except Exception as error:
                self.delivery_status = f"Delivery issue ({type(error).__name__}); see service log"
                LOG.exception("Alert delivery failed")
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    async def send_if_qualified(self):
        strategy = self.strategy
        if not strategy.alerts_enabled:
            return
        snapshot = self.scanner.snapshot()
        now = datetime.now(UTC)
        check = assess(snapshot, strategy, self.config.gold, now)
        signal, plan = check.evaluation.signal, check.plan
        if signal is None or plan is None:
            return
        target = signal.target
        alert_id = await self.db.reserve_alert(
            target.coin, int(target.close_time.timestamp()), signal.side, target.ticker, plan.contracts, signal.entry_cents,
        )
        if alert_id is None:
            return
        # A database lock may have delayed the reservation. Re-check the newest
        # synchronized quotes, settings and time window before announcing.
        current = self.scanner.snapshot()
        now = datetime.now(UTC)
        current_check = assess(current, self.strategy, self.config.gold, now)
        latest, latest_plan = current_check.evaluation.signal, current_check.plan
        if strategy is not self.strategy or latest is None or latest_plan is None or (
            latest.target.ticker, latest.side, latest.entry_cents, latest_plan.contracts
        ) != (target.ticker, signal.side, signal.entry_cents, plan.contracts):
            await self.db.release_alert(alert_id)
            return
        embed = make_alert(current, latest, latest_plan, strategy, self.config.gold, alert_id, now)
        # Discord may wait for a rate-limit bucket or retry a server error.
        # Bound that wait by the lifetime of the data and the execution window.
        seconds_left = (latest.valid_until - datetime.now(UTC)).total_seconds()

        def still_qualifies():
            if self.strategy is not strategy:
                return False
            checked_at = datetime.now(UTC)
            if checked_at >= latest.valid_until:
                return False
            checked = assess(self.scanner.snapshot(), strategy, self.config.gold, checked_at)
            live = checked.evaluation.signal
            return bool(live and live.target.ticker == latest.target.ticker and live.arm == latest.arm
                        and live.side == latest.side and checked.plan == latest_plan)

        sending_view = AlertActions(self)
        try:
            message = await post_alert(
                self, self.config.channel_id, self.config.user_id, embed=embed, view=sending_view,
                seconds_left=seconds_left, qualifies=still_qualifies, nonce=f"crypto15-{alert_id}",
                release=lambda: self.db.release_alert(alert_id),
            )
        finally:
            # Future interactions go to the global persistent handler.
            sending_view.stop()
        if message is None:
            return
        self.clocks[message.id] = (message, embed, target.close_time)
        await self.db.mark_sent(alert_id, message.id)
        self.delivery_status = f"Alert #{alert_id} delivered {discord.utils.format_dt(now, 'R')}"

    async def refresh_clocks(self):
        await self.wait_until_ready()
        channel = self.get_partial_messageable(self.config.channel_id)
        try:
            active = await self.db.persistent_alerts(closing_after=int(time.time()))
            for row in active:
                try:
                    message = await channel.fetch_message(row["message_id"])
                    if message.embeds:
                        close_time = datetime.fromtimestamp(row["window_close"], UTC)
                        self.clocks[message.id] = (message, message.embeds[0], close_time)
                except discord.HTTPException as error:
                    LOG.warning("Could not resume clock for alert #%s: %s", row["id"], error)
        except Exception:
            LOG.exception("Could not load previous alert clocks")
        while True:
            await asyncio.sleep(10)
            for message_id, (message, embed, close_time) in list(self.clocks.items()):
                now = datetime.now(UTC)
                embed.set_field_at(0, name="Window clock", value=timer_text(close_time, now), inline=False)
                try:
                    await message.edit(embed=embed)
                except (discord.NotFound, discord.Forbidden):
                    self.clocks.pop(message_id, None)
                except (discord.HTTPException, OSError) as error:
                    LOG.warning("Clock update for message %s failed: %s", message_id, error)
                if close_time <= now:
                    self.clocks.pop(message_id, None)

    async def scan_embed(self):
        now = datetime.now(UTC)
        snap = self.scanner.snapshot()
        strategy = self.strategy
        check = assess(snap, strategy, self.config.gold, now)
        signal, plan = check.evaluation.signal, check.plan
        if signal and plan:
            reserved_key = (signal.target.coin, int(signal.target.close_time.timestamp()), signal.side)
            available = await self.db.alert_allowed(*reserved_key)
            now = datetime.now(UTC)
            snap, strategy = self.scanner.snapshot(), self.strategy
            check = assess(snap, strategy, self.config.gold, now)
            signal, plan = check.evaluation.signal, check.plan
        if signal and plan:
            same_window = reserved_key == (signal.target.coin, int(signal.target.close_time.timestamp()), signal.side)
            embed = make_alert(snap, signal, plan, strategy, self.config.gold, None, now)
            qualified = same_window and available
            embed.title = f"15-minute scan · {'TRADE' if qualified else 'NO TRADE'} · {signal.target.coin} {signal.side}"
            if not same_window:
                embed.description += "\nSetup changed during the cooldown check. Run /scan for the new setup."
            elif not available:
                embed.description += "\nWindow cooldown applies to this side."
            if not strategy.alerts_enabled:
                embed.description += "\nAutomatic alerts are paused."
            return embed
        reasons = list(check.reasons)
        if not strategy.alerts_enabled:
            reasons.append("Automatic alerts are paused.")
        embed = discord.Embed(
            title="15-minute scan · NO TRADE",
            description="\n".join(reasons)[:3800] or "Waiting for both markets and spot ticks.",
            color=discord.Color.dark_grey(),
            timestamp=now,
        )
        for coin in COINS:
            detail = market_text(snap, coin, now, strategy)
            market = snap.markets.get(coin)
            if market:
                detail += f"\nTheta · {theta_text(market.close_time, now, strategy)}"
            detail += f"\n{arms_text(snap, coin)}\n5s velocity · {velocity_text(completed_samples(snap, coin, now))}"
            embed.add_field(name=coin, value=detail, inline=False)
        embed.set_footer(text="Coinbase spot proxy · Yes/No prices are bid/ask in cents")
        return embed


def register_commands(bot: ScannerBot) -> None:
    @bot.tree.command(description="Inspect current BTC and ETH markets and the divergence gates.")
    async def scan(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await bot.scan_embed(), ephemeral=True)

    @bot.tree.command(description="Show market feed health, alert delivery and active fee assumptions.")
    async def status(interaction: discord.Interaction):
        snap = bot.scanner.snapshot()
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
            state = [arms_text(snap, coin), f"5s velocity · {velocity_text(completed_samples(snap, coin, now))}"]
            market = snap.markets.get(coin)
            if market:
                state.append(f"Theta · {theta_text(market.close_time, now, strategy)}")
            embed.add_field(name=coin, value="\n".join(state), inline=False)
        check = assess(snap, strategy, bot.config.gold, now)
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
        embed.add_field(name=f"Alerts {mode}", value=bot.delivery_status, inline=False)
        if bot.lotto.channel_id:
            lotto_status = f"<#{bot.lotto.channel_id}>\n" + "\n".join(f"{coin} · {bot.lotto.status[coin]}" for coin in COINS)
        else:
            lotto_status = "Disabled · set a dedicated lotto channel ID to enable."
        embed.add_field(name="Lotto alerts", value=lotto_status, inline=False)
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
        min_divergence_cents="Minimum same-side gap when arming the initial divergence",
        entry_min_cents="Lower bound of the near-ATM executable trigger (42–52¢)",
        entry_max_cents="Upper bound of the near-ATM executable trigger (42–52¢)",
        max_risk_usd="Maximum modeled entry cost including fees",
        alerts_enabled="Enable or pause automatic Discord pings",
    )
    async def config(
        interaction: discord.Interaction, min_divergence_cents: int | None = None, max_risk_usd: float | None = None,
        entry_min_cents: int | None = None, entry_max_cents: int | None = None, alerts_enabled: bool | None = None,
    ):
        await interaction.response.defer(ephemeral=True, thinking=True)
        changes = {
            "min_divergence_cents": min_divergence_cents, "max_risk_usd": max_risk_usd,
            "entry_min_cents": entry_min_cents, "entry_max_cents": entry_max_cents, "alerts_enabled": alerts_enabled,
        }
        changes = {name: value for name, value in changes.items() if value is not None}
        async with bot.settings_lock:
            settings = bot.strategy
            if changes:
                settings = settings.with_updates(changes)
                values = settings.as_strings()
                await bot.db.set_config({name: values[name] for name in changes})
                bot.strategy = settings
                bot.updated.set()
        embed = discord.Embed(title="Live configuration saved" if changes else "Live configuration")
        embed.description = "\n".join(f"`{name}`  {value}" for name, value in settings.as_strings().items())
        embed.add_field(
            name="Watch and trigger",
            value=f"Arm at {settings.arm_min_cents}–{settings.arm_max_cents}¢, then wait for a retrace to "
                  f"{settings.entry_min_cents}–{settings.entry_max_cents}¢ with three directional 5s samples.",
            inline=False,
        )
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
