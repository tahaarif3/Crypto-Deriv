"""Record completed Coinbase Exchange BTC-USD and ETH-USD 15-minute candles."""

import asyncio
import logging
import math
import time
from datetime import UTC, datetime

import aiohttp

from market import DATASET_COINS, WINDOW_SECONDS

LOG = logging.getLogger(__name__)
PRODUCTS_URL = "https://api.exchange.coinbase.com/products"
DAY = 86400
# 288 windows (three days) leave room for an inclusive end in the 300-candle API limit.
PAGE_SECONDS = 288 * WINDOW_SECONDS
PUBLICATION_DELAY = 5
RETRY_SECONDS = 60


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _candles(payload, wanted):
    """Coinbase returns [start, low, high, open, close, volume], often newest first."""
    if not isinstance(payload, list):
        raise ValueError("Expected an array of Coinbase candles")
    rows = {}
    conflicts = set()
    for candle in payload:
        if not isinstance(candle, (list, tuple)) or len(candle) < 5:
            continue
        if any(isinstance(value, bool) for value in candle[:5]):
            continue
        try:
            stamp = int(candle[0])
            if stamp not in wanted or stamp != float(candle[0]) or stamp % WINDOW_SECONDS:
                continue
            low, high, opened, closed = (float(value) for value in candle[1:5])
        except (TypeError, ValueError, OverflowError):
            continue
        if not all(math.isfinite(value) for value in (low, high, opened, closed)):
            continue
        if not (0 < low <= opened <= high and low <= closed <= high):
            continue
        row = dict(window_start=stamp, spot_open=opened, spot_high=high, spot_low=low, spot_close=closed)
        if stamp in rows and rows[stamp] != row:
            conflicts.add(stamp)
        rows[stamp] = row
    return [rows[stamp] for stamp in sorted(rows.keys() - conflicts)]


async def _fill_page(db, api, coin, start, end):
    """Fetch only needed windows. Missing or malformed candles remain eligible for retry."""
    wanted = set(await db.missing_window_starts(coin, start, end))
    if not wanted:
        return 0, 0
    url = f"{PRODUCTS_URL}/{coin}-USD/candles"
    payload = await api.get(url, granularity=WINDOW_SECONDS, start=_utc(min(wanted)),
                            end=_utc(max(wanted) + WINDOW_SECONDS))
    rows = _candles(payload, wanted)
    if rows:
        await db.save_spot_windows(coin, rows)
    absent = len(wanted) - len(rows)
    if absent:
        LOG.warning("%s has %s missing Coinbase candles in [%s, %s)", coin, absent, _utc(start), _utc(end))
    return len(rows), absent


async def backfill_windows(db, api, start, end):
    """Backfill a completed half-open UTC interval without requiring Kalshi listings."""
    last = int(time.time()) // WINDOW_SECONDS * WINDOW_SECONDS
    if not 0 <= start < end <= last or start % WINDOW_SECONDS or end % WINDOW_SECONDS:
        raise ValueError("Choose an aligned range of completed UTC quarters")

    async def collect_coin(coin):
        await db.spot_window_inception(coin, start)
        total = 0
        for left in range(start, end, PAGE_SECONDS):
            added, absent = await _fill_page(db, api, coin, left, min(left + PAGE_SECONDS, end))
            total += added
            if (added or absent) and left + PAGE_SECONDS < end:
                await asyncio.sleep(0.35)
        return total

    # A failed request for one coin must allow the other coin to finish persisting its pages.
    outcomes = await asyncio.gather(*(collect_coin(coin) for coin in DATASET_COINS), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return dict(zip(DATASET_COINS, outcomes, strict=True))


async def _watch_coin(db, api, coin):
    cursor = None
    while True:
        end = int(time.time() - PUBLICATION_DELAY) // WINDOW_SECONDS * WINDOW_SECONDS
        recent = end - DAY
        retry = False
        try:
            # Persist the intended start even if the first HTTP request fails.
            first = await db.spot_window_inception(coin, recent)
            _, missing = await _fill_page(db, api, coin, recent, end)
            retry = bool(missing)
            if first < recent:
                if cursor is None or not first <= cursor < recent:
                    cursor = first
                left = cursor
                right = min(left + PAGE_SECONDS, recent)
                # Advance before I/O so one unavailable historical page cannot starve later pages.
                cursor = right if right < recent else first
                _, missing = await _fill_page(db, api, coin, left, right)
                retry = retry or bool(missing) or right < recent
        except Exception:
            LOG.exception("Will retry %s 15-minute candle collection", coin)
            retry = True
        until_quarter = max(0, end + WINDOW_SECONDS + PUBLICATION_DELAY - time.time())
        await asyncio.sleep(min(RETRY_SECONDS, until_quarter) if retry else until_quarter)


async def track_windows(db):
    """Run independent coin workers with one HTTP session and no Discord dependency."""
    # ml.collect also exposes this worker in its CLI. Importing here avoids a module cycle.
    from ml.collect import PublicData

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        api = PublicData(session, PRODUCTS_URL)
        async with asyncio.TaskGroup() as group:
            for coin in DATASET_COINS:
                group.create_task(_watch_coin(db, api, coin), name=f"ohlc-{coin.lower()}")
