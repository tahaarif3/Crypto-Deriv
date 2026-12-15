"""Durable work queue and paper results, isolated from the alert and trade ledgers."""

from decimal import Decimal

from performance.models import Outcome, Plan

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS perf_meta (name TEXT PRIMARY KEY, value REAL NOT NULL)",
    """CREATE TABLE IF NOT EXISTS perf_signals (
        id INTEGER PRIMARY KEY,
        alert_id INTEGER UNIQUE REFERENCES alerts(id),
        coin TEXT NOT NULL, ticker TEXT NOT NULL, side TEXT NOT NULL, mode TEXT NOT NULL,
        sent_at REAL NOT NULL, window_close INTEGER NOT NULL, contracts INTEGER NOT NULL,
        maker TEXT NOT NULL, strike TEXT, quality TEXT NOT NULL DEFAULT 'pending',
        through REAL NOT NULL, due REAL NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0, updated REAL,
        UNIQUE(coin,window_close,mode)
    )""",
    "CREATE INDEX IF NOT EXISTS perf_due ON perf_signals(done,due)",
    "CREATE INDEX IF NOT EXISTS perf_dates ON perf_signals(sent_at)",
    """CREATE TABLE IF NOT EXISTS perf_results (
        signal_id INTEGER NOT NULL REFERENCES perf_signals(id),
        variant TEXT NOT NULL, delay INTEGER NOT NULL, status TEXT NOT NULL,
        trigger TEXT, trigger_at REAL, filled_at REAL, exited_at REAL,
        exit_cents TEXT, gross TEXT, fees TEXT, net TEXT,
        PRIMARY KEY(signal_id,variant,delay)
    )""",
    """CREATE TABLE IF NOT EXISTS perf_chunks (
        signal_id INTEGER NOT NULL REFERENCES perf_signals(id),
        end_ts REAL NOT NULL, payload BLOB NOT NULL,
        PRIMARY KEY(signal_id,end_ts)
    )""",
)


async def setup(db, now):
    async with db._transaction(write=True) as conn:
        for sql in _SCHEMA:
            await conn.execute(sql)
        await conn.execute("INSERT OR IGNORE INTO perf_meta VALUES('started',?)", (now,))
        await conn.execute("INSERT OR IGNORE INTO perf_meta VALUES('experiments_started',?)", (now,))
        row = await db._one(conn, "SELECT value FROM perf_meta WHERE name='started'")
    await sync_alerts(db)
    return row[0]


async def paper_flip(db, signal, observed_at):
    """Record only the first qualifying FLIP per asset/window, without a Discord slot."""
    if signal.mode != "FLIP":
        raise ValueError("Expected a FLIP signal")
    async with db._transaction(write=True) as conn:
        async with conn.execute("""
            INSERT INTO perf_signals
                (coin,ticker,side,mode,sent_at,window_close,contracts,maker,strike,through)
            SELECT ?,?,?,'FLIP',?,?,?,?,?,?
            WHERE NOT EXISTS (
                SELECT 1 FROM alerts WHERE coin=? AND window_close=? AND mode='FLIP'
            )
            ON CONFLICT(coin,window_close,mode) DO NOTHING
        """, (signal.coin, signal.ticker, signal.side, observed_at, signal.window_close,
              signal.contracts, str(signal.maker_cents), str(signal.strike), observed_at,
              signal.coin, signal.window_close)) as cursor:
            return cursor.rowcount == 1


async def sync_alerts(db):
    # This also recovers confirmed sends after a crash or a late Discord receipt.
    async with db._transaction(write=True) as conn:
        await conn.execute("""
            INSERT OR IGNORE INTO perf_signals
                (alert_id,coin,ticker,side,mode,sent_at,window_close,contracts,maker,strike,through)
            SELECT a.id,a.coin,a.ticker,a.side,a.mode,a.sent_at,a.window_close,a.contracts,
                   a.entry_ticks/100.0,coalesce(a.signal_strike,m.strike_usd),a.sent_at
            FROM alerts a LEFT JOIN markets m USING(ticker)
            WHERE a.state='sent' AND a.mode IN ('SURGE','FLIP') AND a.message_id IS NOT NULL
              AND a.sent_at IS NOT NULL AND NOT EXISTS
              (SELECT 1 FROM perf_signals p WHERE p.alert_id=a.id)
        """)


async def next_job(db, now):
    async with db._transaction() as conn:
        row = await db._one(conn, """
            SELECT s.*,coalesce(s.strike,m.strike_usd) AS floor,
                   s.sent_at >= (SELECT value FROM perf_meta WHERE name='experiments_started') AS experiments,
                   CASE WHEN m.status='finalized' THEN m.result END AS result, m.status AS market_status
            FROM perf_signals s LEFT JOIN markets m USING(ticker)
            WHERE s.done=0 AND s.due<=? AND s.sent_at<=?
            ORDER BY s.window_close>? DESC, s.due, s.sent_at DESC LIMIT 1
        """, (now, now - 10, now))
        return dict(row) if row else None


def plan_for(row):
    return Plan(row["coin"], row["ticker"], row["side"], row["mode"], row["sent_at"],
                row["window_close"], row["contracts"], Decimal(str(row["maker"])), Decimal(str(row["floor"])))


async def evidence(db, row, end):
    async with db._transaction() as conn:
        chunks = await conn.execute_fetchall(
            "SELECT payload FROM perf_chunks WHERE signal_id=? ORDER BY end_ts", (row["id"],))
        samples = await conn.execute_fetchall("""
            SELECT observed_at,book_ts,spot_ts,spot_usd,yes_bid_cents,yes_ask_cents,
                   no_bid_cents,no_ask_cents,yes_depth,no_depth
            FROM snapshots WHERE ticker=? AND source='live_5s' AND observed_at>? AND observed_at<=?
            ORDER BY observed_at
        """, (row["ticker"], row["sent_at"], end))
    return [r[0] for r in chunks], [dict(r) for r in samples]


async def failed(db, row, now):
    delay = min(300, 10 * 2 ** min(5, row["failures"]))
    async with db._transaction(write=True) as conn:
        await conn.execute("UPDATE perf_signals SET failures=failures+1, due=? WHERE id=? AND through=?",
                           (now + delay, row["id"], row["through"]))


async def wait_for_settlement(db, row, now):
    async with db._transaction(write=True) as conn:
        await conn.execute("UPDATE perf_signals SET failures=0, due=? WHERE id=? AND through=? AND done=0",
                           (now + 30, row["id"], row["through"]))


def _text(value):
    return str(value) if value is not None else None


async def saved_outcomes(db, signal_id):
    async with db._transaction() as conn:
        rows = await conn.execute_fetchall("SELECT * FROM perf_results WHERE signal_id=?", (signal_id,))
    return [Outcome(r["variant"], r["delay"], r["status"], r["trigger"], r["trigger_at"],
                    r["filled_at"], r["exited_at"],
                    *(Decimal(r[k]) if r[k] is not None else None for k in ("exit_cents", "gross", "fees", "net")))
            for r in rows]


async def save(db, row, *, now, end, due, quality, done, outcomes, chunk=None, waiting=False):
    """Publish a whole set of variants plus the corresponding cursor atomically."""
    async with db._transaction(write=True) as conn:
        async with conn.execute("""
            UPDATE perf_signals SET through=?,due=?,quality=?,done=?,failures=0,updated=?
            WHERE id=? AND through=? AND done=0
        """, (end, due, quality, int(done), now, row["id"], row["through"])) as cursor:
            if cursor.rowcount != 1:
                return
        if chunk and not done and not waiting:
            await conn.execute("INSERT INTO perf_chunks VALUES(?,?,?)", (row["id"], end, chunk))
        if done or waiting:
            await conn.execute("DELETE FROM perf_chunks WHERE signal_id=?", (row["id"],))
        await conn.execute("DELETE FROM perf_results WHERE signal_id=?", (row["id"],))
        await conn.executemany("""
            INSERT INTO perf_results(signal_id,variant,delay,status,trigger,trigger_at,
                filled_at,exited_at,exit_cents,gross,fees,net) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """, [(row["id"], o.variant, o.delay, o.status, o.trigger, o.trigger_at,
               o.filled_at, o.exited_at, _text(o.exit_cents), _text(o.gross), _text(o.fees), _text(o.net))
              for o in outcomes])


async def results(db, start, end, *, scope=None, delay=None):
    """Limit weekly reads to one scope and the scenarios used in the report."""
    async with db._transaction() as conn:
        rows = await conn.execute_fetchall("""
            SELECT s.id,s.alert_id,s.coin,s.ticker,s.side,s.mode,s.sent_at,s.window_close,s.contracts,
                   s.maker,s.quality,s.failures,s.updated,r.variant,r.delay,r.status,r.trigger,r.trigger_at,
                   r.filled_at,r.exited_at,r.exit_cents,r.gross,r.fees,r.net,
                   CASE WHEN m.status='finalized' THEN m.result END AS settlement
            FROM perf_signals s LEFT JOIN perf_results r ON s.id=r.signal_id
            LEFT JOIN markets m ON s.ticker=m.ticker
            WHERE s.sent_at>=? AND s.sent_at<?
              AND (? IS NULL OR (?='alerts' AND s.alert_id IS NOT NULL)
                   OR (?='paper' AND s.alert_id IS NULL AND s.mode='FLIP'))
              AND (? IS NULL OR r.variant IS NULL OR r.variant='baseline' OR r.delay=?)
            ORDER BY s.sent_at,r.variant,r.delay
        """, (start, end, scope, scope, scope, delay, delay))
    return [dict(row) for row in rows]
