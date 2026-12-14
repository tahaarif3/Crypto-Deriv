"""Evaluate FLIP and SURGE for one binary market using only that asset's feeds."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from statistics import NormalDist

import discord

from alerts import money, number, timer_text
from fees import kalshi_taker_fee
from market import (
    MAX_BOOK_AGE_SECONDS, MAX_SPOT_AGE_SECONDS, SAMPLE_SECONDS, Snapshot, Spot, bucket, completed_samples,
)

CENT = Decimal("0.01")
MIN_LEVEL_USD = Decimal(250)
MAX_SPREAD = {"BTC": 2, "ETH": 2, "SOL": 3, "XRP": 3}
NORMAL = NormalDist()


@dataclass(frozen=True)
class Entry:
    price_cents: Decimal
    contracts: int
    all_in_usd: Decimal
    target_net_usd: Decimal
    stop_net_usd: Decimal


@dataclass(frozen=True)
class Signal:
    coin: str
    ticker: str
    side: str
    mode: str
    window_close: int
    valid_until: datetime
    spot: Decimal
    strike: Decimal
    bid_cents: Decimal
    ask_cents: Decimal
    spread_cents: Decimal
    bid_depth_usd: Decimal
    ask_depth_usd: Decimal
    range_60s: Decimal
    velocity_30s: Decimal
    velocity_pct: Decimal
    required_move: Decimal
    target_cents: Decimal
    stop_cents: Decimal
    risk_cap_usd: Decimal
    maker: Entry
    sweep: Entry | None
    split: bool

    @property
    def maker_cents(self) -> Decimal:
        return self.maker.price_cents

    @property
    def contracts(self) -> int:
        return self.maker.contracts


@dataclass(frozen=True)
class Assessment:
    signal: Signal | None
    reason: str


def rank_key(signal: Signal) -> tuple[Decimal, Decimal]:
    """Descending order gives tightest spread, then strongest side-aligned percentage move."""
    return -signal.spread_cents, signal.velocity_pct if signal.side == "Up" else -signal.velocity_pct


def _entry(price: Decimal, target: Decimal, stop: Decimal, cap: Decimal) -> Entry | None:
    unit_cost = price * CENT + kalshi_taker_fee(price)
    contracts = int(cap / unit_cost)
    target_net = contracts * (target * CENT - kalshi_taker_fee(target) - unit_cost)
    if contracts == 0 or target_net <= 0:
        return None
    stop_net = contracts * (stop * CENT - kalshi_taker_fee(stop) - unit_cost)
    return Entry(price, contracts, contracts * unit_cost, target_net, stop_net)


def _move_for_14_cents(samples: tuple[Spot, ...], now: datetime, maker: Decimal, remaining: float) -> Decimal:
    """Local binary-price sensitivity, not an estimate of fill or win probability.

    A normal terminal spot distribution with fixed scale changes binary price
    from p to q when its center shifts by sigma * (Phi^-1(q) - Phi^-1(p)).
    Estimate terminal sigma from the last minute of completed 5s moves and time
    left. Once the feed confirms a full minute of trade coverage, quiet buckets
    keep their last trade price for this estimate. Trigger bars require real trades.
    """
    end = bucket(now)
    start = end - 13
    by_bucket = {bucket(tick.time): tick.price for tick in samples if bucket(tick.time) < end}
    earlier = [index for index in by_bucket if index < start]
    previous = by_bucket[max(earlier)] if earlier else None
    prices = []
    for index in range(start, end):
        previous = by_bucket.get(index, previous)
        if previous is not None:
            prices.append(previous)
    mean_square = sum((b - a) ** 2 for a, b in pairwise(prices)) / (len(prices) - 1)
    terminal_scale = (mean_square * Decimal(str(remaining)) / SAMPLE_SECONDS).sqrt()
    z_move = NORMAL.inv_cdf(float((maker + 14) * CENT)) - NORMAL.inv_cdf(float(maker * CENT))
    return terminal_scale * Decimal(str(z_move))


def _pattern(mode: str, bars: tuple[Spot, ...], strike: Decimal, sign: int) -> bool:
    count = 3 if mode == "FLIP" else 4
    offsets = [sign * (sample.price - strike) for sample in bars[-count:]]
    if not all(b > a for a, b in pairwise(offsets)):
        return False
    if mode == "FLIP":
        # Equality belongs to Yes. The first close must have favored the other side.
        before_cross = offsets[0] < 0 if sign == 1 else offsets[0] <= 0
        return before_cross and offsets[1] > 0
    return offsets[0] >= 0


def assess(snapshot: Snapshot, coin: str, now: datetime, max_risk_usd: Decimal = Decimal("2.50")) -> Assessment:
    """Evaluate a single ticker without requiring another currency or an earlier arm."""
    def reject(reason: str) -> Assessment:
        return Assessment(None, reason)

    if coin not in MAX_SPREAD:
        return reject("Unsupported asset.")
    if coin in snapshot.errors or "Coinbase" in snapshot.errors:
        return reject(snapshot.errors.get(coin) or snapshot.errors["Coinbase"])
    market, spot = snapshot.markets.get(coin), snapshot.spots.get(coin)
    if market is None or not market.open_time <= now < market.close_time:
        return reject("Waiting for an active contract.")
    remaining = (market.close_time - now).total_seconds()
    if not 120 <= remaining <= 750:
        return reject("Outside the 02:00–12:30 entry window.")
    book_time = market.book_time or snapshot.polled_at
    if not book_time or not 0 <= (now - book_time).total_seconds() <= MAX_BOOK_AGE_SECONDS:
        return reject("Waiting for a fresh order book.")
    if spot is None or not 0 <= (now - spot.time).total_seconds() <= MAX_SPOT_AGE_SECONDS:
        return reject("Waiting for a fresh spot price.")
    spread = market.book.spread
    if spread is None or not 0 < spread <= MAX_SPREAD[coin]:
        return reject(f"A two-sided book with a positive spread of at most {MAX_SPREAD[coin]}¢ is required.")
    diff = spot.price - market.strike
    side, sign = ("Up", 1) if diff >= 0 else ("Down", -1)
    book = market.book
    if side == "Up":
        bid, ask, bids, asks = book.yes_bid, book.yes_ask, book.yes_depth, book.no_depth
    else:
        bid, ask, bids, asks = book.no_bid, book.no_ask, book.no_depth, book.yes_depth
    if not 0 < bid < ask < 100:
        return reject("Invalid top-of-book prices.")
    bid_usd, ask_usd = bid * bids * CENT, ask * asks * CENT
    if min(bid_usd, ask_usd) < MIN_LEVEL_USD:
        return reject(f"Top depth requires $250 on each side. Bid {money(bid_usd)}, ask {money(ask_usd)}.")
    if 45 <= ask <= 58:
        mode = "FLIP"
    elif 60 <= ask <= 75:
        mode = "SURGE"
        if not 210 <= remaining <= 690:
            return reject("SURGE requires 03:30–11:30 remaining.")
        if abs(diff) * 100 < Decimal("0.05") * market.strike:
            return reject("SURGE needs spot at least 0.05% past strike.")
    else:
        return reject(f"Favored ask {number(ask)}¢ is outside the FLIP and SURGE entry bands.")

    bars = completed_samples(snapshot, coin, now, count=3 if mode == "FLIP" else 4)
    if not bars or bars[0].time < market.open_time or bars[-1].time > spot.time:
        return reject(f"Waiting for consecutive completed 5s spot moves for {mode}.")
    if not _pattern(mode, bars, market.strike, sign):
        return reject("Waiting for a fresh crossing and two 5s advances beyond strike." if mode == "FLIP"
                      else "Waiting for three consecutive 5s advances away from strike.")
    velocity = snapshot.velocity_30s.get(coin)
    span = snapshot.range_60s.get(coin)
    if velocity is None or span is None:
        return reject("Waiting for the trailing 60s range and 30s spot change.")
    if spot.price - velocity <= 0 or span < 0:
        return reject("Invalid spot history.")
    if mode == "SURGE" and sign * velocity <= 0:
        return reject("The 30s spot move must confirm the SURGE direction.")
    maker = bid + 1 if spread >= 2 else bid
    required = _move_for_14_cents(snapshot.samples[coin], now, maker, remaining)
    if span < required:
        return reject("Dead chop. The 60s range is below the modeled spot move for a 14¢ repricing.")

    target, stop = min(maker + 15, Decimal(88)), maker - 10
    cap = Decimal(str(max_risk_usd))
    if not cap.is_finite() or not 2 <= cap <= 5:
        return reject("The scalp risk cap must be $2–$5.")
    entry = _entry(maker, target, stop, cap)
    if entry is None:
        return reject("No whole-contract maker plan with a positive target after fees.")
    sweep = _entry(ask, target, stop, cap) if spread == 1 else None
    close_epoch = int(market.close_time.timestamp())
    next_bar = datetime.fromtimestamp((bucket(now) + 1) * SAMPLE_SECONDS, UTC)
    valid_until = min(next_bar, book_time + timedelta(seconds=MAX_BOOK_AGE_SECONDS),
                      spot.time + timedelta(seconds=MAX_SPOT_AGE_SECONDS),
                      market.close_time - timedelta(seconds=210 if mode == "SURGE" else 120))
    split = remaining < 240 and sign * diff > 0 and entry.contracts >= 2
    signal = Signal(coin, market.ticker, side, mode, close_epoch, valid_until, spot.price, market.strike,
                    bid, ask, spread, bid_usd, ask_usd, span, velocity, velocity * 100 / (spot.price - velocity),
                    required, target, stop, cap, entry, sweep, split)
    return Assessment(signal, f"{mode} qualified for {coin} {'Yes' if sign == 1 else 'No'}.")


def _spot_usd(value: Decimal, signed: bool = False) -> str:
    prefix = "−" if value < 0 else "+" if signed and value else ""
    return f"{prefix}${number(abs(value))}"


def scalp_embed(signal: Signal, now: datetime, alert_id: int | None = None) -> discord.Embed:
    close = datetime.fromtimestamp(signal.window_close, UTC)
    seconds = max(0, math.ceil((close - now).total_seconds()))
    minutes, tail = divmod(seconds, 60)
    outcome = "Yes" if signal.side == "Up" else "No"
    embed = discord.Embed(
        title=(f"[{signal.mode}] {signal.coin} {outcome} · Maker {number(signal.maker_cents)}¢ / "
               f"Ask {number(signal.ask_cents)}¢ ({minutes:02}:{tail:02} left)"),
        color=discord.Color.green() if signal.side == "Up" else discord.Color.red(), timestamp=now,
    )
    embed.add_field(name="Contract · Window Clock", value=f"`{signal.ticker}`\n{timer_text(close, now)}", inline=False)
    diff = signal.spot - signal.strike
    embed.add_field(name="Spot vs. strike",
                    value=(f"Coinbase {_spot_usd(signal.spot)} · strike {_spot_usd(signal.strike)} · "
                           f"{_spot_usd(diff, signed=True)} ({diff * 100 / signal.strike:+.5f}%)"), inline=False)
    embed.add_field(name=f"{outcome} order book",
                    value=(f"Bid {number(signal.bid_cents)}¢ / ask {number(signal.ask_cents)}¢ · "
                           f"spread {number(signal.spread_cents)}¢\nExit bid depth {money(signal.bid_depth_usd)} · "
                           f"ask depth {money(signal.ask_depth_usd)}"), inline=False)
    embed.add_field(name="Spot momentum",
                    value=(f"60s range {_spot_usd(signal.range_60s)} · "
                           f"30s velocity {_spot_usd(signal.velocity_30s, signed=True)} per 30s "
                           f"({signal.velocity_pct:+.5f}%)\n"
                           f"Modeled spot move for +14¢ ≈{_spot_usd(Decimal(f'{signal.required_move:.4g}'))} "
                           "using 5s volatility and time to close."),
                    inline=False)
    entry = signal.maker
    entry_text = (f"Maker limit · {entry.contracts} × {number(entry.price_cents)}¢ · "
                  f"{money(entry.all_in_usd)} all-in, including "
                  f"{money(entry.contracts * kalshi_taker_fee(entry.price_cents))} estimated entry fees.")
    if signal.sweep:
        sweep = signal.sweep
        entry_text += (f"\nOptional market sweep · {sweep.contracts} × {number(sweep.price_cents)}¢ · "
                       f"{money(sweep.all_in_usd)} all-in · {money(sweep.target_net_usd, signed=True)} net at target")
    embed.add_field(name="Hypothetical entry", value=entry_text, inline=False)
    exit_text = (f"Limit sell at **{number(signal.target_cents)}¢** · "
                 f"{money(entry.target_net_usd, signed=True)} net on maker entry if filled.")
    if signal.split:
        half = entry.contracts // 2
        size = 2 * half
        split_cost = size * (entry.price_cents * CENT + kalshi_taker_fee(entry.price_cents))
        split_loss = half * (signal.target_cents * CENT - kalshi_taker_fee(signal.target_cents)) - split_cost
        exit_text += "\nOptional 50/50 · below 04:00 and only while spot holds beyond strike. "
        if size != entry.contracts:
            exit_text += f"For equal whole-contract halves, enter {size} of {entry.contracts} ({money(split_cost)}). "
        exit_text += (f"Sell {half} at target and hold {half}. "
                      f"Net at $1 settlement {money(split_loss + half, signed=True)} · "
                      f"at $0 {money(split_loss, signed=True)}.")
    embed.add_field(name="Exit plan", value=exit_text, inline=False)
    cross = "below" if signal.side == "Up" else "at or above"
    embed.add_field(name="Invalidation",
                    value=(f"Stop at **{number(signal.stop_cents)}¢** ({money(entry.stop_net_usd, signed=True)} "
                           f"if filled on maker entry) or exit immediately if spot moves {cross} strike."), inline=False)
    embed.add_field(name="Risk note",
                    value=(f"Flat per-trade cap **{money(signal.risk_cap_usd)}** including entry fees "
                           "($2–$5 range). Stop the session after 3 consecutive losses or a 5% daily drawdown."),
                    inline=False)
    prefix = f"Alert #{alert_id} · " if alert_id is not None else ""
    embed.set_footer(text=prefix + "Conservative taker-fee allowance on maker and sweep plans · CF Benchmarks "
                         "final 60s average at or above strike settles Yes.")
    return embed
