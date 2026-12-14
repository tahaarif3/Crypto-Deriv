"""Two-stage divergence fade, from tick-level arming to Discord alerts."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import discord

from alerts import money, number, post_alert, timer_text
from config import Strategy
from fees import Plan, execution_plan, invalidation_price
from market import (
    COINS, ET, MAX_BOOK_AGE_SECONDS, MAX_SPOT_AGE_SECONDS, SAMPLE_SECONDS,
    Market, Snapshot, Spot, bucket, completed_samples, distance_pct, fresh,
)

LOG = logging.getLogger(__name__)
ALERT_PREFIX = "Alert #"


@dataclass(frozen=True)
class Arm:
    coin: str
    ticker: str
    anchor_ticker: str
    side: str
    time: datetime
    close_time: datetime
    price_cents: Decimal
    gap_cents: Decimal
    spot_price: Decimal
    target_delta: Decimal
    anchor_delta: Decimal


@dataclass(frozen=True)
class FadeSnapshot(Snapshot):
    arms: Mapping[tuple[str, str], Arm] = field(default_factory=dict)


@dataclass(frozen=True)
class Signal:
    target: Market
    anchor: Market
    side: str
    entry_cents: Decimal
    gap_cents: Decimal
    arm: Arm
    samples: tuple[Spot, ...]
    bid_depth: Decimal
    valid_until: datetime


@dataclass(frozen=True)
class Evaluation:
    signal: Signal | None
    reasons: tuple[str, ...]
    coherent: bool = True


def _passive(market: Market, side: str) -> Decimal:
    bid = market.book.bid(side)
    spread = market.book.spread
    assert bid is not None and spread is not None
    return bid + 1 if 2 <= spread <= 3 else bid


def _feed_issues(snapshot: FadeSnapshot, now: datetime) -> list[str]:
    issues = list(snapshot.errors.values())
    if snapshot.polled_at is None or not fresh(snapshot.polled_at, now, MAX_BOOK_AGE_SECONDS):
        issues.append("Waiting for fresh Kalshi books.")
    for coin in COINS:
        market, spot = snapshot.markets.get(coin), snapshot.spots.get(coin)
        if market is None:
            if coin not in snapshot.errors:
                issues.append(f"Waiting for an active {coin} market.")
        elif not market.open_time <= now < market.close_time:
            issues.append(f"{coin} contract is outside its trading hours.")
        elif market.book.spread is None or market.book.spread <= 0:
            issues.append(f"{coin} has an empty side, locked or crossed book.")
        if spot is None or not fresh(spot.time, now, MAX_SPOT_AGE_SECONDS):
            issues.append(f"Waiting for a fresh {coin} Coinbase tick.")
    if not issues:
        btc, eth = (snapshot.markets[coin] for coin in COINS)
        if (btc.open_time, btc.close_time) != (eth.open_time, eth.close_time):
            issues.append("BTC and ETH belong to different contract windows.")
    return issues


def _volume_issues(snapshot: FadeSnapshot, settings: Strategy) -> list[str]:
    issues = []
    for coin, minimum in (("BTC", settings.min_btc_volume), ("ETH", settings.min_eth_volume)):
        volume = snapshot.markets[coin].volume
        if volume < minimum:
            issues.append(f"{coin} volume {volume:g} is below {minimum:,}.")
    return issues


def _macro(snapshot: FadeSnapshot, settings: Strategy) -> bool:
    deltas = [distance_pct(snapshot.markets[c], snapshot.spots[c]) for c in COINS]
    return min(deltas) > settings.macro_breakout_pct or max(deltas) < -settings.macro_breakout_pct


def _anchor_upper_pct(side: str, settings: Strategy) -> Decimal:
    if side == "Up" and settings.expanded_buys:
        return settings.anchor_max_pct * Decimal("1.2")
    return settings.anchor_max_pct


def _in_anchor_band(side: str, delta: Decimal, settings: Strategy) -> bool:
    return -settings.anchor_max_pct <= delta <= _anchor_upper_pct(side, settings)


def _eligible_arm(arm: Arm, settings: Strategy) -> bool:
    extension = settings.eth_overextended_pct if arm.coin == "ETH" else settings.btc_overextended_pct
    minimum_gap = settings.min_divergence_cents
    if arm.side == "Up" and settings.expanded_buys:
        minimum_gap = max(1, minimum_gap - 1)
        if arm.coin == "BTC":
            extension *= Decimal("0.8")
    anchor_bid = arm.price_cents + arm.gap_cents
    return (abs(arm.target_delta) >= extension and _in_anchor_band(arm.side, arm.anchor_delta, settings)
            and settings.arm_min_cents <= arm.price_cents <= settings.arm_max_cents
            and arm.gap_cents >= minimum_gap
            and settings.anchor_min_cents <= anchor_bid <= settings.anchor_max_cents)


def _still_otm(side: str, price: Decimal, strike: Decimal) -> bool:
    return price > strike if side == "Down" else price < strike


def advance_arms(snapshot: FadeSnapshot, settings: Strategy, now: datetime) -> dict[tuple[str, str], Arm]:
    """Apply one observed REST round. Each arm is evidence from its own ticker pair."""
    if _feed_issues(snapshot, now) or _volume_issues(snapshot, settings) or _macro(snapshot, settings):
        return {}
    result = {}
    for coin, other in (("ETH", "BTC"), ("BTC", "ETH")):
        target, anchor = snapshot.markets[coin], snapshot.markets[other]
        spot = snapshot.spots[coin]
        target_delta = distance_pct(target, spot)
        anchor_delta = distance_pct(anchor, snapshot.spots[other])
        side = "Down" if target_delta > 0 else "Up"
        if target_delta == 0 or not _in_anchor_band(side, anchor_delta, settings):
            continue
        if (target.close_time - now).total_seconds() < max(240, settings.min_remaining_seconds):
            continue
        key = (target.ticker, side)
        old = snapshot.arms.get(key)
        if (old and old.anchor_ticker == anchor.ticker and old.close_time == target.close_time
                and _eligible_arm(old, settings)):
            result[key] = old
        # A cheap quote observes the divergence. The tighter spread applies at entry.
        if target.book.spread > 3:
            continue
        observed = _passive(target, side)
        gap = anchor.book.bid(side) - observed
        candidate = Arm(coin, target.ticker, anchor.ticker, side, now, target.close_time, observed, gap,
                        spot.price, target_delta, anchor_delta)
        if _eligible_arm(candidate, settings) and (key not in result or abs(target_delta) > abs(old.target_delta)):
            result[key] = candidate
    return result


def theta_rejection(remaining: float, entry: Decimal, settings: Strategy) -> str | None:
    """Hard clock/price limits use continuous seconds and the intended passive price."""
    if remaining < 240:
        return "All entries are disabled under 4:00 remaining."
    if remaining < settings.min_remaining_seconds or remaining > min(810, settings.max_remaining_seconds):
        return "Outside the configured entry window (first 90 seconds excluded)."
    if remaining < 390 and entry < 35:
        return "Under 6:30, the out-of-the-money entry must be at least 35¢."
    if 390 <= remaining <= 600 and entry < 35:
        return "From 6:30 through 10:00 remaining, entry must be at least 35¢."
    return None


def _weak(side: str, delta: Decimal, settings: Strategy) -> bool:
    return (delta < 0 if side == "Down" else delta > 0) and _in_anchor_band(side, delta, settings)


def _momentum_pattern(side: str, settings: Strategy) -> str:
    if side == "Down":
        return "two consecutive 5s declines"
    return "a 5s close above both prior closes" if settings.expanded_buys else "two consecutive 5s increases"


def _trigger(snapshot: FadeSnapshot, arm: Arm, target: Market, anchor: Market, settings: Strategy,
             now: datetime) -> Evaluation:
    side = arm.side
    prefix = f"{target.coin} {side} armed at {arm.price_cents:g}¢"
    entry = _passive(target, side)
    remaining = (target.close_time - now).total_seconds()
    why = theta_rejection(remaining, entry, settings)
    if why:
        return Evaluation(None, (f"{prefix}. {why}",))
    if arm.time >= snapshot.polled_at or not settings.entry_min_cents <= entry <= settings.entry_max_cents:
        zone = f"{settings.entry_min_cents}–{settings.entry_max_cents}¢"
        return Evaluation(None, (f"{prefix}. Waiting for a later {zone} passive entry (now {entry:g}¢).",))
    if target.book.spread > min(2, settings.max_spread_cents):
        return Evaluation(None, (f"{prefix}. {target.coin} spread {target.book.spread:g}¢ is too wide.",))
    spot = snapshot.spots[target.coin]
    closer = abs(spot.price - target.strike) < abs(arm.spot_price - target.strike)
    if not _still_otm(side, spot.price, target.strike) or not closer:
        return Evaluation(None, (f"{prefix}. Waiting for spot to retrace toward strike while still OTM.",))
    anchor_bid = anchor.book.bid(side)
    if not settings.anchor_min_cents <= anchor_bid <= settings.anchor_max_cents:
        return Evaluation(None, (f"{prefix}. {anchor.coin} {side} bid is outside its reference band.",))
    if not _weak(side, distance_pct(anchor, snapshot.spots[anchor.coin]), settings):
        return Evaluation(None, (f"{prefix}. Waiting for {anchor.coin} inside its confirming spot band.",))
    samples = completed_samples(snapshot, target.coin, now)
    anchors = completed_samples(snapshot, anchor.coin, now)
    if (len(samples) != 3 or len(anchors) != 3 or samples[-1].time <= arm.time
            or min(samples[0].time, anchors[0].time) < target.open_time):
        return Evaluation(None, (f"{prefix}. Waiting for three consecutive closed 5s samples and a post-arm move.",))
    if not all(_weak(side, distance_pct(anchor, tick), settings) for tick in anchors):
        return Evaluation(None, (f"{prefix}. {anchor.coin} did not confirm across all three 5s samples.",))
    first, second, third = (s.price for s in samples)
    if side == "Down":
        momentum = first > second > third and spot.price <= third
    elif settings.expanded_buys:
        momentum = third > max(first, second) and spot.price >= third
    else:
        momentum = first < second < third and spot.price >= third
    pattern = _momentum_pattern(side, settings)
    if not momentum:
        return Evaluation(None, (f"{prefix}. Waiting for {pattern} with the latest spot holding that move.",))
    depth = target.book.no_depth if side == "Down" else target.book.yes_depth
    gap = anchor_bid - entry
    next_bar = datetime.fromtimestamp((bucket(now) + 1) * SAMPLE_SECONDS, UTC)
    expires = min(next_bar, snapshot.polled_at + timedelta(seconds=MAX_BOOK_AGE_SECONDS),
                  *(tick.time + timedelta(seconds=MAX_SPOT_AGE_SECONDS) for tick in snapshot.spots.values()),
                  target.close_time - timedelta(seconds=max(240, settings.min_remaining_seconds)))
    signal = Signal(target, anchor, side, entry, gap, arm, samples, depth, expires)
    retrace = f"{arm.price_cents:g}¢ to {entry:g}¢"
    return Evaluation(signal, (f"{target.coin} {side} retraced from {retrace} with {pattern}.",))


def evaluate(snapshot: FadeSnapshot, settings: Strategy, now: datetime | None = None) -> Evaluation:
    """Read-only decision against the published arm and current feeds."""
    now = now or datetime.now(UTC)
    issues = _feed_issues(snapshot, now)
    if issues:
        return Evaluation(None, tuple(issues), coherent=False)
    issues = _volume_issues(snapshot, settings)
    if issues:
        return Evaluation(None, tuple(issues))
    if _macro(snapshot, settings):
        return Evaluation(None, ("Synchronized BTC/ETH move beyond the macro threshold.",))
    reasons = []
    for coin, other in (("ETH", "BTC"), ("BTC", "ETH")):
        target, anchor = snapshot.markets[coin], snapshot.markets[other]
        delta = distance_pct(target, snapshot.spots[coin])
        side = "Down" if delta > 0 else "Up"
        arm = snapshot.arms.get((target.ticker, side))
        if (arm and arm.coin == coin and arm.side == side and arm.ticker == target.ticker
                and arm.close_time == target.close_time and arm.anchor_ticker == anchor.ticker
                and target.open_time <= arm.time <= now and _eligible_arm(arm, settings)):
            decision = _trigger(snapshot, arm, target, anchor, settings, now)
            if decision.signal:
                return decision
            reasons.extend(decision.reasons)
        else:
            remaining = (target.close_time - now).total_seconds()
            clock = theta_rejection(remaining, _passive(target, side), settings)
            reasons.append(clock or f"{coin} waiting for a prior cheap divergence in this window.")
    return Evaluation(None, tuple(dict.fromkeys(reasons)))


@dataclass(frozen=True)
class Assessment:
    evaluation: Evaluation
    plan: Plan | None
    reasons: tuple[str, ...]


def assess(snapshot: FadeSnapshot, strategy: Strategy, gold: bool, now: datetime) -> Assessment:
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


def arms_text(snapshot: FadeSnapshot, coin: str) -> str:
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


def market_text(snapshot: FadeSnapshot, coin: str, now: datetime, strategy: Strategy) -> str:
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
            f"Velocity passed · {_momentum_pattern(signal.side, strategy)} · {velocity_text(signal.samples)} · "
            f"{anchor.coin} stayed "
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
    low = anchor.strike * (1 - strategy.anchor_max_pct / 100)
    high = anchor.strike * (1 + _anchor_upper_pct(signal.side, strategy) / 100)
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


class FadeTracker:
    """Observe every tick and poll even while Discord or the journal is busy."""

    def __init__(self, settings: Callable[[], Strategy] = Strategy):
        self.settings = settings
        self.arms: dict[tuple[str, str], Arm] = {}

    def snapshot(self, snap: Snapshot) -> FadeSnapshot:
        return FadeSnapshot(snap.markets, snap.spots, snap.errors, snap.polled_at, snap.samples, self.arms.copy())

    def reset(self):
        self.arms.clear()

    def on_poll(self, snap: Snapshot, now: datetime):
        self.arms = advance_arms(self.snapshot(snap), self.settings(), now)

    def on_tick(self, market: Market, previous: Spot | None, tick: Spot):
        if not self.arms:
            return
        delta = distance_pct(market, tick)
        settings = self.settings()
        for key, arm in tuple(self.arms.items()):
            if arm.coin == market.coin:
                invalid = not _still_otm(arm.side, tick.price, market.strike)
            else:
                was_confirming = previous and _weak(arm.side, distance_pct(market, previous), settings)
                invalid = not _in_anchor_band(arm.side, delta, settings) or (
                    was_confirming and not _weak(arm.side, delta, settings)
                )
            if invalid:
                del self.arms[key]


class FadeDelivery:
    name = "fade"

    def __init__(self, client, actions):
        self.client = client
        self.actions = actions
        self.tracker = FadeTracker(lambda: client.strategy)
        self.updated = asyncio.Event()
        self.status = "Waiting for a qualifying window"
        self.clocks: dict[int, tuple[discord.Message, discord.Embed, datetime]] = {}

    def snapshot(self):
        return self.tracker.snapshot(self.client.scanner.snapshot())

    def workers(self):
        return (self.deliver_forever(), self.refresh_clocks())

    def on_poll(self, snap: Snapshot, now: datetime):
        self.tracker.on_poll(snap, now)

    async def observe_snapshot(self, snap: Snapshot):
        snapshot = self.tracker.snapshot(snap)
        check = assess(snapshot, self.client.strategy, self.client.config.gold, datetime.now(UTC))
        if check.evaluation.coherent:
            window = int(snapshot.markets["BTC"].close_time.timestamp())
            signal = check.evaluation.signal if check.plan else None
            await self.client.db.observe_signal(window, signal.target.coin if signal else None, signal.side if signal else None)
        else:
            await self.client.db.observe_signal(None)
        self.updated.set()

    async def deliver_forever(self):
        delay = 2
        while True:
            await self.updated.wait()
            self.updated.clear()
            await self.client.wait_until_ready()
            try:
                await self.send_if_qualified()
                delay = 2
            except Exception as error:
                self.status = f"Delivery issue ({type(error).__name__}); see service log"
                LOG.exception("Alert delivery failed")
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    async def send_if_qualified(self):
        strategy = self.client.strategy
        if not strategy.alerts_enabled:
            return
        snapshot = self.snapshot()
        now = datetime.now(UTC)
        check = assess(snapshot, strategy, self.client.config.gold, now)
        signal, plan = check.evaluation.signal, check.plan
        if signal is None or plan is None:
            return
        target = signal.target
        alert_id = await self.client.db.reserve_alert(
            target.coin, int(target.close_time.timestamp()), signal.side, target.ticker, plan.contracts, signal.entry_cents,
        )
        if alert_id is None:
            return
        # A database lock may have delayed the reservation. Re-check the newest
        # synchronized quotes, settings and time window before announcing.
        current = self.snapshot()
        now = datetime.now(UTC)
        current_check = assess(current, self.client.strategy, self.client.config.gold, now)
        latest, latest_plan = current_check.evaluation.signal, current_check.plan
        if strategy is not self.client.strategy or latest is None or latest_plan is None or (
            latest.target.ticker, latest.side, latest.entry_cents, latest_plan.contracts
        ) != (target.ticker, signal.side, signal.entry_cents, plan.contracts):
            await self.client.db.release_alert(alert_id)
            return
        embed = make_alert(current, latest, latest_plan, strategy, self.client.config.gold, alert_id, now)
        # Discord may wait for a rate-limit bucket or retry a server error.
        # Bound that wait by the lifetime of the data and the execution window.
        seconds_left = (latest.valid_until - datetime.now(UTC)).total_seconds()

        def still_qualifies():
            if self.client.strategy is not strategy:
                return False
            checked_at = datetime.now(UTC)
            if checked_at >= latest.valid_until:
                return False
            checked = assess(self.snapshot(), strategy, self.client.config.gold, checked_at)
            live = checked.evaluation.signal
            return bool(live and live.target.ticker == latest.target.ticker and live.arm == latest.arm
                        and live.side == latest.side and checked.plan == latest_plan)

        sending_view = self.actions(self.client)
        try:
            message = await post_alert(
                self.client, self.client.config.channel_id, self.client.config.user_id, embed=embed, view=sending_view,
                seconds_left=seconds_left, qualifies=still_qualifies, nonce=f"crypto15-{alert_id}",
                release=lambda: self.client.db.release_alert(alert_id),
            )
        finally:
            # Future interactions go to the global persistent handler.
            sending_view.stop()
        if message is None:
            return
        self.clocks[message.id] = (message, embed, target.close_time)
        await self.client.db.mark_sent(alert_id, message.id)
        self.status = f"Alert #{alert_id} delivered {discord.utils.format_dt(now, 'R')}"

    async def refresh_clocks(self):
        await self.client.wait_until_ready()
        channel = self.client.get_partial_messageable(self.client.config.channel_id)
        try:
            active = await self.client.db.persistent_alerts(closing_after=int(time.time()))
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
        snap = self.snapshot()
        strategy = self.client.strategy
        check = assess(snap, strategy, self.client.config.gold, now)
        signal, plan = check.evaluation.signal, check.plan
        if signal and plan:
            reserved_key = (signal.target.coin, int(signal.target.close_time.timestamp()), signal.side)
            available = await self.client.db.alert_allowed(*reserved_key)
            now = datetime.now(UTC)
            snap, strategy = self.snapshot(), self.client.strategy
            check = assess(snap, strategy, self.client.config.gold, now)
            signal, plan = check.evaluation.signal, check.plan
        if signal and plan:
            same_window = reserved_key == (signal.target.coin, int(signal.target.close_time.timestamp()), signal.side)
            embed = make_alert(snap, signal, plan, strategy, self.client.config.gold, None, now)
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
