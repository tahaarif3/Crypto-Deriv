"""Evaluate the independent late-window BTC/ETH strike-flip setup."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

from scanner import (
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
