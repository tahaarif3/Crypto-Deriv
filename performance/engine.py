"""Replay public observations against a hypothetical, full-size maker order."""

from collections.abc import Iterable
from decimal import Decimal

from fees import CENT, kalshi_taker_fee
from market import SAMPLE_SECONDS
from performance.models import Event, Outcome, Plan, Variant

VARIANTS = (
    Variant("baseline"),
    Variant("two_closes", closes=2),
    Variant("target_10", target=10),
    Variant("target_20", target=20),
    Variant("stop_5", stop=5),
    Variant("stop_15", stop=15),
    Variant("hold", hold=True),
)
DELAYS = (0, 2, 5, 10)
_ORDER = {"close": 0, "spot": 1, "sell": 2, "bid": 3, "buy": 4, "ask": 5}


def _fills(plan: Plan, events: list[Event], deadline: float) -> dict[int, float]:
    """A trade through the limit or enough size at it is evidence of a possible fill.

    A resting bid at our price tells us nothing about our queue position. Only
    sell aggressors count toward volume at the limit. Never add quote sizes
    across observations, since the same liquidity can be visible repeatedly.
    """
    filled = {}
    volume = dict.fromkeys(DELAYS, Decimal(0))
    for e in events:
        if e.ts > deadline or len(filled) == len(DELAYS):
            break
        if e.kind not in ("ask", "sell", "buy") or e.price > plan.maker:
            continue
        for delay in DELAYS:
            if delay in filled or e.ts < plan.sent_at + delay:
                continue
            if e.kind == "ask":
                possible = e.size >= plan.contracts
            elif e.price < plan.maker:
                possible = True
            else:
                if e.kind == "sell":
                    volume[delay] += e.size
                possible = volume[delay] >= plan.contracts
            if possible:
                filled[delay] = e.ts
    return filled


def _first_trigger(plan: Plan, events: list[Event], target: Decimal, stop: Decimal, closes: int):
    """Score direction even for missed orders. The first trigger cancels later entries."""
    volume = Decimal(0)
    previous = None
    streak = 0
    for e in events:
        if e.kind == "close" and closes:
            # Only real, completed UTC bars wholly after the signal qualify.
            # No interpolation across quiet or disconnected intervals.
            if e.ts % SAMPLE_SECONDS or e.ts - SAMPLE_SECONDS < plan.sent_at:
                continue
            if (e.price >= plan.strike) == (plan.side == "Up"):
                streak = 0
            else:
                streak = streak + 1 if previous == e.ts - SAMPLE_SECONDS else 1
            previous = e.ts
            if streak >= closes:
                return "recross", e.ts
        elif e.kind == "spot" and not closes and (e.price >= plan.strike) != (plan.side == "Up"):
            return "recross", e.ts
        elif e.kind in ("bid", "sell") and e.price <= stop:
            return "stop", e.ts
        elif volume and e.kind in ("ask", "sell", "buy") and e.price <= plan.maker:
            # Target prints preceding a maker opportunity cannot fill its exit.
            volume = Decimal(0)
        elif e.kind == "bid" and e.price >= target and e.size >= plan.contracts:
            return "target", e.ts
        elif e.kind == "buy" and e.price >= target:
            volume += e.size
            if e.price > target or volume >= plan.contracts:
                return "target", e.ts
    return None, None


def _liquidate(events: list[Event], trigger_at: float, contracts: int):
    """Use observed prices after invalidation, including gaps through the stop."""
    remaining = Decimal(contracts)
    proceeds = fees = Decimal(0)
    for e in events:
        if e.ts < trigger_at or e.kind not in ("bid", "sell"):
            continue
        if e.kind == "bid" and e.size < remaining:
            continue
        qty = min(e.size, remaining)
        proceeds += qty * e.price
        fees += qty * kalshi_taker_fee(e.price)
        remaining -= qty
        if not remaining:
            return e.ts, proceeds, fees
    return None


def settle(plan: Plan, outcome: Outcome, result: str) -> Outcome:
    """Apply an official post-close result without replaying the original tape."""
    if (result not in ("yes", "no") or outcome.status != "open" or outcome.filled_at is None
            or outcome.trigger not in (None, "settlement")):
        return outcome
    won = (plan.side == "Up") == (result == "yes")
    payout = Decimal(100 if won else 0)
    gross = (payout - plan.maker) * plan.contracts * CENT
    fees = kalshi_taker_fee(plan.maker) * plan.contracts
    return Outcome(outcome.variant, outcome.delay, "closed", "settlement", plan.window_close,
                   outcome.filled_at, plan.window_close, payout, gross, fees, gross - fees)


def _evaluate(plan: Plan, events: list[Event], variant: Variant, fills: dict[int, float],
              deadline: float, now: float, result: str | None, target: Decimal, cutoff):
    # Holding changes only what happens *after* a baseline fill. A signal
    # invalidated before order placement still cannot enter at a later price.
    cancel, cancel_at = cutoff
    reason, triggered = (None, None) if variant.hold else cutoff
    expired = now >= plan.window_close
    size = plan.contracts
    exit_fill = None
    if reason == "target":
        exit_fill = triggered, target * size, kalshi_taker_fee(target) * size
    elif reason:
        exit_fill = _liquidate(events, triggered, size)

    for delay in DELAYS:
        filled = fills.get(delay)
        # A sell through a resting order can both fill it and trigger its stop.
        # No fill can be inferred from a target/recross at the same timestamp.
        if cancel_at is not None and filled is not None and (
            filled > cancel_at or (filled == cancel_at and cancel != "stop")
        ):
            filled = None
        if filled is None:
            done = cancel or now >= deadline or plan.sent_at + delay > deadline
            if not reason and (expired or cancel):
                yield Outcome(variant.name, delay, "unfilled", "expired", cancel_at or plan.window_close)
            else:
                yield Outcome(variant.name, delay, "unfilled" if done else "waiting", reason, triggered)
            continue
        label, when = (("settlement", plan.window_close) if not reason and expired
                       else (reason, triggered))
        if exit_fill is None:
            status = "unknown" if expired and reason in ("stop", "recross") else "open"
            row = Outcome(variant.name, delay, status, label, when, filled)
            yield settle(plan, row, result) if expired and result else row
            continue
        exited, proceeds, exit_fees = exit_fill
        gross = (proceeds - plan.maker * size) * CENT
        fees = kalshi_taker_fee(plan.maker) * size + exit_fees
        yield Outcome(variant.name, delay, "closed", label, when, filled, exited,
                      proceeds / size, gross, fees, gross - fees)


def evaluate(plan: Plan, events: Iterable[Event], *, now: float, result: str | None = None,
             experiments: bool = False) -> list[Outcome]:
    """Replay each delay from scratch, only using evidence available as of now."""
    if plan.side not in ("Up", "Down") or plan.mode not in ("FLIP", "SURGE") or plan.contracts <= 0:
        raise ValueError("Invalid scalp plan.")
    deadline = plan.window_close - (210 if plan.mode == "SURGE" else 120)
    # At identical timestamps a strike invalidation or stop takes precedence
    # over a target. Exclude pre-alert quotes and the next contract window.
    history = sorted(
        (e for e in events if plan.sent_at < e.ts < plan.window_close and e.ts <= now
         and e.kind in _ORDER and e.price > 0 and (e.kind in ("spot", "close") or (e.size > 0 and e.price < 100))),
        key=lambda e: (e.ts, _ORDER[e.kind]),
    )
    fills = _fills(plan, history, deadline)
    # Reuse the same history, entry candidates and identical capped targets.
    # Each experiment varies one factor and keeps the exchange clock fixed.
    triggers = {}
    outcomes = []
    for variant in (VARIANTS if experiments else VARIANTS[:1]):
        target = min(plan.maker + variant.target, Decimal(88))
        key = (target, plan.maker - variant.stop, variant.closes)
        if key not in triggers:
            triggers[key] = _first_trigger(plan, history, *key)
        outcomes.extend(_evaluate(plan, history, variant, fills, deadline, now, result, target, triggers[key]))
    return outcomes
