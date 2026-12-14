"""Public four-asset dataset. Run from the repo root with python -m ml.collect."""

import argparse
import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import quote

import aiohttp

from config import collection_config
from database import Database
from market import (
    DATASET_COINS, MAX_BOOK_AGE_SECONDS, MAX_SPOT_AGE_SECONDS, SAMPLE_SECONDS, SERIES, WINDOW_SECONDS,
    MarketScanner, Snapshot, _retry_after, _timestamp, optional_number,
)
from ml.windows import backfill_windows, track_windows

LOG = logging.getLogger(__name__)
COINBASE = "https://api.exchange.coinbase.com/products"
DAY = 86400
MARKET_RECHECK_SECONDS = 300
REQUEST_INTERVAL = 0.12


def num(value):
    parsed = optional_number(value)
    return float(parsed) if parsed is not None else None


def cents(value):
    parsed = optional_number(value)
    return float(parsed * 100) if parsed is not None else None


def contract(row, coin):
    """Only finalized binary results supply labels. Never infer these from a spot price."""
    ticker = row["ticker"]
    start = int(_timestamp(row["open_time"]).timestamp())
    end = int(_timestamp(row["close_time"]).timestamp())
    if (coin not in DATASET_COINS or not ticker.startswith(SERIES[coin] + "-") or end - start != WINDOW_SECONDS
            or row.get("strike_type") not in (None, "greater", "greater_or_equal")):
        raise ValueError(f"Unexpected 15-minute contract: {ticker}")
    status = row["status"]
    final = status == "finalized"
    result = row.get("result")
    return dict(ticker=ticker, coin=coin, open_ts=start, close_ts=end, status=status,
                strike_usd=num(row.get("floor_strike")), strike_type=row.get("strike_type"),
                result=result if final and result in ("yes", "no") else None,
                settlement_price_usd=num(row.get("expiration_value")) if final else None,
                settled_at=_timestamp(row["settlement_ts"]).timestamp() if final and row.get("settlement_ts") else None,
                checked_at=time.time())


def sample(m, source, at, *, spot=None, bid=None, ask=None, errors=(), **values):
    issues = list(errors)
    if not m["strike_usd"] or m["strike_usd"] <= 0:
        issues.append("missing_strike")
    if not spot or spot <= 0:
        issues.append("missing_spot")
    if bid is None or ask is None:
        issues.append("missing_book")
    elif not 0 <= bid < ask <= 100:
        issues.append("invalid_book")
    row = dict(ticker=m["ticker"], source=source, bucket_ts=int(at), observed_at=at,
               seconds_remaining=m["close_ts"] - at, spot_usd=spot, spot_ts=None, book_ts=None,
               spot_open_usd=None, spot_high_usd=None, spot_low_usd=None, spot_volume_1m=None,
               spot_volume_24h=None, last_size=None, trade_side=None, spot_bid_usd=None, spot_ask_usd=None,
               spot_range_60s_usd=None, spot_change_30s_usd=None,
               yes_bid_cents=bid, yes_ask_cents=ask, no_bid_cents=round(100 - ask, 6) if ask is not None else None,
               no_ask_cents=round(100 - bid, 6) if bid is not None else None,
               spread_cents=round(ask - bid, 6) if bid is not None and ask is not None else None,
               yes_depth=None, no_depth=None, yes_open_bid_cents=None, yes_open_ask_cents=None,
               last_price_cents=None, market_volume=None, market_volume_1m=None, open_interest=None,
               quality=",".join(issues) or "ok")
    row.update(values)
    return row


def live_rows(snap: Snapshot, now: float):
    contracts, rows = [], []
    ticker_spots = snap.spots if snap.dataset_spots is None else snap.dataset_spots
    for coin, market in snap.markets.items():
        if coin not in DATASET_COINS:
            continue
        start, end = int(market.open_time.timestamp()), int(market.close_time.timestamp())
        if not start <= now < end or end - start != WINDOW_SECONDS:
            continue
        m = dict(ticker=market.ticker, coin=coin, open_ts=start, close_ts=end, status="active",
                 strike_usd=float(market.strike), strike_type=market.strike_type, result=None,
                 settlement_price_usd=None, settled_at=None, checked_at=now)
        contracts.append(m)
        spot, book = ticker_spots.get(coin), market.book
        book_time = market.book_time or snap.polled_at
        book_ts = book_time.timestamp() if book_time else None
        spot_ts = spot.time.timestamp() if spot else None
        errors = []
        if book_ts is None or not 0 <= now - book_ts <= MAX_BOOK_AGE_SECONDS or book_ts < start:
            errors.append("stale_book")
        if spot_ts is not None and (not 0 <= now - spot_ts <= MAX_SPOT_AGE_SECONDS or spot_ts < start):
            errors.append("stale_spot")
        if coin in snap.errors or "Coinbase" in snap.errors:
            errors.append("feed_error")
        rows.append(sample(
            m, "live_5s", now, bucket_ts=int(now) // SAMPLE_SECONDS * SAMPLE_SECONDS,
            spot=num(spot.price) if spot else None, spot_ts=spot_ts, book_ts=book_ts,
            bid=num(book.yes_bid), ask=num(book.yes_ask), errors=errors,
            yes_depth=num(book.yes_depth), no_depth=num(book.no_depth), market_volume=num(market.volume),
            last_price_cents=num(market.last_price), open_interest=num(market.open_interest),
            spot_volume_24h=num(spot.volume_24h) if spot else None, last_size=num(spot.size) if spot else None,
            trade_side=spot.side if spot else None, spot_bid_usd=num(spot.bid) if spot else None,
            spot_ask_usd=num(spot.ask) if spot else None,
            spot_range_60s_usd=num(snap.range_60s.get(coin)),
            spot_change_30s_usd=num(snap.velocity_30s.get(coin)),
        ))
    return contracts, rows


def candle_price(side, field):
    # Archive responses omit the _dollars suffix but still use dollar amounts.
    return cents(side.get(field + "_dollars", side.get(field)))


def history_rows(m, candles, spots):
    """Kalshi timestamps the END of a minute. Coinbase timestamps its START."""
    books = {int(c["end_period_ts"]): c for c in candles}
    rows = []
    for end in range(m["open_ts"] + 60, m["close_ts"] + 1, 60):
        c = books.get(end, {})
        bid, ask = c.get("yes_bid") or {}, c.get("yes_ask") or {}
        spot = spots.get(end - 60)
        rows.append(sample(
            m, "history_1m", end, spot=num(spot[4]) if spot else None,
            spot_ts=end if spot else None, book_ts=end if c else None,
            spot_open_usd=num(spot[3]) if spot else None, spot_high_usd=num(spot[2]) if spot else None,
            spot_low_usd=num(spot[1]) if spot else None, spot_volume_1m=num(spot[5]) if spot else None,
            bid=candle_price(bid, "close"), ask=candle_price(ask, "close"),
            yes_open_bid_cents=candle_price(bid, "open"), yes_open_ask_cents=candle_price(ask, "open"),
            last_price_cents=candle_price(c.get("price") or {}, "close"),
            market_volume_1m=num(c.get("volume_fp", c.get("volume"))),
            open_interest=num(c.get("open_interest_fp", c.get("open_interest"))),
        ))
    return rows


class PublicData:
    def __init__(self, session, base_url):
        self.session = session
        self.base = base_url
        self._next_request = 0.0
        self._rate_lock = asyncio.Lock()

    async def _pace(self):
        # Stagger requests from all coin workers without serializing their responses.
        loop = asyncio.get_running_loop()
        async with self._rate_lock:
            while (delay := self._next_request - loop.time()) > 0:
                await asyncio.sleep(delay)
            self._next_request = loop.time() + REQUEST_INTERVAL

    async def get(self, path, **params):
        url = path if path.startswith("https://") else self.base + path
        for attempt in range(5):
            wait = 2 ** attempt
            await self._pace()
            try:
                async with self.session.get(url, params=params) as response:
                    if response.status == 429:
                        wait = max(wait, _retry_after(response.headers.get("Retry-After")))
                        self._next_request = max(self._next_request, asyncio.get_running_loop().time() + wait)
                    response.raise_for_status()
                    return await response.json(loads=lambda raw: json.loads(raw, parse_float=Decimal))
            except (aiohttp.ClientError, TimeoutError) as exc:
                status = getattr(exc, "status", 0)
                if attempt == 4 or (400 <= status < 500 and status not in (408, 429)):
                    raise
                LOG.warning("Retrying %s after %s in %ss", path, type(exc).__name__, wait)
                await asyncio.sleep(wait)

    async def listings(self, coin, start, end, archived):
        path = "/historical/markets" if archived else "/markets"
        params = dict(series_ticker=SERIES[coin], limit=200)
        if not archived:
            params.update(min_close_ts=start - 1, max_close_ts=end + 1)
        seen = set()
        while True:
            page = await self.get(path, **params)
            for item in page["markets"]:
                try:
                    closed = _timestamp(item["close_time"]).timestamp()
                    if not start < closed <= end:
                        continue
                    market = contract(item, coin)
                except (KeyError, TypeError, ValueError, OverflowError):
                    LOG.warning("Skipping malformed %s market listing in UTC range [%d, %d)", coin, start, end)
                    continue
                yield market
            cursor = page.get("cursor")
            if not cursor:
                return
            if cursor in seen:
                raise ValueError("Repeated market pagination cursor")
            seen.add(cursor)
            params["cursor"] = cursor

    async def candles(self, listings, archived):
        start, end = listings[0]["open_ts"], listings[-1]["close_ts"]
        if archived:
            result = {}
            for m in listings:
                path = "/historical/markets/" + quote(m["ticker"], safe="") + "/candlesticks"
                data = await self.get(path, period_interval=1, start_ts=m["open_ts"], end_ts=m["close_ts"])
                result[m["ticker"]] = data["candlesticks"]
            return result
        data = await self.get("/markets/candlesticks", period_interval=1, start_ts=start, end_ts=end,
                              market_tickers=",".join(m["ticker"] for m in listings))
        return {item["market_ticker"]: item["candlesticks"] for item in data["markets"]}


async def backfill(db, api, start, end):
    cutoff = _timestamp((await api.get("/historical/cutoff"))["market_settled_ts"]).timestamp()
    count = 0
    for coin in DATASET_COINS:
        markets = {}
        for archived in (False, True):
            if archived and start >= cutoff:
                continue
            if not archived and end < cutoff - DAY:
                continue
            async for m in api.listings(coin, start, end, archived):
                markets[m["ticker"]] = (m, archived)
        # Four-hour slices keep Coinbase under 300 candles and Kalshi below 10,000 ticker-minutes.
        groups = {}
        for m, archived in markets.values():
            groups.setdefault((m["open_ts"] // 14400, archived), []).append(m)
        for (_, archived), group in sorted(groups.items()):
            group.sort(key=lambda m: m["open_ts"])
            left, right = group[0]["open_ts"], group[-1]["close_ts"]
            raw = await api.get(f"{COINBASE}/{coin}-USD/candles", granularity=60, start=left, end=right)
            spots = {int(c[0]): c for c in raw if left <= int(c[0]) < right}
            books = await api.candles(group, archived)
            rows = [r for m in group for r in history_rows(m, books.get(m["ticker"], []), spots)]
            await db.save_dataset(group, rows)
            count += len(group)
            LOG.info("%s through %s: %d contracts, %d/%d usable minutes", coin, datetime.fromtimestamp(right, UTC),
                     len(group), sum(r["quality"] == "ok" for r in rows), len(rows))
    expected = (end - start) // WINDOW_SECONDS * len(DATASET_COINS)
    if count < expected:
        LOG.warning("Found %s/%s expected contract windows", count, expected)
    if not count:
        raise ValueError("No 15-minute contracts found in the requested range")


async def _repair_market_range(db, api, start, end):
    """Discover missing markets and refresh incomplete results using the exchange's own listings."""
    resolved = await db.resolved_market_windows(start, end)
    for coin in DATASET_COINS:
        missing = {ts for ts in range(start, end, WINDOW_SECONDS) if (coin, ts) not in resolved}
        if not missing:
            continue
        try:
            batch = {}
            async for market in api.listings(coin, min(missing), max(missing) + WINDOW_SECONDS, archived=False):
                if market["open_ts"] in missing:
                    batch[market["ticker"]] = market
            if batch:
                # Listing data provides contract metadata and official outcomes only.
                await db.save_dataset(list(batch.values()), [])
        except (aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError):
            LOG.exception("Will retry %s market listings for UTC range [%d, %d)", coin, start, end)


async def reconcile_markets(db, api, now, cursor=0):
    """Repair the most recent day first, then rotate through one older day with known spot windows."""
    end = int(now) // WINDOW_SECONDS * WINDOW_SECONDS
    recent = max(0, end - DAY)
    await _repair_market_range(db, api, recent, end)
    if cursor >= recent:
        return 0
    gaps = await db.spot_market_gaps(cursor, recent, limit=1)
    if not gaps:
        return 0

    # Archived series listings have no date filter. Leave those to explicit historical
    # backfills, and jump directly to older gaps that the date-filtered API can serve.
    cutoff = _timestamp((await api.get("/historical/cutoff"))["market_settled_ts"]).timestamp()
    floor = max(0, int(cutoff) // WINDOW_SECONDS * WINDOW_SECONDS)
    if gaps[0] < floor:
        gaps = await db.spot_market_gaps(floor, recent, limit=1) if floor < recent else []
        if not gaps:
            return 0
    left = gaps[0]
    right = min(recent, left + DAY)
    await _repair_market_range(db, api, left, right)
    # An unlisted maintenance slot must not keep newer repairable windows waiting.
    return right


async def _track_market_listings(db, api):
    cursor = 0
    while True:
        try:
            cursor = await reconcile_markets(db, api, time.time(), cursor)
        except Exception:
            LOG.exception("Could not reconcile recent Kalshi market listings")
        await asyncio.sleep(MARKET_RECHECK_SECONDS)


async def settle_due(db, api, now):
    for row in await db.pending_markets(now):
        ticker = row["ticker"]
        path = "/markets/" + quote(ticker, safe="")
        try:
            try:
                payload = await api.get(path)
            except aiohttp.ClientResponseError as exc:
                if exc.status != 404:
                    raise
                payload = await api.get("/historical" + path)
            m = contract(payload["market"], row["coin"])
            if (m["ticker"], m["open_ts"], m["close_ts"]) != (ticker, row["open_ts"], row["close_ts"]):
                raise ValueError("Settlement response does not match requested window")
            await db.save_dataset([m], [])
        except Exception:
            LOG.exception("Will retry settlement for %s", ticker)


async def sample_live(db, scanner):
    while True:
        now = time.time()
        try:
            markets, rows = live_rows(scanner.snapshot(), now)
            if rows:
                await db.save_dataset(markets, rows)
        except Exception:
            LOG.exception("Could not record live snapshot")
        await asyncio.sleep(SAMPLE_SECONDS - time.time() % SAMPLE_SECONDS)


async def track_settlements(db, base_url):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session, asyncio.TaskGroup() as group:
        api = PublicData(session, base_url)
        group.create_task(_track_market_listings(db, api))
        while True:
            try:
                await settle_due(db, api, time.time())
            except Exception:
                LOG.exception("Settlement scan failed")
            await asyncio.sleep(30)


async def live(db, base_url, seconds):
    scanner = MarketScanner(base_url, coins=DATASET_COINS)
    async with asyncio.TaskGroup() as group:
        workers = [group.create_task(task) for task in (
            scanner.run(), sample_live(db, scanner), track_settlements(db, base_url), track_windows(db))]
        if seconds:
            await asyncio.sleep(seconds)
            for worker in workers:
                worker.cancel()


def parse_time(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    if dt.timestamp() % WINDOW_SECONDS:
        raise argparse.ArgumentTypeError("Choose a UTC quarter-hour boundary")
    return int(dt.timestamp())


async def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--database", help="override DATABASE_PATH")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show local coverage")
    run = commands.add_parser("live", help="collect continuously without Discord")
    run.add_argument("--seconds", type=int, help="stop after this many seconds")
    history = commands.add_parser("backfill", help="import complete windows in [start, end)")
    span = history.add_mutually_exclusive_group(required=True)
    span.add_argument("--days", type=int)
    span.add_argument("--start", type=parse_time, help="ISO date/time, UTC by default")
    history.add_argument("--end", type=parse_time, help="exclusive, defaults to latest completed quarter")
    args = cli.parse_args()
    base, path = collection_config()
    if args.command == "backfill":
        last = int(time.time()) // WINDOW_SECONDS * WINDOW_SECONDS
        end = args.end if args.end is not None else last
        start = end - args.days * DAY if args.days is not None else args.start
        if not 0 < start < end <= last:
            cli.error("Choose a positive range of completed windows")
    if args.command == "live" and args.seconds is not None and args.seconds <= 0:
        cli.error("--seconds must be positive")
    db = Database(args.database or path)
    await db.open()
    try:
        if args.command == "backfill":
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                api = PublicData(session, base)
                await backfill_windows(db, api, start, end)
                await backfill(db, api, start, end)
        elif args.command == "live":
            LOG.info("Recording %s to %s", ", ".join(DATASET_COINS), db.path)
            await live(db, base, args.seconds)
        print(json.dumps(await db.dataset_stats(), indent=2))
    finally:
        await db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
