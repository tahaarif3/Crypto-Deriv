"""Public Kalshi and Coinbase feeds and shared market snapshots."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from database import Database

log = logging.getLogger(__name__)
COINS = ("BTC", "ETH")
SERIES = {coin: f"KX{coin}15M" for coin in COINS}
PRODUCTS = {f"{coin}-USD": coin for coin in COINS}
POLL_SECONDS = 2.5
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
class Snapshot:
    markets: Mapping[str, Market]
    spots: Mapping[str, Spot]
    errors: Mapping[str, str]
    polled_at: datetime | None
    samples: Mapping[str, tuple[Spot, ...]] = field(default_factory=dict)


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


class MarketRecorder:
    """Track the opening and closing Coinbase trades for each UTC quarter-hour."""

    def __init__(self, db: Database):
        self.db = db
        self.pending: dict[tuple[int, str], tuple[Spot | None, Spot | None]] = {}
        self.current_window: int | None = None
        self.ready_before = 0
        self.ready = asyncio.Event()
        self.stopping = asyncio.Event()
        self.write_error = ""
        self.upload_status = "Waiting for a completed window"

    def tick(self, coin: str, tick: Spot):
        # Use exchange time, even if a final trade arrives after the quarter-hour.
        stamp = tick.time.timestamp()
        window = int(stamp) // WINDOW_SECONDS * WINDOW_SECONDS
        offset = stamp - window
        key = (window, coin)
        first, last = self.pending.get(key, (None, None))
        if offset < MAX_SPOT_AGE_SECONDS and (first is None or tick.time < first.time):
            self.pending[key] = (tick, last)
        elif offset >= WINDOW_SECONDS - MAX_SPOT_AGE_SECONDS and (last is None or tick.time >= last.time):
            self.pending[key] = (first, tick)

    async def flush(self, now: datetime):
        stamp = int(now.timestamp())
        window = stamp // WINDOW_SECONDS * WINDOW_SECONDS
        if self.current_window != window:
            # Even a complete feed outage produces a report with unavailable prices.
            for coin in COINS:
                self.pending.setdefault((window, coin), (None, None))
            self.current_window = window
        if self.pending:
            batch = self.pending.copy()
            await self.db.save_window_prices([
                (start, coin,
                 first.time.timestamp() if first else None, str(first.price) if first else None,
                 last.time.timestamp() if last else None, str(last.price) if last else None)
                for (start, coin), (first, last) in batch.items()
            ])
            # A newer tick may have arrived during the commit.
            for key, saved in batch.items():
                if self.pending[key] == saved:
                    del self.pending[key]
        # Wait until any final tick for the previous window would be stale.
        cutoff = (stamp - MAX_SPOT_AGE_SECONDS) // WINDOW_SECONDS * WINDOW_SECONDS
        if cutoff > self.ready_before:
            self.ready_before = cutoff
            self.ready.set()

    async def run(self):
        while not self.stopping.is_set():
            try:
                await self.flush(_now())
                self.write_error = ""
            except Exception as exc:
                self.write_error = f"CSV write failed ({type(exc).__name__}), retrying"
                log.exception(self.write_error)
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=1)
            except TimeoutError:
                pass
        await self.flush(_now())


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

    def __init__(self, base_url: str, *, on_tick=None, on_reset=None, recorder: MarketRecorder | None = None):
        self.base_url = base_url.rstrip("/")
        self.on_tick = on_tick
        self.on_reset = on_reset
        self.recorder = recorder
        self._markets: dict[str, Market] = {}
        self._spots: dict[str, Spot] = {}
        # Keep four completed 5s bars plus the in-progress bar.
        self._samples: dict[str, deque[Spot]] = {coin: deque(maxlen=5) for coin in COINS}
        self._errors: dict[str, str] = {}
        self._polled_at: datetime | None = None
        self._retry = {coin: _Retry() for coin in COINS}
        self._updated = asyncio.Event()

    def snapshot(self) -> Snapshot:
        samples = {coin: tuple(ticks) for coin, ticks in self._samples.items()}
        return Snapshot(dict(self._markets), dict(self._spots), dict(self._errors), self._polled_at, samples)

    def _reset(self):
        if self.on_reset:
            self.on_reset()

    def _record_tick(self, coin: str, tick: Spot, now: datetime) -> bool:
        previous = self._spots.get(coin)
        if tick.price <= 0 or not fresh(tick.time, now, MAX_SPOT_AGE_SECONDS):
            return False
        if self.recorder:
            self.recorder.tick(coin, tick)
        if previous and tick.time < previous.time:
            return False
        if previous and (tick.time - previous.time).total_seconds() > MAX_SPOT_AGE_SECONDS:
            self._reset()
            self._samples[coin].clear()
        market = self._markets.get(coin)
        if self.on_tick and market:
            self.on_tick(market, previous, tick)
        self._spots[coin] = tick
        samples = self._samples[coin]
        if samples and bucket(samples[-1].time) == bucket(tick.time):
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

    async def _poll(self, session: aiohttp.ClientSession, on_poll: Callable[[Snapshot, datetime], None] | None = None) -> None:
        previous_window = None
        loop = asyncio.get_running_loop()
        while True:
            start, timestamp = loop.time(), _now()
            window = int(timestamp.timestamp()) // WINDOW_SECONDS
            rollover = window != previous_window
            markets = await asyncio.gather(*(self._poll_coin(session, coin, rollover) for coin in COINS))
            if self._polled_at and not fresh(self._polled_at, timestamp, MAX_BOOK_AGE_SECONDS):
                self._reset()
            self._markets = {market.coin: market for market in markets if market is not None}
            self._polled_at = timestamp
            self._updated.set()
            if on_poll is not None:
                try:
                    on_poll(self.snapshot(), _now())
                except Exception:
                    log.exception("Poll notification failed")
            previous_window = window
            next_quarter = (window + 1) * WINDOW_SECONDS - _now().timestamp()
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
                self._reset()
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
                  on_poll: Callable[[Snapshot, datetime], None] | None = None) -> None:
        """Publish each round, then call a synchronous wakeup hook. Cancel to close feeds."""
        timeout = aiohttp.ClientTimeout(total=6)
        async with (
            aiohttp.ClientSession(timeout=timeout, headers={"Cache-Control": "no-cache"}) as session,
            asyncio.TaskGroup() as group,
        ):
            group.create_task(self._coinbase(), name="coinbase-tickers")
            group.create_task(self._poll(session, on_poll), name="kalshi-markets")
            group.create_task(self._dispatch(on_snapshot), name="scanner-dispatch")
