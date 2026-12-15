"""Transactional SQLite ledger. Prices and P&L are stored in units of $0.0001."""

import asyncio
import math
import re
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import aiosqlite

from fees import CENT, ZERO, fill_price, full_contracts, order_fee
from market import COINS

# All timestamps are UTC Unix seconds. Keep settlement fields out of feature rows.
_COIN_CHECK = "coin IN (" + ",".join(f"'{coin}'" for coin in COINS) + ")"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS markets (
    ticker TEXT PRIMARY KEY,
    coin TEXT NOT NULL CHECK({_COIN_CHECK}),
    open_ts INTEGER NOT NULL,
    close_ts INTEGER NOT NULL,
    strike_usd REAL,
    strike_type TEXT,
    status TEXT NOT NULL,
    result TEXT CHECK(result IS NULL OR (result IN ('yes','no') AND status='finalized')),
    settlement_price_usd REAL,
    settled_at REAL,
    checked_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS markets_due ON markets(status,close_ts);
CREATE INDEX IF NOT EXISTS markets_coin_window ON markets(coin,open_ts,close_ts);
CREATE TABLE IF NOT EXISTS spot_window_inceptions (
    coin TEXT PRIMARY KEY CHECK({_COIN_CHECK}),
    start_ts INTEGER NOT NULL CHECK(start_ts >= 0 AND start_ts % 900 = 0)
);
CREATE TABLE IF NOT EXISTS spot_windows (
    window_start INTEGER NOT NULL CHECK(window_start >= 0 AND window_start % 900 = 0),
    coin TEXT NOT NULL CHECK({_COIN_CHECK}),
    spot_open REAL NOT NULL CHECK(spot_open > 0),
    spot_high REAL NOT NULL CHECK(spot_high >= spot_open AND spot_high >= spot_close),
    spot_low REAL NOT NULL CHECK(spot_low > 0 AND spot_low <= spot_open AND spot_low <= spot_close),
    spot_close REAL NOT NULL CHECK(spot_close > 0),
    PRIMARY KEY(window_start,coin)
);
CREATE INDEX IF NOT EXISTS spot_windows_by_coin ON spot_windows(coin,window_start);
CREATE VIEW IF NOT EXISTS spot_window_dataset AS
    SELECT w.window_start, w.window_start + 900 AS window_end, w.coin,
           w.spot_open, w.spot_high, w.spot_low, w.spot_close,
           ROUND(w.spot_high - w.spot_open, 8) AS high_minus_open_usd,
           ROUND(w.spot_low - w.spot_open, 8) AS low_minus_open_usd,
           CASE WHEN w.spot_close > w.spot_open THEN 'up'
                WHEN w.spot_close < w.spot_open THEN 'down' ELSE 'flat' END AS spot_direction,
           m.ticker AS kalshi_ticker, m.strike_usd AS kalshi_strike_usd,
           CASE WHEN m.status='finalized' THEN m.result END AS kalshi_result,
           CASE WHEN m.status='finalized' THEN m.settlement_price_usd END AS kalshi_settlement_price_usd
    FROM spot_windows w LEFT JOIN markets m ON m.ticker = (
        -- If several tickers match, only a unique non-void contract can supply a label.
        SELECT CASE WHEN count(*)=1 THEN min(c.ticker)
                    WHEN count(CASE WHEN c.status NOT IN ('voided','canceled') THEN 1 END)=1
                    THEN min(CASE WHEN c.status NOT IN ('voided','canceled') THEN c.ticker END) END
        FROM markets c
        WHERE c.coin=w.coin AND c.open_ts=w.window_start AND c.close_ts=w.window_start+900
    );
CREATE TABLE IF NOT EXISTS snapshots (
    ticker TEXT NOT NULL REFERENCES markets(ticker),
    source TEXT NOT NULL CHECK(source IN ('live_5s','history_1m')),
    bucket_ts INTEGER NOT NULL,
    observed_at REAL NOT NULL,
    seconds_remaining REAL NOT NULL,
    spot_ts REAL, book_ts REAL, spot_usd REAL,
    spot_open_usd REAL, spot_high_usd REAL, spot_low_usd REAL, spot_volume_1m REAL,
    spot_volume_24h REAL, last_size REAL, trade_side TEXT, spot_bid_usd REAL, spot_ask_usd REAL,
    yes_bid_cents REAL, yes_ask_cents REAL, no_bid_cents REAL, no_ask_cents REAL,
    spread_cents REAL, yes_depth REAL, no_depth REAL,
    yes_open_bid_cents REAL, yes_open_ask_cents REAL, last_price_cents REAL,
    market_volume REAL, market_volume_1m REAL, open_interest REAL,
    quality TEXT NOT NULL,
    spot_range_60s_usd REAL, spot_change_30s_usd REAL,
    PRIMARY KEY(ticker,source,bucket_ts)
);
CREATE INDEX IF NOT EXISTS snapshot_time ON snapshots(source,bucket_ts);

CREATE TABLE IF NOT EXISTS settings (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coin TEXT NOT NULL,
    window_close INTEGER NOT NULL,
    side TEXT NOT NULL,
    ticker TEXT NOT NULL,
    contracts INTEGER NOT NULL,
    entry_ticks INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    message_id INTEGER UNIQUE,
    decision TEXT CHECK(decision IN ('logged', 'skipped')),
    mode TEXT CHECK(mode IN ('FLIP', 'SURGE')),
    state TEXT NOT NULL CHECK(state IN ('reserved', 'ambiguous', 'sent')),
    sent_at REAL,
    signal_strike TEXT,
    UNIQUE(coin, window_close, side)
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY,
    coin TEXT NOT NULL,
    side TEXT NOT NULL,
    contracts INTEGER NOT NULL CHECK(contracts > 0),
    entry_ticks INTEGER NOT NULL CHECK(entry_ticks > 0 AND entry_ticks < 10000),
    gold INTEGER NOT NULL CHECK(gold IN (0, 1)),
    standard_fee INTEGER NOT NULL,
    gold_fee INTEGER NOT NULL,
    ticker TEXT,
    notes TEXT NOT NULL,
    opened_at INTEGER NOT NULL,
    alert_id INTEGER UNIQUE REFERENCES alerts(id)
);
CREATE TABLE IF NOT EXISTS exits (
    id INTEGER PRIMARY KEY,
    trade_id INTEGER NOT NULL REFERENCES trades(id),
    contracts INTEGER NOT NULL CHECK(contracts > 0),
    exit_ticks INTEGER NOT NULL CHECK(exit_ticks BETWEEN 0 AND 10000),
    settled INTEGER NOT NULL CHECK(settled IN (0, 1)),
    gold_fee INTEGER NOT NULL,
    standard_fee INTEGER NOT NULL,
    filled_at INTEGER NOT NULL,
    notes TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS exits_by_trade ON exits(trade_id);
CREATE TABLE IF NOT EXISTS interactions (
    request_id TEXT PRIMARY KEY,
    trade_id INTEGER NOT NULL REFERENCES trades(id)
);
CREATE VIEW IF NOT EXISTS positions AS
    SELECT t.id, t.coin, t.side, t.contracts, t.entry_ticks, t.gold, t.ticker,
           t.notes, t.opened_at, t.alert_id,
           t.contracts - COALESCE(SUM(e.contracts), 0) AS remaining,
           COALESCE(SUM((e.exit_ticks - t.entry_ticks) * e.contracts), 0) AS gross_ticks,
           t.gold_fee + COALESCE(SUM(e.gold_fee), 0) AS gold_cents,
           t.standard_fee + COALESCE(SUM(e.standard_fee), 0) AS standard_cents,
           MAX(e.id) AS last_exit_id, MAX(e.filled_at) AS last_exit_at
    FROM trades t LEFT JOIN exits e ON e.trade_id = t.id
    GROUP BY t.id;
"""


_SNAPSHOT_FIELDS = """
    ticker source bucket_ts observed_at seconds_remaining
    spot_ts book_ts spot_usd spot_open_usd spot_high_usd spot_low_usd spot_volume_1m
    spot_volume_24h last_size trade_side spot_bid_usd spot_ask_usd
    yes_bid_cents yes_ask_cents no_bid_cents no_ask_cents spread_cents yes_depth no_depth
    yes_open_bid_cents yes_open_ask_cents last_price_cents market_volume market_volume_1m
    open_interest quality spot_range_60s_usd spot_change_30s_usd
""".split()


async def _upgrade_dataset(conn: aiosqlite.Connection) -> None:
    """Run under the startup write lock. SQLite cannot widen a CHECK in place."""
    legacy = re.compile(r"\bcoin\s+IN\s*\(\s*'BTC'\s*,\s*'ETH'\s*\)", re.IGNORECASE)
    rebuilt = False
    for table in ("markets", "spot_windows", "spot_window_inceptions"):
        [(definition,)] = await conn.execute_fetchall(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))
        expanded = legacy.sub(_COIN_CHECK, definition)
        if definition == expanded:
            continue
        # Keep the original names so views and the large snapshots child table
        # always refer to the same parents. Restore any user indexes or triggers.
        dependents = await conn.execute_fetchall(
            "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",
            (table,),
        )
        await conn.execute(f"CREATE TEMP TABLE prior_dataset AS SELECT * FROM main.{table}")
        await conn.execute(f"DROP TABLE main.{table}")
        await conn.execute(expanded)
        await conn.execute(f"INSERT INTO main.{table} SELECT * FROM temp.prior_dataset")
        await conn.execute("DROP TABLE temp.prior_dataset")
        for (sql,) in dependents:
            await conn.execute(sql)
        rebuilt = True
    columns = {row["name"] for row in await conn.execute_fetchall("PRAGMA table_info(snapshots)")}
    for name in ("spot_range_60s_usd", "spot_change_30s_usd"):
        if name not in columns:
            await conn.execute(f"ALTER TABLE snapshots ADD COLUMN {name} REAL")
    if rebuilt and await conn.execute_fetchall("PRAGMA foreign_key_check"):
        raise aiosqlite.IntegrityError("Dataset migration would leave broken foreign keys")


def _coin(coin: str) -> str:
    coin = coin.strip().upper()
    if coin not in COINS:
        raise ValueError("Choose BTC, ETH, SOL, or XRP.")
    return coin


def _coin_side(coin: str, side: str) -> tuple[str, str]:
    side = side.strip().title()
    if side not in {"Up", "Down"}:
        raise ValueError("Choose Up or Down.")
    return _coin(coin), side


def _window_boundary(timestamp: int) -> int:
    if type(timestamp) is not int or timestamp < 0 or timestamp % 900:
        raise ValueError("Use a nonnegative UTC quarter-hour boundary in Unix seconds.")
    return timestamp


def _window_range(start_ts: int, end_ts: int) -> None:
    if _window_boundary(start_ts) > _window_boundary(end_ts):
        raise ValueError("Window end precedes start.")


def _order_fees(size: int, price: Decimal) -> tuple[int, int]:
    return int(100 * order_fee(size, price, False)), int(100 * order_fee(size, price, True))


def _exit_price(exit_cents, settled_win: bool | None) -> tuple[Decimal, bool]:
    if (exit_cents is None) == (settled_win is None):
        raise ValueError("Choose exactly one sale price or settlement outcome.")
    if settled_win is not None:
        if type(settled_win) is not bool:
            raise ValueError("Choose a winning or losing settlement.")
        return Decimal(100 if settled_win else 0), True
    return fill_price(exit_cents), False


def _position(row) -> dict:
    result = dict(row)
    result["entry_cents"] = Decimal(result.pop("entry_ticks")) * CENT
    result["gold"] = bool(result["gold"])
    result["gross"] = Decimal(result.pop("gross_ticks")).scaleb(-4)
    for tier in ("standard", "gold"):
        fees = Decimal(result.pop(f"{tier}_cents")) * CENT
        result[f"fees_{tier}"] = fees
        result[f"net_{tier}"] = result["gross"] - fees
    tier = "gold" if result["gold"] else "standard"
    result["fees"] = result[f"fees_{tier}"]
    result["net"] = result[f"net_{tier}"]
    remaining = result["remaining"]
    if remaining == 0:
        result["status"] = "closed"
    elif remaining == result["contracts"]:
        result["status"] = "open"
    else:
        result["status"] = "partial"
    return result


def _alert(row) -> dict:
    result = dict(row)
    result["entry_cents"] = Decimal(result.pop("entry_ticks")) * CENT
    return result


class Database:
    def __init__(self, path: str | Path):
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._legacy_lotto = False

    async def open(self) -> None:
        async with self._lock:
            if self._conn is not None:
                return
            if str(self.path) != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.path, timeout=10, isolation_level=None)
            conn.row_factory = aiosqlite.Row
            try:
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.executescript(SCHEMA)
                # Only this connection suspends enforcement during the table
                # rebuild. Check references before commit and enable before use.
                await conn.execute("PRAGMA foreign_keys=OFF")
                await conn.execute("BEGIN IMMEDIATE")
                await _upgrade_dataset(conn)
                columns = {row["name"] for row in await conn.execute_fetchall("PRAGMA table_info(alerts)")}
                if "signal_strike" not in columns:
                    await conn.execute("ALTER TABLE alerts ADD COLUMN signal_strike TEXT")
                if "mode" not in columns:
                    await conn.execute("ALTER TABLE alerts ADD COLUMN mode TEXT CHECK(mode IN ('FLIP','SURGE'))")
                    await conn.execute("ALTER TABLE alerts ADD COLUMN state TEXT NOT NULL DEFAULT 'ambiguous' "
                                       "CHECK(state IN ('reserved','ambiguous','sent'))")
                    await conn.execute("ALTER TABLE alerts ADD COLUMN sent_at REAL")
                    await conn.execute("UPDATE alerts SET state='sent' WHERE message_id IS NOT NULL")
                await conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS scalp_asset_window ON alerts(coin,window_close) "
                    "WHERE mode IS NOT NULL"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS alerts_rolling_delivery ON alerts(COALESCE(sent_at,window_close))"
                )
                self._legacy_lotto = bool(await self._one(
                    conn, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lotto_alerts'"
                ))
                if self._legacy_lotto:
                    await conn.execute("CREATE INDEX IF NOT EXISTS lotto_created ON lotto_alerts(created_at)")
                await conn.commit()
                await conn.execute("PRAGMA foreign_keys=ON")
            except BaseException:
                await conn.rollback()
                await conn.close()
                raise
            self._conn = conn

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    @asynccontextmanager
    async def _transaction(self, write=False):
        # aiosqlite queues individual statements. Serialize the whole transaction
        # to prevent another coroutine's operation from sharing this transaction.
        async with self._lock:
            conn = self._conn
            if conn is None:
                raise RuntimeError("Open the database before using it.")
            try:
                await conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    @staticmethod
    async def _one(conn, sql, params=()):
        async with conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def spot_window_inception(self, coin: str, requested_start: int) -> int:
        """Remember the earliest intended collector window even if the first fetch fails."""
        coin = _coin(coin)
        _window_boundary(requested_start)
        async with self._transaction(write=True) as conn:
            await conn.execute(
                """INSERT INTO spot_window_inceptions(coin,start_ts)
                   SELECT :coin,min(start_ts) FROM (
                       SELECT :start AS start_ts
                       UNION ALL SELECT min(window_start) FROM spot_windows WHERE coin=:coin
                       UNION ALL SELECT min(open_ts) FROM markets WHERE coin=:coin
                            AND open_ts>=0 AND open_ts%900=0 AND close_ts=open_ts+900
                   ) WHERE TRUE
                   ON CONFLICT(coin) DO UPDATE SET start_ts=excluded.start_ts
                   WHERE excluded.start_ts<spot_window_inceptions.start_ts""",
                {"coin": coin, "start": requested_start},
            )
            row = await self._one(conn, "SELECT start_ts FROM spot_window_inceptions WHERE coin=?", (coin,))
            return row[0]

    async def missing_window_starts(self, coin: str, start_ts: int, end_ts: int) -> list[int]:
        """Return missing quarter-hours in [start_ts, end_ts) for this Coinbase product."""
        coin = _coin(coin)
        _window_range(start_ts, end_ts)
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall(
                "SELECT window_start FROM spot_windows WHERE coin=? AND window_start>=? AND window_start<? "
                "ORDER BY window_start", (coin, start_ts, end_ts),
            )
        missing = []
        next_start = start_ts
        for row in rows:
            missing.extend(range(next_start, row[0], 900))
            next_start = row[0] + 900
        missing.extend(range(next_start, end_ts, 900))
        return missing

    async def save_spot_windows(self, coin: str, candles: list[dict]) -> None:
        """Upsert complete native Coinbase candles. Never synthesize a missing interval."""
        coin = _coin(coin)
        now = time.time()
        values = []
        for candle in candles:
            start = _window_boundary(candle["window_start"])
            if start + 900 > now:
                raise ValueError("Cannot store an unfinished quarter-hour candle.")
            prices = tuple(float(candle[k]) for k in ("spot_open", "spot_high", "spot_low", "spot_close"))
            opened, high, low, closed = prices
            if (not all(math.isfinite(p) and p > 0 for p in prices)
                    or low > min(opened, closed) or high < max(opened, closed)):
                raise ValueError("Invalid Coinbase candle OHLC.")
            values.append((start, coin, *prices))
        if values:
            async with self._transaction(write=True) as conn:
                await conn.executemany(
                    """INSERT INTO spot_windows(window_start,coin,spot_open,spot_high,spot_low,spot_close)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(window_start,coin) DO UPDATE SET
                       spot_open=excluded.spot_open, spot_high=excluded.spot_high,
                       spot_low=excluded.spot_low, spot_close=excluded.spot_close""", values,
                )

    async def resolved_market_windows(self, start_ts: int, end_ts: int) -> set[tuple[str, int]]:
        _window_range(start_ts, end_ts)
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall(
                """SELECT DISTINCT coin,open_ts FROM markets
                   WHERE open_ts>=? AND open_ts<? AND open_ts%900=0 AND close_ts=open_ts+900
                     AND (result IS NOT NULL OR status IN ('voided','canceled'))""", (start_ts, end_ts),
            )
        return {(r["coin"], r["open_ts"]) for r in rows}

    async def spot_market_gaps(self, start_ts: int, end_ts: int, limit: int = 96) -> list[int]:
        """Oldest stored spot windows lacking a terminal Kalshi contract for the same coin."""
        _window_range(start_ts, end_ts)
        if type(limit) is not int or limit < 1:
            raise ValueError("Window gap limit must be a positive integer.")
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall(
                """SELECT DISTINCT w.window_start FROM spot_windows w
                   WHERE w.window_start>=? AND w.window_start<? AND NOT EXISTS (
                       SELECT 1 FROM markets m WHERE m.coin=w.coin AND m.open_ts=w.window_start
                       AND m.close_ts=w.window_start+900
                       AND (m.result IS NOT NULL OR m.status IN ('voided','canceled'))
                   ) ORDER BY w.window_start LIMIT ?""", (start_ts, end_ts, limit),
            )
        return [row[0] for row in rows]

    async def save_dataset(self, markets: list[dict], snapshots: list[dict]) -> None:
        """Atomically import a batch. A live observation cannot overwrite a finalized result."""
        async with self._transaction(write=True) as conn:
            await conn.executemany(
                """INSERT INTO markets(ticker,coin,open_ts,close_ts,strike_usd,strike_type,status,
                       result,settlement_price_usd,settled_at,checked_at)
                   VALUES(:ticker,:coin,:open_ts,:close_ts,:strike_usd,:strike_type,:status,:result,
                       CASE WHEN :status='finalized' THEN :settlement_price_usd END,
                       CASE WHEN :status='finalized' THEN :settled_at END,:checked_at)
                   ON CONFLICT(ticker) DO UPDATE SET
                       strike_usd=coalesce(excluded.strike_usd,markets.strike_usd),
                       strike_type=coalesce(excluded.strike_type,markets.strike_type),
                       status=excluded.status, result=coalesce(excluded.result,markets.result),
                       settlement_price_usd=coalesce(excluded.settlement_price_usd,
                           CASE WHEN markets.status='finalized' THEN markets.settlement_price_usd END),
                       settled_at=coalesce(excluded.settled_at,
                           CASE WHEN markets.status='finalized' THEN markets.settled_at END),
                       -- An incomplete final listing must not reset the detail retry
                       -- clock. pending_markets advances it when claiming a lookup.
                       checked_at=CASE WHEN markets.status='finalized' AND
                           (coalesce(excluded.result,markets.result) IS NULL OR
                            coalesce(excluded.settlement_price_usd,markets.settlement_price_usd) IS NULL)
                           THEN markets.checked_at ELSE excluded.checked_at END
                   WHERE markets.status NOT IN ('finalized','voided','canceled')
                         OR excluded.status='finalized' OR excluded.status=markets.status""", markets)
            if snapshots:
                await conn.executemany(
                    f"""INSERT INTO snapshots({','.join(_SNAPSHOT_FIELDS)})
                       VALUES({','.join(':' + key for key in _SNAPSHOT_FIELDS)})
                       ON CONFLICT(ticker,source,bucket_ts) DO UPDATE SET
                       spot_usd=excluded.spot_usd,spot_ts=excluded.spot_ts,
                       spot_open_usd=excluded.spot_open_usd,spot_high_usd=excluded.spot_high_usd,
                       spot_low_usd=excluded.spot_low_usd,spot_volume_1m=excluded.spot_volume_1m,
                       book_ts=excluded.book_ts,yes_bid_cents=excluded.yes_bid_cents,
                       yes_ask_cents=excluded.yes_ask_cents,no_bid_cents=excluded.no_bid_cents,
                       no_ask_cents=excluded.no_ask_cents,spread_cents=excluded.spread_cents,
                       yes_open_bid_cents=excluded.yes_open_bid_cents,yes_open_ask_cents=excluded.yes_open_ask_cents,
                       last_price_cents=excluded.last_price_cents,market_volume_1m=excluded.market_volume_1m,
                       open_interest=excluded.open_interest,quality=excluded.quality
                       WHERE snapshots.source='history_1m' AND snapshots.quality!='ok' AND excluded.quality='ok'""",
                    ({"spot_range_60s_usd": None, "spot_change_30s_usd": None, **row} for row in snapshots))

    async def pending_markets(self, now: float) -> list:
        async with self._transaction(write=True) as conn:
            rows = await conn.execute_fetchall(
                """SELECT ticker,coin,open_ts,close_ts FROM markets
                   WHERE close_ts<=? AND (status NOT IN ('finalized','voided','canceled') OR
                         (status='finalized' AND (result IS NULL OR settlement_price_usd IS NULL)
                          AND checked_at<=?-min(86400,max(30,(?-close_ts)/2))))
                   ORDER BY checked_at, ticker LIMIT 20""", (now, now, now))
            await conn.executemany("UPDATE markets SET checked_at=? WHERE ticker=?",
                                   [(now, row["ticker"]) for row in rows])
            return rows

    async def dataset_stats(self) -> dict:
        async with self._transaction() as conn:
            counts = await self._one(conn, """SELECT count(*) contracts,count(result) labeled,
                min(open_ts) first_open,max(close_ts) last_close,
                (SELECT coalesce((max(open_ts)-min(open_ts))/900+1,0)*? - count(*) FROM (
                    SELECT DISTINCT coin,open_ts FROM markets WHERE open_ts%900=0 AND close_ts=open_ts+900
                )) missing_contract_slots
                FROM markets""", (len(COINS),))
            rows = await conn.execute_fetchall("""SELECT source,coin,count(*) AS samples,
                sum(quality='ok') AS usable, count(DISTINCT ticker) AS markets,
                max(observed_at) AS latest_observation
                FROM snapshots JOIN markets USING(ticker) GROUP BY source,coin""")
            history = await self._one(conn, """SELECT
                count(CASE WHEN paired=2 THEN 1 END) paired_history_at_5m,
                count(CASE WHEN assets=? THEN 1 END) all_assets_history_at_5m FROM (
                SELECT open_ts, count(DISTINCT coin) assets,
                    count(DISTINCT CASE WHEN coin IN ('BTC','ETH') THEN coin END) paired
                FROM markets JOIN snapshots USING(ticker)
                WHERE source='history_1m' AND observed_at=open_ts+300 AND quality='ok'
                      AND result IS NOT NULL
                GROUP BY open_ts)""", (len(COINS),))
            return {**dict(counts), **dict(history), "coverage": [dict(r) for r in rows]}

    async def get_config(self) -> dict[str, str]:
        async with self._transaction() as conn:
            return dict(await conn.execute_fetchall("SELECT name,value FROM settings"))

    async def set_config(self, values: dict) -> None:
        async with self._transaction(write=True) as conn:
            await conn.executemany(
                "INSERT INTO settings(name,value) VALUES(?,?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                [(name, str(value)) for name, value in values.items()],
            )

    async def _scalp_allowed(self, conn, coin: str, window_close: int, now: float) -> bool:
        if now >= window_close or await self._one(
            conn, "SELECT 1 FROM alerts WHERE coin=? AND window_close=? LIMIT 1", (coin, window_close)
        ):
            return False
        # A pending POST can still succeed. Until confirmed, window close is the
        # latest possible send for a live contract, including across a crash.
        cutoff = now - 900
        row = await self._one(conn, "SELECT count(*) FROM alerts WHERE COALESCE(sent_at,window_close)>?",
                              (cutoff,))
        used = row[0]
        if used < 4 and self._legacy_lotto:
            # These historical sends have no close or receipt time. They only
            # ran near the end of their current UTC quarter-hour, for BTC/ETH.
            legacy = await conn.execute_fetchall(
                "SELECT ticker,created_at FROM lotto_alerts WHERE created_at>=?", (cutoff // 900 * 900,)
            )
            for ticker, created_at in legacy:
                close = (int(created_at) // 900 + 1) * 900
                if close > cutoff:
                    used += 1
                    if close == window_close and ticker.upper().startswith(f"KX{coin}15M-"):
                        return False
        return used < 4

    async def scalp_allowed(self, coin: str, window_close: int, *, now: float | None = None) -> bool:
        coin = _coin(coin)
        async with self._transaction() as conn:
            return await self._scalp_allowed(conn, coin, window_close, time.time() if now is None else now)

    async def reserve_scalp(self, coin: str, window_close: int, side: str, ticker: str, contracts: int,
                            entry_cents, mode: str, *, strike=None, now: float | None = None) -> int | None:
        coin, side = _coin_side(coin, side)
        mode, ticker = mode.strip().upper(), ticker.strip().upper()
        if mode not in {"FLIP", "SURGE"} or not ticker:
            raise ValueError("A scalp alert needs a ticker and FLIP or SURGE mode.")
        price, size = fill_price(entry_cents), full_contracts(contracts)
        async with self._transaction(write=True) as conn:
            when = time.time() if now is None else now
            if not await self._scalp_allowed(conn, coin, window_close, when):
                return None
            async with conn.execute(
                "INSERT INTO alerts(coin,window_close,side,ticker,contracts,entry_ticks,created_at,mode,state,signal_strike) "
                "VALUES(?,?,?,?,?,?,?,?,'reserved',?)",
                (coin, window_close, side, ticker, size, int(100 * price), when, mode,
                 str(strike) if strike is not None else None),
            ) as cursor:
                return cursor.lastrowid

    async def mark_sent(self, alert_id: int, message_id: int, *, now: float | None = None) -> None:
        async with self._transaction(write=True) as conn:
            when = time.time() if now is None else now
            async with conn.execute(
                "UPDATE alerts SET sent_at=CASE WHEN message_id IS NULL THEN ? ELSE sent_at END, "
                "state='sent',message_id=? WHERE id=? AND (message_id IS NULL OR message_id=?)",
                (when, message_id, alert_id, message_id),
            ) as cursor:
                if cursor.rowcount != 1:
                    raise ValueError("Alert is missing or belongs to another message.")

    async def mark_ambiguous(self, alert_id: int) -> None:
        """Keep an uncertain send charged and permit a subsequent confirmed receipt."""
        async with self._transaction(write=True) as conn:
            await conn.execute("UPDATE alerts SET state='ambiguous' WHERE id=? AND state='reserved'",
                               (alert_id,))

    async def release_alert(self, alert_id: int) -> None:
        """Release a pending reservation only after a definitive delivery failure."""
        async with self._transaction(write=True) as conn:
            await conn.execute("DELETE FROM alerts WHERE id=? AND state='reserved' AND decision IS NULL",
                               (alert_id,))

    async def get_alert(self, alert_id: int) -> dict | None:
        async with self._transaction() as conn:
            row = await self._one(conn, "SELECT * FROM alerts WHERE id=?", (alert_id,))
            return _alert(row) if row else None

    async def alert_for_message(self, message_id: int) -> dict | None:
        async with self._transaction() as conn:
            row = await self._one(conn, "SELECT * FROM alerts WHERE message_id=?", (message_id,))
            return _alert(row) if row else None

    async def persistent_alerts(self, *, closing_after: int | None = None) -> list[dict]:
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall("SELECT * FROM alerts WHERE message_id IS NOT NULL "
                                               "AND window_close>?", (closing_after or 0,))
            return [_alert(row) for row in rows]

    async def skip_alert(self, alert_id: int) -> bool:
        async with (
            self._transaction(write=True) as conn,
            conn.execute(
                "UPDATE alerts SET decision='skipped' WHERE id=? AND decision IS NULL", (alert_id,)
            ) as cursor,
        ):
            return cursor.rowcount == 1

    async def _prior_request(self, conn, request_id):
        if request_id is None:
            return None
        row = await self._one(conn, "SELECT trade_id FROM interactions WHERE request_id=?",
                              (str(request_id),))
        return row[0] if row else None

    @staticmethod
    async def _record_request(conn, request_id, trade_id):
        if request_id is not None:
            await conn.execute("INSERT INTO interactions(request_id,trade_id) VALUES(?,?)",
                               (str(request_id), trade_id))

    @staticmethod
    async def _sell(conn, trade_id, size, price, settled, notes, timestamp):
        standard, gold = (0, 0) if settled else _order_fees(size, price)
        await conn.execute(
            "INSERT INTO exits(trade_id,contracts,exit_ticks,settled,standard_fee,gold_fee,"
            "filled_at,notes) VALUES(?,?,?,?,?,?,?,?)",
            (trade_id, size, int(price * 100), int(settled), standard, gold, timestamp, notes),
        )

    async def log_trade(self, coin, side, contracts, entry_cents, gold, *, ticker=None,
                        exit_cents=None, settled_win=None, notes="", alert_id=None,
                        request_id=None) -> int:
        coin, side = _coin_side(coin, side)
        size, price = full_contracts(contracts), fill_price(entry_cents)
        if type(gold) is not bool:
            raise ValueError("Gold tier must be true or false.")
        standard_fee, gold_fee = _order_fees(size, price)
        closing = None
        if exit_cents is not None or settled_win is not None:
            closing = _exit_price(exit_cents, settled_win)
        async with self._transaction(write=True) as conn:
            previous = await self._prior_request(conn, request_id)
            if previous is not None:
                return previous
            if alert_id is not None:
                alert = await self._one(conn, "SELECT * FROM alerts WHERE id=?", (alert_id,))
                if not alert or alert["decision"] is not None:
                    raise ValueError("This alert is missing or has already been logged or skipped.")
                if (coin, side) != (alert["coin"], alert["side"]) or (
                    ticker is not None and ticker != alert["ticker"]
                ):
                    raise ValueError("Ticker and side must match the alert.")
                ticker = alert["ticker"]
                await conn.execute("UPDATE alerts SET decision='logged' WHERE id=?", (alert_id,))
            timestamp = int(time.time())
            async with conn.execute(
                "INSERT INTO trades(coin,side,contracts,entry_ticks,gold,standard_fee,gold_fee,"
                "ticker,notes,opened_at,alert_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (coin, side, size, int(price * 100), int(gold), standard_fee, gold_fee,
                 ticker, notes, timestamp, alert_id),
            ) as cursor:
                trade_id = cursor.lastrowid
            if closing is not None:
                await self._sell(conn, trade_id, size, *closing, "", timestamp)
            await self._record_request(conn, request_id, trade_id)
            return trade_id

    async def close_trade(self, trade_id, *, exit_cents=None, settled_win=None,
                          contracts=None, notes="", request_id=None) -> int:
        price, settled = _exit_price(exit_cents, settled_win)
        async with self._transaction(write=True) as conn:
            previous = await self._prior_request(conn, request_id)
            if previous is not None:
                return previous
            row = await self._one(conn, "SELECT remaining FROM positions WHERE id=?", (trade_id,))
            if row is None or row["remaining"] == 0:
                raise ValueError("Trade is missing or already closed.")
            size = row["remaining"] if contracts is None else full_contracts(contracts)
            if size > row["remaining"]:
                raise ValueError(f"Only {row['remaining']} contracts remain open.")
            await self._sell(conn, trade_id, size, price, settled, notes, int(time.time()))
            await self._record_request(conn, request_id, trade_id)
            return trade_id

    async def get_trade(self, trade_id: int) -> dict | None:
        async with self._transaction() as conn:
            row = await self._one(conn, "SELECT * FROM positions WHERE id=?", (trade_id,))
            return _position(row) if row else None

    async def history(self, limit=10) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("History limit must be between 1 and 100.")
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall("SELECT * FROM positions ORDER BY id DESC LIMIT ?",
                                               (limit,))
            return [_position(row) for row in rows]

    async def metrics(self, *, since=None, sample=False) -> dict:
        """Position results by final close. Sample membership follows completion order."""
        start = 0 if since is None else since
        async with self._transaction() as conn:
            totals = await self._one(
                conn, """
                WITH completed AS (
                    SELECT gross_ticks,
                           100 * gold_cents AS gold_ticks,
                           100 * standard_cents AS standard_ticks,
                           100 * CASE WHEN gold THEN gold_cents ELSE standard_cents END AS fee_ticks
                    FROM positions WHERE remaining=0 AND last_exit_at>=?
                    ORDER BY last_exit_id LIMIT ?
                ), results AS (
                    SELECT *, gross_ticks - fee_ticks AS net FROM completed
                )
                SELECT COUNT(*) AS completed, COUNT(CASE WHEN net>0 THEN 1 END) AS wins,
                       COUNT(CASE WHEN net<0 THEN 1 END) AS losses,
                       SUM(gross_ticks) AS gross, SUM(fee_ticks) AS fees, SUM(net) AS net,
                       SUM(gross_ticks - standard_ticks) AS net_standard,
                       SUM(gross_ticks - gold_ticks) AS net_gold,
                       SUM(CASE WHEN net>0 THEN net END) AS winnings,
                       SUM(CASE WHEN net<0 THEN net END) AS losing
                FROM results
                """, (start, 100 if sample else -1),
            )
            open_count = await self._one(conn, "SELECT COUNT(*) FROM positions WHERE remaining>0")
            alerts = await self._one(
                conn, "SELECT COUNT(*) AS sent, COUNT(CASE WHEN decision='skipped' THEN 1 END)"
                " AS skipped FROM alerts WHERE message_id IS NOT NULL AND COALESCE(sent_at,created_at)>=?", (start,),
            )
            paid = await self._one(
                conn, "SELECT COALESCE(SUM(fee),0) FROM ("
                "SELECT CASE WHEN gold THEN gold_fee ELSE standard_fee END AS fee FROM trades "
                "WHERE opened_at>=? UNION ALL SELECT CASE WHEN t.gold THEN e.gold_fee ELSE "
                "e.standard_fee END FROM exits e JOIN trades t ON t.id=e.trade_id WHERE filled_at>=?)",
                (start, start),
            )
        count, wins, losses = totals["completed"], totals["wins"], totals["losses"]
        money = {key: Decimal(totals[key] or 0).scaleb(-4)
                 for key in ("gross", "fees", "net", "net_standard", "net_gold")}
        return {
            **money, "completed": count, "wins": wins, "losses": losses,
            "win_rate": Decimal(100 * wins) / count if count else ZERO,
            "average_winner": Decimal(totals["winnings"]).scaleb(-4) / wins if wins else ZERO,
            "average_loser": Decimal(totals["losing"]).scaleb(-4) / losses if losses else ZERO,
            "expectancy": money["net"] / count if count else ZERO,
            "open": open_count[0], "sent": alerts["sent"], "skipped": alerts["skipped"],
            "fees_paid": Decimal(paid[0]) * CENT,
        }
