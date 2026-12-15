"""Grade confirmed deliveries and paper signals outside the live scanner."""

import asyncio
import json
import logging
import time
import zlib
from dataclasses import replace
from decimal import Decimal
from urllib.parse import quote

import aiohttp

from market import MAX_BOOK_AGE_SECONDS, MAX_SPOT_AGE_SECONDS
from ml.collect import PublicData, contract
from performance import engine, store
from performance.models import Event, Outcome
from performance.trades import TradeSource

LOG = logging.getLogger("crypto_scanner.performance")
LAG = 10  # Allow the APIs to publish public trades and the spot recorder to flush.
CHUNK = 40


def pack(events):
    rows = [[e.ts, e.kind, str(e.price), str(e.size)] for e in events]
    return zlib.compress(json.dumps(rows, separators=(",", ":")).encode(), level=2)


def unpack(blob):
    return (Event(t, k, Decimal(p), Decimal(q)) for t, k, p, q in json.loads(zlib.decompress(blob)))


def observations(plan, rows, *, spot_fallback):
    """Do not mistake an old or pre-alert quote for liquidity arriving after an order."""
    side, other = ("yes", "no") if plan.side == "Up" else ("no", "yes")
    for r in rows:
        seen, book, spot = r["observed_at"], r["book_ts"], r["spot_ts"]
        if book and plan.sent_at < book <= seen and seen - book <= MAX_BOOK_AGE_SECONDS:
            for kind, depth in (("bid", side), ("ask", other)):
                price, size = r[f"{side}_{kind}_cents"], r[f"{depth}_depth"]
                if price and size:
                    # A delayed order cannot use a book observed before placement.
                    yield Event(book, kind, Decimal(str(price)), Decimal(str(size)))
        if (spot_fallback and spot and r["spot_usd"] and plan.sent_at < spot <= seen
                and seen - spot <= MAX_SPOT_AGE_SECONDS):
            yield Event(spot, "spot", Decimal(str(r["spot_usd"])))


def _unknown(experiments):
    variants = engine.VARIANTS if experiments else engine.VARIANTS[:1]
    return [Outcome(v.name, delay, "unknown") for v in variants for delay in engine.DELAYS]


def _replay(plan, chunks, new, spot, rows, end, result, detailed, experiments):
    events = [event for blob in chunks for event in unpack(blob)]
    events.extend(new)
    events.extend(spot)
    events.extend(observations(plan, rows, spot_fallback=not detailed))
    if end >= plan.window_close and not any(e.kind in ("bid", "ask", "buy", "sell") for e in events):
        return _unknown(experiments), None
    outcomes = engine.evaluate(plan, events, now=end, result=result, experiments=experiments)
    return outcomes, pack(new) if new else None


def finalized(outcomes):
    return all(o.status in ("closed", "unknown", "unfilled") and
               (o.trigger or o.status == "unknown") for o in outcomes)


def waiting_for_result(outcomes):
    """Only official settlement can change the remaining outcomes."""
    pending = [o for o in outcomes if o.status == "open"]
    return (bool(pending) and all(o.trigger == "settlement" or o.variant == "hold" for o in pending)
            and finalized(o for o in outcomes if o.status != "open"))


class Tracker:
    def __init__(self, db, recorder, base_url):
        self.db = db
        self.recorder = recorder
        self.base_url = base_url
        self.started = None

    async def setup(self):
        self.started = await store.setup(self.db, time.time())
        await self.recorder.setup()

    async def _check_result(self, row, api, now):
        # Normally the four-coin dataset supplies this label. Recover independently
        # when the collector is disabled or the window was missed during downtime.
        age = now - row["window_close"]
        if (age < 15 or age > 86400 or row["result"] or row["market_status"] in ("voided", "canceled")
                or (row["market_status"] and age < 180)):
            return
        data = await api.get("/markets/" + quote(row["ticker"], safe=""))
        market = contract(data["market"], row["coin"])
        if (market["ticker"], market["close_ts"]) != (row["ticker"], row["window_close"]):
            raise ValueError("Mismatched performance settlement")
        await self.db.save_dataset([market], [])
        row.update(result=market["result"], market_status=market["status"])

    async def step(self, row, source, now):
        past = row["sent_at"] < self.started
        close = row["window_close"]
        if not row["floor"]:
            if now < close + 120:
                raise ValueError("Waiting for recorded strike")
            await store.save(self.db, row, now=now, end=close, due=0, quality="missing",
                             done=True, outcomes=_unknown(row["experiments"]))
            return
        plan = store.plan_for(row)
        if row["updated"] and now >= close:
            saved = await store.saved_outcomes(self.db, row["id"])
            if waiting_for_result(saved):
                if (not row["result"] and now <= close + 86400
                        and row["market_status"] not in ("voided", "canceled")):
                    await store.wait_for_settlement(self.db, row, now)
                    return
                outcomes = [engine.settle(plan, o, row["result"]) for o in saved]
                await self._publish(row, now, row["through"], row["quality"], outcomes, None)
                return
        cursor = row["through"]
        end = min(now - LAG, close)
        if not past:
            end = min(end, cursor + CHUNK)
        chunks, books = await store.evidence(self.db, row, end)
        new = []
        if not past and end > cursor:
            new = await source.fetch(plan.ticker, plan.side, cursor, end)
        spot, continuous = await self.recorder.history(plan.ticker, plan.sent_at, end)
        quality = ("archive" if chunks else "sampled") if past else ("live" if continuous else "gap")
        outcomes, blob = await asyncio.to_thread(
            _replay, plan, chunks, new, spot, books, end, row["result"], continuous, row["experiments"])
        await self._publish(row, now, end, quality, outcomes, blob)

    async def _publish(self, row, now, end, quality, outcomes, blob):
        close = row["window_close"]
        complete = finalized(outcomes)
        waiting = waiting_for_result(outcomes)
        if not complete and (end >= close or (waiting and now >= close)) and (
            row["market_status"] in ("voided", "canceled") or now > close + 86400
        ):
            # An absent official label must never be guessed from the spot proxy.
            outcomes = [replace(o, status="unknown") if o.status == "open" else o for o in outcomes]
            complete = True
        due = now + (30 if end >= close else 1 if end + CHUNK < now - LAG else 10)
        if waiting:
            # The entry evidence and completed exits are now durable. Don't keep
            # downloading prints for an already filled hold-to-settlement position.
            due = max(close + 15, now + 30)
        await store.save(self.db, row, now=now, end=end, due=due, quality=quality,
                         done=complete, outcomes=outcomes, chunk=blob, waiting=waiting)
        if complete:
            LOG.info("Graded signal %d %s (%s)", row["id"], row["ticker"], quality)

    async def run(self):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            source = TradeSource(session, self.base_url)
            api = PublicData(session, self.base_url)
            sync_at = 0
            while True:
                try:
                    now = time.time()
                    if now >= sync_at:
                        await store.sync_alerts(self.db)
                        sync_at = now + 5
                    row = await store.next_job(self.db, now)
                    if not row:
                        await asyncio.sleep(2)
                        continue
                    try:
                        await self._check_result(row, api, now)
                        await self.step(row, source, now)
                    except Exception as exc:
                        LOG.warning("Retrying performance signal %s (%s)", row["id"], type(exc).__name__)
                        await store.failed(self.db, row, time.time())
                except Exception:
                    LOG.exception("Performance worker will retry")
                    await asyncio.sleep(5)
