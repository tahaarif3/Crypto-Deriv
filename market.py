"""Public Kalshi and Coinbase feeds and shared market snapshots."""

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

log = logging.getLogger(__name__)
COINS = ("BTC", "ETH", "SOL", "XRP")
DATASET_COINS = COINS
SERIES = {coin: f"KX{coin}15M" for coin in COINS}
PRODUCTS = {f"{coin}-USD": coin for coin in COINS}
POLL_SECONDS = 2.5
KALSHI_REQUEST_INTERVAL = 0.12
MAX_BOOK_AGE_SECONDS = 8
MAX_SPOT_AGE_SECONDS = 15
SAMPLE_SECONDS = 5
WINDOW_SECONDS = 900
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
    open_interest: Decimal | None = None
    last_price: Decimal | None = None
    strike_type: str | None = None
    book_time: datetime | None = None


def optional_number(value: object) -> Decimal | None:
    # Optional analytics fields must never interrupt scanning.
    try:
        return _number(value) if value is not None else None
    except ValueError:
        return None


def _listed_quote(row: dict, key: str) -> Decimal | None:
    dollars = optional_number(row.get(key + "_dollars"))
    return dollars * HUNDRED if dollars is not None else optional_number(row.get(key))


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
        if opened <= now < closed and closed - opened == timedelta(seconds=WINDOW_SECONDS):
            current.append((opened, closed, ticker, row))
    if not current:
        return None
    opened, closed, ticker, row = max(current, key=lambda item: item[0])
    if row.get("strike_type") != "greater_or_equal":
        raise ValueError(f"{coin} contract does not specify YES at or above strike")
    strike = _number(row.get("floor_strike"))
    volume = _number(row.get("volume_fp", row.get("volume")))
    if strike <= 0 or volume < 0:
        raise ValueError(f"Invalid {coin} floor strike or volume")
    quotes = {key: _listed_quote(row, key) for key in ("yes_bid", "yes_ask", "no_bid", "no_ask")}
    interest = optional_number(row.get("open_interest_fp", row.get("open_interest")))
    last = optional_number(row.get("last_price_dollars"))
    return Market(coin, ticker, strike, opened, closed, volume, **quotes,
                  open_interest=interest, last_price=last * HUNDRED if last is not None else None,
                  strike_type=row.get("strike_type"))


@dataclass(frozen=True)
class Spot:
    price: Decimal
    time: datetime
    size: Decimal | None = None
    side: str | None = None
    volume_24h: Decimal | None = None
    bid: Decimal | None = None
    ask: Decimal | None = None


@dataclass(frozen=True)
class Snapshot:
    markets: Mapping[str, Market]
    spots: Mapping[str, Spot]
    errors: Mapping[str, str]
    polled_at: datetime | None
    samples: Mapping[str, tuple[Spot, ...]] = field(default_factory=dict)
    range_60s: Mapping[str, Decimal] = field(default_factory=dict)
    velocity_30s: Mapping[str, Decimal] = field(default_factory=dict)
    dataset_spots: Mapping[str, Spot] | None = None


def distance_pct(market: Market, spot: Spot) -> Decimal:
    return (spot.price - market.strike) / market.strike * HUNDRED


def fresh(stamp: datetime, now: datetime, maximum_age: int) -> bool:
    return -2 <= (now - stamp).total_seconds() <= maximum_age


def bucket(time: datetime) -> int:
    return int(time.timestamp()) // SAMPLE_SECONDS


def completed_samples(snapshot: Snapshot, coin: str, now: datetime, count: int = 3) -> tuple[Spot, ...]:
    current = bucket(now)
    # Final available exchange trade of each completed five-second UTC interval.
    by_bucket = {bucket(t.time): t for t in snapshot.samples.get(coin, ())}
    bins = range(current - count, current)
    if not all(index in by_bucket for index in bins):
        return ()
    return tuple(by_bucket[index] for index in bins)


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
    """Collect each asset independently and publish a fresh view every polling round."""

    def __init__(self, base_url: str, *, coins: tuple[str, ...] = COINS):
        self.base_url = base_url.rstrip("/")
        self.coins = coins
        self.recorder = None  # Optional paper analysis. Only in-memory callbacks run on this feed.
        self._markets: dict[str, Market] = {}
        self._spots: dict[str, Spot] = {}
        self._dataset_spots: dict[str, Spot] = {}
        self._samples: dict[str, deque[Spot]] = {coin: deque(maxlen=14) for coin in coins}
        self._trades: dict[str, deque[Spot]] = {coin: deque() for coin in coins}
        self._trade_ids: dict[str, int] = {}
        self._reported_ids: dict[str, int] = {}
        self._errors: dict[str, str] = {}
        self._spot_errors: dict[str, str] = {}
        self._polled_at: datetime | None = None
        self._retry = {coin: _Retry() for coin in coins}
        self._next_request = 0.0
        self._rate_lock = asyncio.Lock()

    def snapshot(self, now: datetime | None = None) -> Snapshot:
        now = now or _now()
        ranges, velocities = {}, {}
        for coin, spot in self._spots.items():
            if (not fresh(spot.time, now, MAX_SPOT_AGE_SECONDS)
                    or self._reported_ids.get(coin, 0) > self._trade_ids.get(coin, 0)):
                continue
            trades = self._trades[coin]
            minute = spot.time - timedelta(seconds=60)
            baseline = spot.time - timedelta(seconds=30)
            previous = next((trade for trade in reversed(trades) if trade.time <= baseline), None)
            if previous is not None:
                velocities[coin] = spot.price - previous.price
            if trades[0].time <= minute:
                prices = [trade.price for trade in trades if trade.time >= minute]
                ranges[coin] = max(prices) - min(prices)
        markets = {
            coin: market for coin, market in self._markets.items()
            if market.open_time <= now < market.close_time
            and market.book_time is not None and fresh(market.book_time, now, MAX_BOOK_AGE_SECONDS)
        }
        samples = {coin: tuple(ticks) for coin, ticks in self._samples.items()}
        errors = self._errors.copy()
        for coin, issue in self._spot_errors.items():
            errors[coin] = f"{errors[coin]} {issue}" if coin in errors else issue
        return Snapshot(markets, dict(self._spots), errors, self._polled_at, samples,
                        ranges, velocities, dict(self._dataset_spots))

    def _reset_spot(self, coin: str):
        self._spots.pop(coin, None)
        self._trade_ids.pop(coin, None)
        self._samples[coin].clear()
        self._trades[coin].clear()

    def _record_tick(self, coin: str, tick: Spot, now: datetime, trade_id: int | None = None) -> bool:
        previous = self._spots.get(coin)
        if not tick.price.is_finite() or tick.price <= 0 or not fresh(tick.time, now, MAX_SPOT_AGE_SECONDS):
            return False
        last_id = self._trade_ids.get(coin)
        if previous and tick.time < previous.time:
            return False
        if last_id is not None and trade_id is not None and trade_id <= last_id:
            return False
        # Contiguous exchange trade IDs prove coverage even when a quiet coin
        # goes several seconds without trading. A gap starts a new lookback.
        if last_id is not None and trade_id is not None:
            interrupted = trade_id != last_id + 1
        else:
            interrupted = previous and (tick.time - previous.time).total_seconds() > MAX_SPOT_AGE_SECONDS
        if interrupted:
            self._reset_spot(coin)
        if trade_id is not None:
            self._trade_ids[coin] = trade_id
        self._spots[coin] = tick
        trades = self._trades[coin]
        trades.append(tick)
        cutoff = tick.time - timedelta(seconds=60)
        # Retain one predecessor to distinguish a complete lookback from warm-up.
        while len(trades) > 1 and trades[1].time < cutoff:
            trades.popleft()
        samples = self._samples[coin]
        if samples and bucket(samples[-1].time) == bucket(tick.time):
            samples[-1] = tick
        else:
            samples.append(tick)
        if self.recorder is not None and trade_id is not None:
            try:
                self.recorder.record(coin, tick, trade_id, self._markets.get(coin))
            except Exception:
                log.exception("Could not record %s for paper analysis", coin)
        return True

    async def _get(self, session: aiohttp.ClientSession, path: str, **params: str) -> dict:
        loop = asyncio.get_running_loop()
        async with self._rate_lock:
            while (wait := self._next_request - loop.time()) > 0:
                await asyncio.sleep(wait)
            self._next_request = loop.time() + KALSHI_REQUEST_INTERVAL
        async with session.get(self.base_url + path, params=params) as response:
            if response.status == 429:
                pause = _retry_after(response.headers.get("Retry-After")) or POLL_SECONDS
                self._next_request = max(self._next_request, loop.time() + pause)
            response.raise_for_status()
            data = await response.json(loads=lambda body: json.loads(body, parse_float=Decimal))
            if not isinstance(data, dict):
                raise TypeError("Unexpected Kalshi response")
            return data

    async def _discover(self, session: aiohttp.ClientSession, coin: str) -> Market | None:
        quarter = int(_now().timestamp()) // WINDOW_SECONDS * WINDOW_SECONDS
        params = {"series_ticker": SERIES[coin], "status": "open", "limit": "100", "min_close_ts": str(quarter + 1)}
        seen = set()
        while True:
            data = await self._get(session, "/markets", **params)
            market = active_market(data["markets"], coin, _now())
            if market:
                path = f"/markets/{quote(market.ticker, safe='')}/orderbook"
                requested = _now()
                payload = await self._get(session, path, depth="1")
                now = _now()
                if market.close_time <= now:
                    return None
                if not fresh(requested, now, MAX_BOOK_AGE_SECONDS):
                    raise TimeoutError("Kalshi order book exceeded its freshness deadline")
                return replace(market, book=parse_orderbook(payload), book_time=requested)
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

    async def _poll(self, session: aiohttp.ClientSession, on_snapshot: Callable[[Snapshot], Awaitable[None]] | None) -> None:
        loop = asyncio.get_running_loop()
        pending = {}
        previous_window = None
        async with asyncio.TaskGroup() as group:
            while True:
                start, timestamp = loop.time(), _now()
                window = int(timestamp.timestamp()) // WINDOW_SECONDS
                duration = min(POLL_SECONDS, (window + 1) * WINDOW_SECONDS - timestamp.timestamp())
                for coin in self.coins:
                    if coin not in pending:
                        pending[coin] = group.create_task(self._poll_coin(session, coin, window != previous_window))
                done, _ = await asyncio.wait(pending.values(), timeout=duration)
                for coin, task in tuple(pending.items()):
                    if task in done:
                        market = task.result()
                        del pending[coin]
                        if market:
                            self._markets[coin] = market
                        else:
                            self._markets.pop(coin, None)
                self._polled_at = _now()
                if on_snapshot:
                    try:
                        await on_snapshot(self.snapshot(self._polled_at))
                    except Exception:
                        log.exception("Snapshot consumer failed")
                previous_window = window
                await asyncio.sleep(max(0, start + duration - loop.time()))

    def _coinbase_message(self, message: dict, now: datetime) -> None:
        kind = message.get("type")
        if kind == "error":
            raise ValueError(message.get("message", "Coinbase subscription rejected"))
        coin = PRODUCTS.get(message.get("product_id"))
        if coin not in self.coins or kind not in ("match", "last_match", "ticker", "heartbeat"):
            return
        # The ticker channel batches cascading trades. Retain its original dataset
        # fields, but use individual matches for strategy prices, extrema and velocity.
        try:
            if kind == "heartbeat":
                self._reported_ids[coin] = max(self._reported_ids.get(coin, 0), int(message["last_trade_id"]))
                if self.recorder is not None and message.get("time"):
                    try:
                        self.recorder.heartbeat(coin, int(message["last_trade_id"]), _timestamp(message["time"]))
                    except Exception:
                        log.exception("Could not record %s heartbeat for paper analysis", coin)
                return
            price, stamp = _number(message["price"]), _timestamp(message["time"])
            if price <= 0:
                raise ValueError("Coinbase trade has an invalid price")
            if kind == "ticker":
                if fresh(stamp, now, MAX_SPOT_AGE_SECONDS):
                    previous = self._dataset_spots.get(coin)
                    if previous is None or stamp >= previous.time:
                        self._dataset_spots[coin] = Spot(
                            price, stamp, optional_number(message.get("last_size")), message.get("side"),
                            optional_number(message.get("volume_24h")), optional_number(message.get("best_bid")),
                            optional_number(message.get("best_ask")),
                        )
                return
            self._record_tick(coin, Spot(price, stamp), now, int(message["trade_id"]))
        except (ValueError, TypeError, KeyError, OverflowError):
            if kind != "ticker":
                self._reset_spot(coin)
            else:
                self._dataset_spots.pop(coin, None)

    async def _coinbase(self, coin: str) -> None:
        delay = 1
        loop = asyncio.get_running_loop()
        while True:
            try:
                async with connect(COINBASE_URL, open_timeout=10, close_timeout=3,
                                   ping_interval=15, ping_timeout=15) as socket:
                    channels = ["matches", "heartbeat", "ticker"]
                    product = f"{coin}-USD"
                    await socket.send(json.dumps({"type": "subscribe", "product_ids": [product], "channels": channels}))
                    connected = loop.time()
                    while True:
                        async with asyncio.timeout(15):
                            payload = await socket.recv()
                        message = json.loads(payload)
                        if message.get("product_id") not in (None, product):
                            continue
                        self._coinbase_message(message, _now())
                        if coin in self._spots:
                            self._spot_errors.pop(coin, None)
                        if loop.time() - connected >= 30:
                            delay = 1
            except (WebSocketException, OSError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as exc:
                self._reset_spot(coin)
                self._reported_ids.pop(coin, None)
                self._dataset_spots.pop(coin, None)
                detail = str(exc) or type(exc).__name__
                self._spot_errors[coin] = f"{coin} Coinbase disconnected ({detail}). Retrying in {delay}s."
                log.warning("%s", self._spot_errors[coin])
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def run(self, on_snapshot: Callable[[Snapshot], Awaitable[None]] | None = None) -> None:
        """Dispatch a snapshot once per poll. Cancelling closes both public feeds."""
        timeout = aiohttp.ClientTimeout(total=6)
        async with (
            aiohttp.ClientSession(timeout=timeout, headers={"Cache-Control": "no-cache"}) as session,
            asyncio.TaskGroup() as group,
        ):
            for coin in self.coins:
                group.create_task(self._coinbase(coin), name=f"coinbase-{coin}")
            group.create_task(self._poll(session, on_snapshot), name="kalshi-markets")
