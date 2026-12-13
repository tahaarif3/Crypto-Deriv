"""Evaluate the independent late-window BTC/ETH strike-flip setup."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import discord

from alerts import money, number, post_alert, timer_text
from fees import LottoPlan, lotto_plan
from market import (
    COINS,
    MAX_BOOK_AGE_SECONDS,
    MAX_SPOT_AGE_SECONDS,
    SAMPLE_SECONDS,
    Market,
    Snapshot,
    Spot,
    completed_samples,
    distance_pct,
)

MIN_SECONDS = 45
MAX_SECONDS = 150
MIN_ASK_CENTS = 10
MAX_ASK_CENTS = 20
MIN_DISTANCE_PCT = Decimal("0.03")
MAX_DISTANCE_PCT = Decimal("0.06")


@dataclass(frozen=True)
class LottoSignal:
    target: Market
    anchor: Market
    side: str
    ask_cents: Decimal
    spread_cents: Decimal
    ask_depth: Decimal
    distance_pct: Decimal
    samples: tuple[Spot, ...]
    speed_pct_per_second: Decimal
    seconds_to_strike: Decimal
    anchor_confirmation: str
    valid_until: datetime


@dataclass(frozen=True)
class LottoEvaluation:
    signals: tuple[LottoSignal, ...]
    reasons: dict[str, str]
    coherent: bool = True


def _pair_problem(snapshot: Snapshot, now: datetime) -> str | None:
    if snapshot.errors:
        return " ".join(snapshot.errors.values())
    if snapshot.polled_at is None or not 0 <= (now - snapshot.polled_at).total_seconds() <= MAX_BOOK_AGE_SECONDS:
        return "Waiting for a fresh Kalshi polling round."
    for coin in COINS:
        market = snapshot.markets.get(coin)
        if market is None or not market.open_time <= now < market.close_time:
            return f"Waiting for an active {coin} contract."
        spot = snapshot.spots.get(coin)
        if spot is None or not 0 <= (now - spot.time).total_seconds() <= MAX_SPOT_AGE_SECONDS:
            return f"Waiting for a fresh {coin} spot tick."
    btc, eth = (snapshot.markets[coin] for coin in COINS)
    if (btc.open_time, btc.close_time) != (eth.open_time, eth.close_time):
        return "BTC and ETH belong to different contract windows."
    return None


def _four_closes(snapshot: Snapshot, market: Market, now: datetime) -> tuple[Spot, ...]:
    bars = completed_samples(snapshot, market.coin, now, count=4)
    if not bars or bars[0].time < market.open_time or bars[-1].time > snapshot.spots[market.coin].time:
        return ()
    return bars


def _advancing(bars: tuple[Spot, ...], sign: int) -> bool:
    return all(sign * (later.price - earlier.price) > 0 for earlier, later in pairwise(bars))


def _pace_and_eta(bars: tuple[Spot, ...], live: Spot, strike: Decimal) -> tuple[Decimal, Decimal]:
    elapsed = Decimal(str((bars[-1].time - bars[0].time).total_seconds()))
    moved = abs(bars[-1].price - bars[0].price)
    return moved / elapsed, abs(live.price - strike) * elapsed / moved


def _anchor_lead(market: Market, bars: tuple[Spot, ...], live: Spot, sign: int) -> str | None:
    """Require a witnessed crossing that still holds or a directional break underway."""
    if not bars:
        return None
    offsets = [sign * (tick.price - market.strike) for tick in (*bars, live)]
    if offsets[-1] > 0 and any(value <= 0 for value in offsets[:-1]):
        return f"{market.coin} crossed its strike and is holding the confirming side."
    last_step = offsets[-2] - offsets[-3]
    live_step = offsets[-1] - offsets[-2]
    if live_step < 0:
        return None
    if offsets[-1] > 0 and offsets[-1] > offsets[0] and max(last_step, live_step) > 0:
        return f"{market.coin} is beyond its strike and advancing in the same direction."
    if offsets[-1] <= 0 and _advancing(bars, sign):
        _, eta = _pace_and_eta(bars, live, market.strike)
        if eta <= SAMPLE_SECONDS:
            return f"{market.coin} is approaching its strike within one 5s bar at its observed speed."
    return None


def _candidate(snapshot: Snapshot, coin: str, other: str, now: datetime) -> LottoSignal | str:
    target, anchor = snapshot.markets[coin], snapshot.markets[other]
    remaining = Decimal(str((target.close_time - now).total_seconds()))
    if not MIN_SECONDS <= remaining <= MAX_SECONDS:
        return "Outside the 0:45–2:30 entry window."
    spot = snapshot.spots[coin]
    delta = distance_pct(target, spot)
    if not MIN_DISTANCE_PCT <= abs(delta) <= MAX_DISTANCE_PCT:
        return f"Spot distance {delta:+.4f}% is outside the 0.03–0.06% band."
    sign = 1 if delta < 0 else -1
    side = "Up" if sign == 1 else "Down"
    book = target.book
    if book.spread is None or not 0 <= book.spread <= 2:
        return "Target needs a two-sided book with a spread from 0¢ to 2¢."
    ask = book.yes_ask if side == "Up" else book.no_ask
    if not MIN_ASK_CENTS <= ask <= MAX_ASK_CENTS:
        return f"The out-of-the-money {side} ask {ask:g}¢ is outside 10–20¢."
    bars = _four_closes(snapshot, target, now)
    if not bars or not _advancing(bars, sign) or sign * (spot.price - bars[-1].price) < 0:
        return "Waiting for three consecutive 5s moves toward strike that still hold on the latest tick."
    speed, eta = _pace_and_eta(bars, spot, target.strike)
    if eta > remaining:
        return f"Observed speed implies {eta:.1f}s to strike with {remaining:.1f}s remaining."
    anchor_bars = _four_closes(snapshot, anchor, now)
    confirmation = _anchor_lead(anchor, anchor_bars, snapshot.spots[other], sign)
    if not confirmation:
        return f"Waiting for {other} to lead the {side} break at its own strike."
    next_bar = (int(now.timestamp()) // SAMPLE_SECONDS + 1) * SAMPLE_SECONDS
    valid_until = min(
        datetime.fromtimestamp(next_bar, UTC),
        snapshot.polled_at + timedelta(seconds=MAX_BOOK_AGE_SECONDS),
        *(snapshot.spots[c].time + timedelta(seconds=MAX_SPOT_AGE_SECONDS) for c in COINS),
        target.close_time - timedelta(seconds=float(max(MIN_SECONDS, eta))),
    )
    # The executable ask rests on the opposite outcome's best bid.
    depth = book.no_depth if side == "Up" else book.yes_depth
    return LottoSignal(target, anchor, side, ask, book.spread, depth, delta, bars,
                       speed * 100 / target.strike, eta, confirmation, valid_until)


def evaluate_lotto(snapshot: Snapshot, now: datetime | None = None) -> LottoEvaluation:
    """Check both potential targets on the same snapshot, independent of fade arming."""
    now = now or datetime.now(UTC)
    issue = _pair_problem(snapshot, now)
    if issue:
        return LottoEvaluation((), dict.fromkeys(COINS, issue), coherent=False)
    signals, reasons = [], {}
    for coin, other in (("BTC", "ETH"), ("ETH", "BTC")):
        result = _candidate(snapshot, coin, other, now)
        if isinstance(result, LottoSignal):
            signals.append(result)
            reasons[coin] = result.anchor_confirmation
        else:
            reasons[coin] = result
    return LottoEvaluation(tuple(signals), reasons)


LOG = logging.getLogger("crypto_scanner.lotto")


@dataclass(frozen=True)
class Opportunity:
    signal: LottoSignal
    plan: LottoPlan


def assess_lotto(snapshot: Snapshot, gold: bool, now: datetime) -> tuple[dict[str, Opportunity], dict[str, str]]:
    evaluation = evaluate_lotto(snapshot, now)
    reasons = dict(evaluation.reasons)
    entries = {}
    for signal in evaluation.signals:
        coin = signal.target.coin
        available = int(signal.ask_depth)
        if available < 1:
            reasons[coin] = "Less than one full contract is available at the qualifying ask."
            continue
        plan = lotto_plan(signal.ask_cents, gold, max_contracts=available)
        entries[coin] = Opportunity(signal, plan)
    return entries, reasons


def signed_dollars(value: Decimal) -> str:
    return f"{'−' if value < 0 else '+'}${number(abs(value))}"


def market_detail(snapshot: Snapshot, market: Market) -> str:
    book = market.book
    spot = snapshot.spots[market.coin]
    delta = spot.price - market.strike
    return (
        f"`{market.ticker}`\nSpot ${number(spot.price)} · strike ${number(market.strike)} · "
        f"{signed_dollars(delta)} ({distance_pct(market, spot):+.6f}%)\n"
        f"Yes bid {number(book.yes_bid)}¢ × {number(book.yes_depth)} · "
        f"ask {number(book.yes_ask)}¢ × {number(book.no_depth)}\n"
        f"No bid {number(book.no_bid)}¢ × {number(book.no_depth)} · "
        f"ask {number(book.no_ask)}¢ × {number(book.yes_depth)} · spread {number(book.spread)}¢"
    )


def lotto_embed(snapshot: Snapshot, opportunity: Opportunity, gold: bool, now: datetime) -> discord.Embed:
    signal, plan = opportunity.signal, opportunity.plan
    target, anchor = signal.target, signal.anchor
    outcome = "Yes" if signal.side == "Up" else "No"
    embed = discord.Embed(
        title=f"[LOTTO] {target.coin} {outcome} Strike Pin Breakout · {number(signal.ask_cents)}¢",
        color=discord.Color.gold(), timestamp=now,
    )
    embed.add_field(name="Window clock", value=timer_text(target.close_time, now), inline=False)
    for label, market in (("Target", target), ("Anchor", anchor)):
        embed.add_field(name=f"{label} · {market.coin}", value=market_detail(snapshot, market), inline=False)
    prices = " → ".join(f"${number(tick.price)}" for tick in signal.samples)
    embed.add_field(
        name="Strike approach",
        value=f"Four completed 5s closes · {prices}\n"
              f"{signal.speed_pct_per_second:.6f}%/s toward strike · {signal.seconds_to_strike:.1f}s to strike "
              f"at that pace. {signal.anchor_confirmation}",
        inline=False,
    )
    embed.add_field(
        name=f"Hypothetical entry · {outcome} ask",
        value=f"{plan.contracts} {'contract' if plan.contracts == 1 else 'contracts'} × "
              f"{number(plan.entry_cents)}¢ = {money(plan.principal_usd)} premium "
              f"+ {money(plan.entry_fee_usd)} estimated {'Gold' if gold else 'standard'} fees.\n"
              f"**No Stop-Loss. Maximum loss {money(plan.all_in_usd)}** (all-in risk cap $2.40).",
        inline=False,
    )
    embed.add_field(
        name="Primary plan · hold to settlement",
        value=f"At $1.00 · {money(plan.gross_payout_usd)} payout ({plan.gross_payout_multiple:.2f}× premium) · "
              f"**{money(plan.win.net, signed=True)} net** ({plan.net_roi_pct:+.1f}% on all-in cost).\n"
              f"At $0.00 · **{money(plan.loss.net, signed=True)} net**.",
        inline=False,
    )
    split_name = "Optional half exit · 50–55¢"
    if plan.split_exits:
        example = plan.split_exits[50]
        if not example.unrecovered_usd:
            split_name = "Optional free-roll · 50–55¢"
        elif not plan.split_exits[55].unrecovered_usd:
            split_name = "Optional half exit · free-roll at 55¢"
        lines = [f"If spot crosses early, sell {example.sold} and hold {example.held}."]
        for price, split in plan.split_exits.items():
            coverage = f"{money(split.unrecovered_usd)} unrecovered" if split.unrecovered_usd else "covers all-in cost"
            lines.append(f"At {price}¢ · {money(split.cash_recovered_usd)} recovered after sale fee ({coverage}) · "
                         f"net on win {money(split.win.net, signed=True)}, loss {money(split.loss.net, signed=True)}")
        split_text = "\n".join(lines)
    else:
        split_text = "One whole contract fits at the displayed ask. A half exit requires at least two."
    embed.add_field(name=split_name, value=split_text, inline=False)
    embed.set_footer(text="Coinbase spot proxy · quotes and countdown at signal time")
    return embed


class LottoDelivery:
    name = "lotto"

    def __init__(self, client):
        self.client = client
        self.events = {coin: asyncio.Event() for coin in COINS}
        self.status = dict.fromkeys(COINS, "watching")

    @property
    def channel_id(self) -> int | None:
        config = self.client.config
        channel = config.lotto_channel_id
        return channel if type(channel) is int and 0 < channel < 2**64 and channel != config.channel_id else None

    def workers(self):
        return (self.run(coin) for coin in COINS) if self.channel_id else ()

    def on_poll(self, snap: Snapshot, now: datetime):
        if self.channel_id:
            for event in self.events.values():
                event.set()

    def quote(self, coin, now):
        snap = self.client.scanner.snapshot()
        entries, _ = assess_lotto(snap, self.client.config.gold, now)
        return snap, entries.get(coin)

    async def run(self, coin: str):
        delay = 2
        event = self.events[coin]
        while True:
            await event.wait()
            event.clear()
            await self.client.wait_until_ready()
            try:
                await self.send(coin)
                delay = 2
            except Exception as exc:
                LOG.exception("Lotto delivery failed for %s", coin)
                self.status[coin] = f"delivery issue ({type(exc).__name__})"
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    async def send(self, coin: str):
        channel = self.channel_id
        if channel is None:
            return
        _, candidate = self.quote(coin, datetime.now(UTC))
        if candidate is None:
            return
        ticker, side = candidate.signal.target.ticker, candidate.signal.side
        db = self.client.db
        alert_id = await db.reserve_lotto_alert(ticker, side)
        if alert_id is None:
            return
        now = datetime.now(UTC)
        try:
            snapshot, latest = self.quote(coin, now)
            if latest is None or latest.signal.target.ticker != ticker or latest.signal.side != side or self.channel_id != channel:
                await db.release_lotto_alert(alert_id)
                return
            embed = lotto_embed(snapshot, latest, self.client.config.gold, now)
        except BaseException:
            await db.release_lotto_alert(alert_id)
            raise

        def still_qualifies():
            checked_at = datetime.now(UTC)
            if self.channel_id != channel or checked_at >= latest.signal.valid_until:
                return False
            _, live = self.quote(coin, checked_at)
            return bool(live and live.signal.target.ticker == ticker and live.signal.side == side
                        and live.plan == latest.plan)

        async def mark_ambiguous():
            await db.mark_lotto_ambiguous(alert_id)
            self.status[coin] = f"{ticker} {side} delivery unconfirmed"

        message = await post_alert(
            self.client, channel, self.client.config.user_id, embed=embed, nonce=f"lotto15-{alert_id}",
            seconds_left=(latest.signal.valid_until - datetime.now(UTC)).total_seconds(), qualifies=still_qualifies,
            release=lambda: db.release_lotto_alert(alert_id),
            mark_ambiguous=mark_ambiguous,
        )
        if message is not None:
            await db.mark_lotto_sent(alert_id, message.id)
            self.status[coin] = f"{ticker} {side} delivered {discord.utils.format_dt(now, 'R')}"

    def register_command(self):
        @self.client.tree.command(name="lotto", description="Preview late-window strike breakout signals in the lotto channel.")
        async def lotto(interaction: discord.Interaction):
            if self.channel_id is None or interaction.channel_id != self.channel_id:
                await interaction.response.send_message("Open the configured lotto channel to use /lotto.", ephemeral=True)
                return
            now = datetime.now(UTC)
            snap = self.client.scanner.snapshot()
            entries, reasons = assess_lotto(snap, self.client.config.gold, now)
            embeds = [lotto_embed(snap, item, self.client.config.gold, now) for item in entries.values()]
            if embeds:
                text = "Private lotto preview. This check sends no ping."
            else:
                text = "No qualifying lotto signal. No ping.\n" + "\n".join(f"**{c}** · {reasons[c]}" for c in COINS)
            await interaction.response.send_message(text[:2000], embeds=embeds, ephemeral=True)
