"""Public Kalshi and Coinbase feeds and the BTC/ETH divergence rules."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from config import Strategy

log = logging.getLogger(__name__)
COINS = ("BTC", "ETH")
SERIES = {coin: f"KX{coin}15M" for coin in COINS}
PRODUCTS = {f"{coin}-USD": coin for coin in COINS}
POLL_SECONDS = 2.5
MAX_BOOK_AGE_SECONDS = 8
MAX_SPOT_AGE_SECONDS = 15
SAMPLE_SECONDS = 5
COINBASE_URL = "wss://ws-feed.exchange.coinbase.com"
ET = ZoneInfo("America/New_York")
ZERO = Decimal(0)
HUNDRED = Decimal(100)


def _now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise TypeError("Missing feed timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Feed timestamp needs a UTC offset")
    return parsed.astimezone(UTC)


def _number(value: object) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid numeric value in market data") from exc
    if not number.is_finite():
        raise ValueError("Non-finite value in market data")
    return number


@dataclass(frozen=True)
class Book:
    yes_bid: Decimal | None = None
    no_bid: Decimal | None = None
    yes_depth: Decimal = ZERO
    no_depth: Decimal = ZERO

    @property
    def yes_ask(self) -> Decimal | None:
        return HUNDRED - self.no_bid if self.no_bid is not None else None

    @property
    def no_ask(self) -> Decimal | None:
        return HUNDRED - self.yes_bid if self.yes_bid is not None else None

    @property
    def spread(self) -> Decimal | None:
        if self.yes_bid is None or self.no_bid is None:
            return None
        return HUNDRED - self.yes_bid - self.no_bid

    def bid(self, side: str) -> Decimal | None:
        return self.yes_bid if side == "Up" else self.no_bid


def _top(levels: list, multiplier: int) -> tuple[Decimal | None, Decimal]:
    if not isinstance(levels, list):
        raise TypeError("Malformed order book levels")
    best, size = None, ZERO
    for level in levels:
        if not isinstance(level, list) or len(level) != 2:
            raise ValueError("Malformed order book level")
        price, quantity = _number(level[0]) * multiplier, _number(level[1])
        if not 0 < price < HUNDRED or quantity < 0:
            raise ValueError("Invalid book price or depth")
        if not quantity:
            continue
        if best is None or price > best:
            best, size = price, quantity
        elif price == best:
            size += quantity
    return best, size


def parse_orderbook(data: Mapping) -> Book:
    if "orderbook_fp" in data:
        levels, suffix, multiplier = data["orderbook_fp"], "_dollars", 100
    else:
        levels, suffix, multiplier = data.get("orderbook"), "", 1
    if not isinstance(levels, dict):
        raise TypeError("Missing Kalshi order book")
    yes, yes_size = _top(levels.get("yes" + suffix) or [], multiplier)
    no, no_size = _top(levels.get("no" + suffix) or [], multiplier)
    return Book(yes, no, yes_size, no_size)


@dataclass(frozen=True)
class Market:
    coin: str
    ticker: str
    strike: Decimal
    open_time: datetime
    close_time: datetime
    volume: Decimal
    book: Book = Book()
    # Discovery quotes can lag. Trading decisions always use the separate book.
    yes_bid: Decimal | None = None
    yes_ask: Decimal | None = None
    no_bid: Decimal | None = None
    no_ask: Decimal | None = None


def _listed_quote(row: dict, key: str) -> Decimal | None:
    if row.get(key + "_dollars") is not None:
        return _number(row[key + "_dollars"]) * HUNDRED
    return _number(row[key]) if row.get(key) is not None else None


def active_market(rows: list, coin: str, now: datetime) -> Market | None:
    """Reject expired, unopened and non-series markets even during handover."""
    current = []
    for row in rows:
        ticker = row.get("ticker", "")
        if not ticker.startswith(SERIES[coin] + "-"):
            continue
        if row.get("status") not in (None, "active", "open"):
            continue
        opened, closed = _timestamp(row["open_time"]), _timestamp(row["close_time"])
        if opened <= now < closed:
            current.append((opened, closed, ticker, row))
    if not current:
        return None
    opened, closed, ticker, row = max(current, key=lambda item: item[0])
    if row.get("strike_type") not in (None, "greater", "greater_or_equal"):
        raise ValueError(f"{coin} strike direction does not map YES to Up")
    strike = _number(row.get("floor_strike"))
    volume = _number(row.get("volume_fp", row.get("volume")))
    if strike <= 0 or volume < 0:
        raise ValueError(f"Invalid {coin} floor strike or volume")
    quotes = {key: _listed_quote(row, key) for key in ("yes_bid", "yes_ask", "no_bid", "no_ask")}
    return Market(coin, ticker, strike, opened, closed, volume, **quotes)


@dataclass(frozen=True)
class Spot:
    price: Decimal
    time: datetime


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
class Snapshot:
    markets: Mapping[str, Market]
    spots: Mapping[str, Spot]
    errors: Mapping[str, str]
    polled_at: datetime | None
    arms: Mapping[tuple[str, str], Arm] = field(default_factory=dict)
    samples: Mapping[str, tuple[Spot, ...]] = field(default_factory=dict)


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


def distance_pct(market: Market, spot: Spot) -> Decimal:
    return (spot.price - market.strike) / market.strike * HUNDRED


def _fresh(stamp: datetime, now: datetime, maximum_age: int) -> bool:
    return -2 <= (now - stamp).total_seconds() <= maximum_age


def _bucket(time: datetime) -> int:
    return int(time.timestamp()) // SAMPLE_SECONDS


def _passive(market: Market, side: str) -> Decimal:
    bid = market.book.bid(side)
    spread = market.book.spread
    assert bid is not None and spread is not None
    return bid + 1 if 2 <= spread <= 3 else bid


def _feed_issues(snapshot: Snapshot, now: datetime) -> list[str]:
    issues = list(snapshot.errors.values())
    if snapshot.polled_at is None or not _fresh(snapshot.polled_at, now, MAX_BOOK_AGE_SECONDS):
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
        if spot is None or not _fresh(spot.time, now, MAX_SPOT_AGE_SECONDS):
            issues.append(f"Waiting for a fresh {coin} Coinbase tick.")
    if not issues:
        btc, eth = (snapshot.markets[coin] for coin in COINS)
        if (btc.open_time, btc.close_time) != (eth.open_time, eth.close_time):
            issues.append("BTC and ETH belong to different contract windows.")
    return issues


def _volume_issues(snapshot: Snapshot, settings: Strategy) -> list[str]:
    issues = []
    for coin, minimum in (("BTC", settings.min_btc_volume), ("ETH", settings.min_eth_volume)):
        volume = snapshot.markets[coin].volume
        if volume < minimum:
            issues.append(f"{coin} volume {volume:g} is below {minimum:,}.")
    return issues


def _macro(snapshot: Snapshot, settings: Strategy) -> bool:
    deltas = [distance_pct(snapshot.markets[c], snapshot.spots[c]) for c in COINS]
    return min(deltas) > settings.macro_breakout_pct or max(deltas) < -settings.macro_breakout_pct


def _eligible_arm(arm: Arm, settings: Strategy) -> bool:
    extension = settings.eth_overextended_pct if arm.coin == "ETH" else settings.btc_overextended_pct
    anchor_bid = arm.price_cents + arm.gap_cents
    return (abs(arm.target_delta) >= extension and abs(arm.anchor_delta) <= settings.anchor_max_pct
            and settings.arm_min_cents <= arm.price_cents <= settings.arm_max_cents
            and arm.gap_cents >= settings.min_divergence_cents
            and settings.anchor_min_cents <= anchor_bid <= settings.anchor_max_cents)


def _still_otm(side: str, price: Decimal, strike: Decimal) -> bool:
    return price > strike if side == "Down" else price < strike


def advance_arms(snapshot: Snapshot, settings: Strategy, now: datetime) -> dict[tuple[str, str], Arm]:
    """Apply one observed REST round. Each arm is evidence from its own ticker pair."""
    if _feed_issues(snapshot, now) or _volume_issues(snapshot, settings) or _macro(snapshot, settings):
        return {}
    result = {}
    for coin, other in (("ETH", "BTC"), ("BTC", "ETH")):
        target, anchor = snapshot.markets[coin], snapshot.markets[other]
        spot = snapshot.spots[coin]
        target_delta = distance_pct(target, spot)
        anchor_delta = distance_pct(anchor, snapshot.spots[other])
        if target_delta == 0 or abs(anchor_delta) > settings.anchor_max_pct:
            continue
        if (target.close_time - now).total_seconds() < max(240, settings.min_remaining_seconds):
            continue
        side = "Down" if target_delta > 0 else "Up"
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


def completed_samples(snapshot: Snapshot, coin: str, now: datetime, count: int = 3) -> tuple[Spot, ...]:
    current = _bucket(now)
    # Final available exchange trade of each completed five-second UTC interval.
    by_bucket = {_bucket(t.time): t for t in snapshot.samples.get(coin, ())}
    bins = range(current - count, current)
    if not all(index in by_bucket for index in bins):
        return ()
    return tuple(by_bucket[index] for index in bins)


def _weak(side: str, delta: Decimal, tolerance: Decimal) -> bool:
    return -tolerance <= delta < 0 if side == "Down" else 0 < delta <= tolerance


def _trigger(snapshot: Snapshot, arm: Arm, target: Market, anchor: Market, settings: Strategy,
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
    if not _weak(side, distance_pct(anchor, snapshot.spots[anchor.coin]), settings.anchor_max_pct):
        return Evaluation(None, (f"{prefix}. Waiting for {anchor.coin} on the confirming side of its strike.",))
    samples = completed_samples(snapshot, target.coin, now)
    anchors = completed_samples(snapshot, anchor.coin, now)
    if (len(samples) != 3 or len(anchors) != 3 or samples[-1].time <= arm.time
            or min(samples[0].time, anchors[0].time) < target.open_time):
        return Evaluation(None, (f"{prefix}. Waiting for three consecutive closed 5s samples and a post-arm move.",))
    if not all(_weak(side, distance_pct(anchor, tick), settings.anchor_max_pct) for tick in anchors):
        return Evaluation(None, (f"{prefix}. {anchor.coin} did not confirm across all three 5s samples.",))
    first, second, third = (s.price for s in samples)
    falling = first > second > third and spot.price <= third
    rising = first < second < third and spot.price >= third
    if not (falling if side == "Down" else rising):
        return Evaluation(None, (f"{prefix}. Waiting for two consecutive 5s moves toward strike.",))
    depth = target.book.no_depth if side == "Down" else target.book.yes_depth
    gap = anchor_bid - entry
    next_bar = datetime.fromtimestamp((_bucket(now) + 1) * SAMPLE_SECONDS, UTC)
    expires = min(next_bar, snapshot.polled_at + timedelta(seconds=MAX_BOOK_AGE_SECONDS),
                  *(tick.time + timedelta(seconds=MAX_SPOT_AGE_SECONDS) for tick in snapshot.spots.values()),
                  target.close_time - timedelta(seconds=max(240, settings.min_remaining_seconds)))
    signal = Signal(target, anchor, side, entry, gap, arm, samples, depth, expires)
    retrace = f"{arm.price_cents:g}¢ to {entry:g}¢"
    return Evaluation(signal, (f"{target.coin} {side} retraced from {retrace} with two confirmed 5s moves.",))


def evaluate(snapshot: Snapshot, settings: Strategy, now: datetime | None = None) -> Evaluation:
    """Read-only decision against the published arm and current feeds."""
    now = now or _now()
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


@dataclass
class _Retry:
    delay: float = POLL_SECONDS
    after: float = 0
    server_limited: bool = False


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - _now()).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0
    return max(0, seconds) if math.isfinite(seconds) else 0


class MarketScanner:
    """A single writer publishes matched REST rounds; Discord consumes the latest round."""

    def __init__(self, base_url: str, settings: Callable[[], Strategy] = Strategy):
        self.base_url = base_url.rstrip("/")
        self._settings = settings
        self._markets: dict[str, Market] = {}
        self._spots: dict[str, Spot] = {}
        # Keep four completed 5s bars plus the in-progress bar.
        self._samples: dict[str, deque[Spot]] = {coin: deque(maxlen=5) for coin in COINS}
        self._arms: dict[tuple[str, str], Arm] = {}
        self._errors: dict[str, str] = {}
        self._polled_at: datetime | None = None
        self._retry = {coin: _Retry() for coin in COINS}
        self._updated = asyncio.Event()

    def snapshot(self) -> Snapshot:
        samples = {coin: tuple(ticks) for coin, ticks in self._samples.items()}
        return Snapshot(dict(self._markets), dict(self._spots), dict(self._errors), self._polled_at,
                        dict(self._arms), samples)

    def _record_tick(self, coin: str, tick: Spot, now: datetime) -> bool:
        previous = self._spots.get(coin)
        if tick.price <= 0 or not _fresh(tick.time, now, MAX_SPOT_AGE_SECONDS):
            return False
        if previous and tick.time < previous.time:
            return False
        if previous and (tick.time - previous.time).total_seconds() > MAX_SPOT_AGE_SECONDS:
            self._arms.clear()
            self._samples[coin].clear()
        market = self._markets.get(coin)
        if self._arms and market:
            delta = distance_pct(market, tick)
            tolerance = self._settings().anchor_max_pct
            for key, arm in tuple(self._arms.items()):
                if arm.coin == coin:
                    invalid = not _still_otm(arm.side, tick.price, market.strike)
                else:
                    was_confirming = previous and _weak(arm.side, distance_pct(market, previous), tolerance)
                    invalid = abs(delta) > tolerance or (was_confirming and not _weak(arm.side, delta, tolerance))
                if invalid:
                    del self._arms[key]
        self._spots[coin] = tick
        samples = self._samples[coin]
        if samples and _bucket(samples[-1].time) == _bucket(tick.time):
            samples[-1] = tick
        else:
            samples.append(tick)
        return True

    async def _get(self, session: aiohttp.ClientSession, path: str, **params: str) -> dict:
        async with session.get(self.base_url + path, params=params) as response:
            response.raise_for_status()
            data = await response.json(loads=lambda body: json.loads(body, parse_float=Decimal))
            if not isinstance(data, dict):
                raise TypeError("Unexpected Kalshi response")
            return data

    async def _discover(self, session: aiohttp.ClientSession, coin: str) -> Market | None:
        params = {"series_ticker": SERIES[coin], "status": "open", "limit": "100"}
        seen = set()
        while True:
            data = await self._get(session, "/markets", **params)
            market = active_market(data["markets"], coin, _now())
            if market:
                path = f"/markets/{quote(market.ticker, safe='')}/orderbook"
                payload = await self._get(session, path, depth="1")
                if market.close_time <= _now():
                    return None
                return replace(market, book=parse_orderbook(payload))
            cursor = data.get("cursor")
            if not cursor:
                return None
            if cursor in seen:
                raise ValueError("Kalshi repeated a discovery cursor")
            seen.add(cursor)
            params["cursor"] = cursor

    async def _poll_coin(self, session: aiohttp.ClientSession, coin: str, rollover: bool) -> Market | None:
        loop = asyncio.get_running_loop()
        retry = self._retry[coin]
        if loop.time() < retry.after and (not rollover or retry.server_limited):
            return None
        try:
            market = await self._discover(session, coin)
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as exc:
            server_wait = 0.0
            if isinstance(exc, aiohttp.ClientResponseError):
                server_wait = _retry_after((exc.headers or {}).get("Retry-After"))
                detail = f"HTTP {exc.status}"
            else:
                detail = str(exc) or type(exc).__name__
            pause = max(retry.delay, server_wait)
            retry.after, retry.server_limited = loop.time() + pause, server_wait > 0
            retry.delay = min(retry.delay * 2, 60)
            self._errors[coin] = f"{coin} Kalshi unavailable ({detail}). Retrying in {pause:g}s."
            log.warning("%s", self._errors[coin])
            return None
        self._retry[coin] = _Retry()
        if market is None:
            et = _now().astimezone(ET)
            maintenance = " Possible Thursday maintenance." if et.weekday() == 3 and 3 <= et.hour < 5 else ""
            self._errors[coin] = f"No active {coin} window on Kalshi.{maintenance}"
        else:
            self._errors.pop(coin, None)
        return market

    async def _poll(self, session: aiohttp.ClientSession, on_poll: Callable[[], None] | None = None) -> None:
        previous_window = None
        loop = asyncio.get_running_loop()
        while True:
            start, timestamp = loop.time(), _now()
            window = int(timestamp.timestamp()) // 900
            rollover = window != previous_window
            markets = await asyncio.gather(*(self._poll_coin(session, coin, rollover) for coin in COINS))
            if self._polled_at and not _fresh(self._polled_at, timestamp, MAX_BOOK_AGE_SECONDS):
                self._arms.clear()
            self._markets = {market.coin: market for market in markets if market is not None}
            self._polled_at = timestamp
            self._arms = advance_arms(self.snapshot(), self._settings(), _now())
            self._updated.set()
            if on_poll is not None:
                try:
                    on_poll()
                except Exception:
                    log.exception("Poll notification failed")
            previous_window = window
            next_quarter = (window + 1) * 900 - _now().timestamp()
            await asyncio.sleep(max(0, min(start + POLL_SECONDS - loop.time(), next_quarter)))

    async def _coinbase(self) -> None:
        delay = 1
        loop = asyncio.get_running_loop()
        while True:
            try:
                async with connect(COINBASE_URL, open_timeout=10, close_timeout=3,
                                   ping_interval=15, ping_timeout=15) as socket:
                    await socket.send(json.dumps({"type": "subscribe", "product_ids": list(PRODUCTS),
                                                  "channels": ["ticker"]}))
                    connected = loop.time()
                    last_tick = dict.fromkeys(COINS, connected)
                    while True:
                        async with asyncio.timeout(30):
                            payload = await socket.recv()
                        message = json.loads(payload)
                        if loop.time() - min(last_tick.values()) > 60:
                            raise TimeoutError("Missing Coinbase product ticks for 60 seconds")
                        if message.get("type") == "error":
                            raise ValueError(message.get("message", "Coinbase subscription rejected"))
                        coin = PRODUCTS.get(message.get("product_id"))
                        if message.get("type") != "ticker" or not coin:
                            continue
                        tick = Spot(_number(message["price"]), _timestamp(message["time"]))
                        if not self._record_tick(coin, tick, _now()):
                            continue
                        last_tick[coin] = loop.time()
                        self._errors.pop("Coinbase", None)
                        if loop.time() - connected >= 30:
                            delay = 1
            except (WebSocketException, OSError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as exc:
                self._spots.clear()
                self._arms.clear()
                for samples in self._samples.values():
                    samples.clear()
                detail = str(exc) or type(exc).__name__
                self._errors["Coinbase"] = f"Coinbase disconnected ({detail}). Retrying in {delay}s."
                log.warning("%s", self._errors["Coinbase"])
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def _dispatch(self, on_snapshot: Callable[[Snapshot], Awaitable[None]]) -> None:
        while True:
            await self._updated.wait()
            self._updated.clear()
            try:
                await on_snapshot(self.snapshot())
            except Exception:
                log.exception("Snapshot consumer failed")

    async def run(self, on_snapshot: Callable[[Snapshot], Awaitable[None]], *,
                  on_poll: Callable[[], None] | None = None) -> None:
        """Publish each round, then call a synchronous wakeup hook. Cancel to close feeds."""
        timeout = aiohttp.ClientTimeout(total=6)
        async with (
            aiohttp.ClientSession(timeout=timeout, headers={"Cache-Control": "no-cache"}) as session,
            asyncio.TaskGroup() as group,
        ):
            group.create_task(self._coinbase(), name="coinbase-tickers")
            group.create_task(self._poll(session, on_poll), name="kalshi-markets")
            group.create_task(self._dispatch(on_snapshot), name="scanner-dispatch")
