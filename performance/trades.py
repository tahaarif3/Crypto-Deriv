"""Bounded public Kalshi trade history for paper performance replays."""

import asyncio
import json
import math
from decimal import Decimal

import aiohttp

from market import _number, _retry_after, _timestamp
from performance.models import Event

# Public trade pages are relatively expensive. Leave room for the live scanner.
PAGE_INTERVAL = 0.75
PAGE_SIZE = 1000
MAX_PAGES = 128


def _decode(raw: bytes, ticker: str, outcome: str, start: float, end: float):
    """Validate a complete page before the caller advances its cursor."""
    page = json.loads(raw, parse_float=Decimal)
    if (not isinstance(page, dict) or not isinstance(page.get("trades"), list)
            or len(page["trades"]) > PAGE_SIZE or not isinstance(page.get("cursor"), str)):
        raise ValueError("Incomplete Kalshi trades page")
    events = []
    for trade in page["trades"]:
        if not isinstance(trade, dict) or trade.get("ticker") != ticker:
            raise ValueError("Unexpected ticker in Kalshi trades")
        block = trade.get("is_block_trade", False)
        if not isinstance(block, bool):
            raise ValueError("Invalid Kalshi block trade flag")
        if block:
            continue
        ts = _timestamp(trade.get("created_time")).timestamp()
        if not start < ts <= end:
            continue
        trade_id = trade.get("trade_id")
        taker = trade.get("taker_outcome_side", trade.get("taker_side"))
        if (not isinstance(trade_id, str) or not trade_id.strip() or taker not in ("yes", "no")
                or trade.get("taker_side", taker) != taker):
            raise ValueError("Invalid Kalshi trade identity or taker side")
        price = _number(trade.get(f"{outcome}_price_dollars")) * 100
        opposite = trade.get("no_price_dollars" if outcome == "yes" else "yes_price_dollars")
        if opposite is not None and price + _number(opposite) * 100 != 100:
            raise ValueError("Inconsistent Kalshi trade prices")
        size = _number(trade.get("count_fp"))
        if not 0 < price < 100 or price != price.quantize(Decimal("0.01")) or size <= 0:
            raise ValueError("Invalid Kalshi trade price or quantity")
        kind = "buy" if taker == outcome else "sell"
        events.append((trade_id, Event(ts, kind, price, size)))
    return page["cursor"], events


class TradeSource:
    """Share one source across replays, separately paced from order-book polling."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str):
        self.session = session
        self.url = base_url.rstrip("/") + "/markets/trades"
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def _pace(self):
        loop = asyncio.get_running_loop()
        async with self._lock:
            while (wait := self._next - loop.time()) > 0:
                if wait > 10:
                    raise TimeoutError("Kalshi trade requests are cooling down")
                await asyncio.sleep(wait)
            self._next = loop.time() + PAGE_INTERVAL

    async def _page(self, params):
        for attempt in range(3):
            await self._pace()
            try:
                async with asyncio.timeout(10), self.session.get(self.url, params=params) as response:
                    response.raise_for_status()
                    if response.status != 200:
                        raise ValueError("Incomplete response to Kalshi trade request")
                    return await response.read()
            except (aiohttp.ClientError, TimeoutError) as exc:
                status = getattr(exc, "status", 0)
                if 400 <= status < 500 and status not in (408, 429):
                    raise
                delay = 2 ** attempt
                if status == 429:
                    headers = exc.headers or {}
                    delay = max(delay, _retry_after(headers.get("Retry-After")))
                    self._next = max(self._next, asyncio.get_running_loop().time() + delay)
                if attempt == 2 or delay > 10:
                    raise
                await asyncio.sleep(delay)

    async def fetch(self, ticker: str, side: str, start: float, end: float) -> list[Event]:
        """Return deduplicated trades on the selected side in (start, end], oldest first.

        Fail the whole interval on a missing page so the tracker can retry without
        marking a partially observed interval as complete.
        """
        if not isinstance(ticker, str) or not ticker.strip() or side not in ("Up", "Down"):
            raise ValueError("Expected a Kalshi ticker and Up or Down")
        if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
            raise ValueError("Expected a positive Kalshi trade interval")
        outcome = "yes" if side == "Up" else "no"
        # Kalshi's filters take whole seconds. Adjacent requests can overlap
        # at the exchange but must never double-count a fractional-second print.
        params = dict(ticker=ticker, limit=PAGE_SIZE, is_block_trade="false",
                      min_ts=math.floor(start), max_ts=math.floor(end) + 1)
        cursors = set()
        trades = {}
        for _ in range(MAX_PAGES):
            raw = await self._page(params)
            try:
                cursor, rows = await asyncio.to_thread(_decode, raw, ticker, outcome, start, end)
            except (TypeError, ArithmeticError, OSError) as exc:
                raise ValueError("Malformed Kalshi trade") from exc
            for trade_id, event in rows:
                if trades.setdefault(trade_id, event) != event:
                    raise ValueError("Conflicting Kalshi trades for one trade ID")
            if not cursor:
                return sorted(trades.values(), key=lambda event: event.ts)
            if cursor in cursors:
                raise ValueError("Repeated Kalshi trades cursor")
            cursors.add(cursor)
            params["cursor"] = cursor
        raise ValueError("Kalshi trade interval exceeded the page limit")
