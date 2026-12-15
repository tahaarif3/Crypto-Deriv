"""Retain strike transitions and real five-second Coinbase closes for paper scoring."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from market import SAMPLE_SECONDS, Market, Spot
from performance.models import Event

LOG = logging.getLogger(__name__)
RETENTION_SECONDS = 14 * 86400
MAX_PENDING = 8192


@dataclass(slots=True)
class _Segment:
    """A sequence of contiguous exchange trade IDs within a UTC bucket."""

    market: Market
    bucket: int
    first_id: int
    last_id: int
    points: list[Spot]
    last: Spot
    through: float

    def row(self):
        points = self.points if self.points[-1] is self.last else [*self.points, self.last]
        encoded = json.dumps([(p.time.timestamp(), str(p.price)) for p in points], separators=(",", ":"))
        return self.market.ticker, self.bucket, self.first_id, self.last_id, self.through, encoded


class SpotRecorder:
    def __init__(self, db):
        self.db = db
        self._active: dict[str, _Segment] = {}
        self._pending: dict[tuple, _Segment] = {}
        self._flush_lock = asyncio.Lock()
        self._prune_after = 0

    async def setup(self):
        async with self.db._transaction(write=True) as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS performance_spot (
                    ticker TEXT NOT NULL, bucket INTEGER NOT NULL,
                    first_id INTEGER NOT NULL, last_id INTEGER NOT NULL,
                    through REAL NOT NULL, points TEXT NOT NULL,
                    PRIMARY KEY(ticker,bucket,first_id)
                ) WITHOUT ROWID
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS performance_spot_age ON performance_spot(bucket)")

    def _stage(self, segment):
        self._pending[segment.market.ticker, segment.bucket, segment.first_id] = segment
        if len(self._pending) > MAX_PENDING:
            # A prolonged database outage must not exhaust the bot's RAM. Missing
            # segments leave a detectable break in the exchange ID sequence.
            del self._pending[next(iter(self._pending))]

    def record(self, coin: str, tick: Spot, trade_id: int, market: Market | None):
        """Synchronous and in memory only. The scanner already validated this match."""
        prev = self._active.get(coin)
        if prev and (trade_id <= prev.last_id or tick.time < prev.last.time):
            return
        ts = tick.time.timestamp()
        bucket = int(ts) // SAMPLE_SECONDS * SAMPLE_SECONDS
        contiguous = prev and trade_id == prev.last_id + 1
        if contiguous and bucket != prev.bucket:
            # A subsequent match proves coverage even across quiet bars and
            # the final seconds before rollover. Never invent a quiet close.
            prev.through = ts
            self._stage(prev)
        if not market or not market.open_time <= tick.time < market.close_time:
            # Keep observing the known strike during a transient quote outage.
            if not prev or not prev.market.open_time <= tick.time < prev.market.close_time:
                self._active.pop(coin, None)
                return
            market = prev.market
        if not contiguous or prev.bucket != bucket or prev.market.ticker != market.ticker:
            segment = _Segment(market, bucket, trade_id, trade_id, [tick], tick, ts)
            self._active[coin] = segment
        else:
            segment = prev
            if (tick.price >= market.strike) != (segment.last.price >= market.strike):
                segment.points.append(tick)
            segment.last_id, segment.last, segment.through = trade_id, tick, ts
        self._stage(segment)

    def heartbeat(self, coin: str, last_id: int, stamp: datetime):
        """The exchange can confirm that no trade was missed at the end of a quiet interval."""
        segment = self._active.get(coin)
        if segment and last_id == segment.last_id and stamp.timestamp() > segment.through:
            segment.through = stamp.timestamp()
            self._stage(segment)

    async def flush(self):
        async with self._flush_lock:
            now = time.time()
            if not self._pending and now < self._prune_after:
                return
            batch, self._pending = self._pending, {}
            try:
                rows = [segment.row() for segment in batch.values()]
                async with self.db._transaction(write=True) as conn:
                    if rows:
                        await conn.executemany("""
                            INSERT INTO performance_spot(ticker,bucket,first_id,last_id,through,points)
                            VALUES(?,?,?,?,?,?)
                            ON CONFLICT(ticker,bucket,first_id) DO UPDATE SET
                                last_id=excluded.last_id, through=max(through,excluded.through), points=excluded.points
                            WHERE excluded.last_id>=last_id
                        """, rows)
                    if now >= self._prune_after:
                        await conn.execute("DELETE FROM performance_spot WHERE bucket<?", (now - RETENTION_SECONDS,))
                if now >= self._prune_after:
                    self._prune_after = now + 3600
            except BaseException:
                # Keep newer matches that arrived while SQLite was busy.
                batch.update(self._pending)
                self._pending = dict(list(batch.items())[-MAX_PENDING:])
                raise

    async def run(self):
        try:
            while True:
                await asyncio.sleep(SAMPLE_SECONDS)
                try:
                    await self.flush()
                except Exception:
                    LOG.exception("Could not flush paper spot observations, will retry")
        finally:
            await self.flush()

    async def history(self, ticker: str, start: float, end: float) -> tuple[list[Event], bool]:
        """Return observations in (start, end] and whether a single ID sequence spans it."""
        await self.flush()
        async with self.db._transaction() as conn:
            rows = await conn.execute_fetchall("""
                SELECT bucket,first_id,last_id,through,points FROM performance_spot
                WHERE ticker=? ORDER BY bucket,first_id
            """, (ticker,))
        events, spans = [], []
        closes = {}
        previous_id = None
        for bucket, first, last, through, encoded in rows:
            points = json.loads(encoded)
            # A reconnect may repeat the previous last_match. Contiguous IDs
            # prove coverage even when a bucket has no trades at all.
            if previous_id is None or first > previous_id + 1:
                spans.append([points[0][0], through])
            else:
                spans[-1][1] = max(spans[-1][1], through)
            if previous_id is not None and first == previous_id:
                points = points[1:]
            previous_id = last
            for ts, price in points:
                if start < ts <= end:
                    events.append(Event(ts, "spot", Decimal(price)))
            boundary = bucket + SAMPLE_SECONDS
            if points and start < boundary <= end:
                closes[boundary] = (spans[-1], points[-1][1])
        for boundary, (span, price) in closes.items():
            if span[1] >= boundary:
                events.append(Event(boundary, "close", Decimal(price)))
        events.sort(key=lambda event: (event.ts, event.kind != "close"))
        return events, any(left <= start and right >= end for left, right in spans)
