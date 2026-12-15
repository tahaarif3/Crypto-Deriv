"""Replay public observations against a hypothetical, full-size maker order."""

from collections.abc import Iterable
from decimal import Decimal

from fees import CENT, kalshi_taker_fee
from performance.models import Event, Outcome, Plan, Variant

VARIANTS = (Variant("baseline"),)
DELAYS = (0, 2, 5, 10)
_ORDER = {"spot": 0, "sell": 1, "bid": 2, "buy": 3, "ask": 4}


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


def _first_trigger(plan: Plan, events: list[Event], target: Decimal, stop: Decimal):
    """Score direction even for missed orders. The first trigger cancels later entries."""
    volume = Decimal(0)
    for e in events:
        if e.kind == "spot":
            if (e.price >= plan.strike) != (plan.side == "Up"):
                return "recross", e.ts
        elif e.kind in ("bid", "sell") and e.price <= stop:
            return "stop", e.ts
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


def _evaluate(plan: Plan, events: list[Event], variant: Variant, fills: dict[int, float],
              deadline: float, now: float, result: str | None):
    target = min(plan.maker + variant.target, Decimal(88))
    stop = plan.maker - variant.stop
    reason, triggered = _first_trigger(plan, events, target, stop)
    expired = now >= plan.window_close
    size = plan.contracts
    exit_fill = None
    if reason == "target":
        exit_fill = triggered, target * size, kalshi_taker_fee(target) * size
    elif reason:
        exit_fill = _liquidate(events, triggered, size)
    elif expired and result in ("yes", "no"):
        won = (plan.side == "Up") == (result == "yes")
        exit_fill = plan.window_close, Decimal(100 if won else 0) * size, Decimal(0)

    for delay in DELAYS:
        filled = fills.get(delay)
        # A sell through a resting order can both fill it and trigger its stop.
        # No fill can be inferred from a target/recross at the same timestamp.
        if triggered is not None and filled is not None and (
            filled > triggered or (filled == triggered and reason != "stop")
        ):
            filled = None
        if filled is None:
            done = reason or now >= deadline or plan.sent_at + delay > deadline
            if not reason and expired:
                yield Outcome(variant.name, delay, "unfilled", "expired", plan.window_close)
            else:
                yield Outcome(variant.name, delay, "unfilled" if done else "waiting", reason, triggered)
            continue
        label, when = (("settlement", plan.window_close) if not reason and expired
                       else (reason, triggered))
        if exit_fill is None:
            status = "unknown" if expired and reason in ("stop", "recross") else "open"
            yield Outcome(variant.name, delay, status, label, when, filled)
            continue
        exited, proceeds, exit_fees = exit_fill
        gross = (proceeds - plan.maker * size) * CENT
        fees = kalshi_taker_fee(plan.maker) * size + exit_fees
        yield Outcome(variant.name, delay, "closed", label, when, filled, exited,
                      proceeds / size, gross, fees, gross - fees)


def evaluate(plan: Plan, events: Iterable[Event], *, now: float, result: str | None = None) -> list[Outcome]:
    """Replay each delay from scratch, only using evidence available as of now."""
    if plan.side not in ("Up", "Down") or plan.mode not in ("FLIP", "SURGE") or plan.contracts <= 0:
        raise ValueError("Invalid scalp plan.")
    deadline = plan.window_close - (210 if plan.mode == "SURGE" else 120)
    # At identical timestamps a strike invalidation or stop takes precedence
    # over a target. Exclude pre-alert quotes and the next contract window.
    history = sorted(
        (e for e in events if plan.sent_at < e.ts < plan.window_close and e.ts <= now
         and e.kind in _ORDER and e.price > 0 and (e.kind == "spot" or (e.size > 0 and e.price < 100))),
        key=lambda e: (e.ts, _ORDER[e.kind]),
    )
    fills = _fills(plan, history, deadline)
    return [outcome for variant in VARIANTS
            for outcome in _evaluate(plan, history, variant, fills, deadline, now, result)]
