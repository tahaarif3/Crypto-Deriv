"""Transactional SQLite ledger. Prices and P&L are stored in units of $0.0001."""

import asyncio
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import aiosqlite

from fees import CENT, ZERO, fill_price, full_contracts, order_fee

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_prices (
    window_start INTEGER NOT NULL,
    coin TEXT NOT NULL,
    first_at REAL,
    start_usd TEXT,
    last_at REAL,
    end_usd TEXT,
    message_id INTEGER,
    PRIMARY KEY(window_start, coin)
);
CREATE INDEX IF NOT EXISTS unsent_prices ON market_prices(window_start) WHERE message_id IS NULL;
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
    UNIQUE(coin, window_close, side)
);
CREATE TABLE IF NOT EXISTS lotto_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('Up', 'Down')),
    created_at REAL NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('reserved', 'ambiguous', 'sent')),
    message_id INTEGER UNIQUE,
    CHECK((state='sent') = (message_id IS NOT NULL)),
    UNIQUE(ticker, side)
);
CREATE TABLE IF NOT EXISTS signal_runs (
    coin TEXT NOT NULL,
    window_close INTEGER NOT NULL,
    first_alert_id INTEGER NOT NULL UNIQUE REFERENCES alerts(id) ON DELETE CASCADE,
    observed_side TEXT CHECK(observed_side IN ('Up', 'Down')),
    started_at REAL,
    interrupted INTEGER NOT NULL CHECK(interrupted IN (0, 1)),
    PRIMARY KEY(coin, window_close)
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


def _coin_side(coin: str, side: str) -> tuple[str, str]:
    coin, side = coin.strip().upper(), side.strip().title()
    if coin not in {"BTC", "ETH"} or side not in {"Up", "Down"}:
        raise ValueError("Choose BTC or ETH and Up or Down.")
    return coin, side


def _lotto_key(ticker: str, side: str) -> tuple[str, str]:
    ticker, side = ticker.strip().upper(), side.strip().title()
    if not ticker or side not in {"Up", "Down"}:
        raise ValueError("A lotto alert needs a ticker and an Up or Down direction.")
    return ticker, side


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

    async def open(self) -> None:
        async with self._lock:
            if self._conn is not None:
                return
            if str(self.path) != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.path, timeout=10, isolation_level=None)
            conn.row_factory = aiosqlite.Row
            try:
                await conn.execute("PRAGMA foreign_keys=ON")
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.executescript(SCHEMA)
                # Existing Discord overrides in the old cheap range now describe
                # the arming observation. Move both in one atomic SQLite statement.
                await conn.execute(
                    "UPDATE OR REPLACE settings SET name=replace(name,'entry_','arm_') "
                    "WHERE name IN ('entry_min_cents','entry_max_cents') "
                    "AND CAST(value AS INTEGER) BETWEEN 18 AND 34"
                )
                # Older journals have cooldown reservations but no observed signal
                # history. A feed gap cannot establish when an opposite setup began.
                await conn.execute(
                    "INSERT OR IGNORE INTO signal_runs "
                    "(coin,window_close,first_alert_id,observed_side,started_at,interrupted) "
                    "SELECT a.coin,a.window_close,a.id,a.side,a.created_at,1 FROM alerts a "
                    "WHERE a.window_close>? AND a.id=(SELECT MIN(b.id) FROM alerts b "
                    "WHERE b.coin=a.coin AND b.window_close=a.window_close)", (time.time(),),
                )
            except BaseException:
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

    async def save_window_prices(self, rows) -> None:
        """Keep the earliest open and latest close through reconnects and restarts."""
        async with self._transaction(write=True) as conn:
            await conn.executemany(
                """
                INSERT INTO market_prices(window_start,coin,first_at,start_usd,last_at,end_usd)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(window_start,coin) DO UPDATE SET
                    first_at=CASE WHEN first_at IS NULL OR excluded.first_at<first_at
                                  THEN excluded.first_at ELSE first_at END,
                    start_usd=CASE WHEN first_at IS NULL OR excluded.first_at<first_at
                                   THEN excluded.start_usd ELSE start_usd END,
                    last_at=CASE WHEN last_at IS NULL OR excluded.last_at>=last_at
                                 THEN excluded.last_at ELSE last_at END,
                    end_usd=CASE WHEN last_at IS NULL OR excluded.last_at>=last_at
                                 THEN excluded.end_usd ELSE end_usd END
                WHERE message_id IS NULL
                """, rows,
            )

    async def next_price_window(self, before: int) -> list:
        async with self._transaction() as conn:
            return await conn.execute_fetchall(
                """SELECT window_start,coin,start_usd,end_usd FROM market_prices
                   WHERE window_start=(SELECT MIN(window_start) FROM market_prices
                                       WHERE message_id IS NULL AND window_start<?)""", (before,),
            )

    async def confirm_price_window(self, window: int, message_id: int) -> None:
        async with self._transaction(write=True) as conn:
            await conn.execute("UPDATE market_prices SET message_id=? WHERE window_start=?", (message_id, window))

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

    @staticmethod
    async def _allowed(conn, coin, window_close, side, now):
        if now >= window_close:
            return False
        rows = await conn.execute_fetchall(
            "SELECT a.side,a.created_at,r.observed_side,r.started_at,r.interrupted "
            "FROM alerts a LEFT JOIN signal_runs r ON r.first_alert_id=a.id "
            "WHERE a.coin=? AND a.window_close=?",
            (coin, window_close),
        )
        if not rows:
            return True
        first = rows[0]
        return (len(rows) == 1 and first["side"] != side and first["observed_side"] == side
                and first["interrupted"] == 0 and first["started_at"] is not None
                and first["created_at"] + 240 < first["started_at"] <= now)

    async def observe_signal(self, window_close: int | None, coin: str | None = None,
                             side: str | None = None, *, now: float | None = None) -> None:
        """Record transitions for coins with an alert. Unknown data never resets a run.

        A synchronized no-match supplies the window and omits coin/side. A feed
        outage or process startup supplies no window. After a gap, a changed
        side has unknown onset until it clears and reappears on reliable data.
        """
        if (coin is None) != (side is None) or (coin is not None and window_close is None):
            raise ValueError("A signal requires a window, coin, and side together.")
        if coin is not None:
            coin, side = _coin_side(coin, side)
        when = time.time() if now is None else now
        async with self._transaction(write=True) as conn:
            if window_close is None:
                await conn.execute(
                    "UPDATE signal_runs SET interrupted=1 WHERE window_close>? AND interrupted=0",
                    (when,),
                )
                return
            await conn.executemany(
                """UPDATE signal_runs SET
                    started_at=CASE WHEN observed_side IS :side THEN started_at
                                    WHEN interrupted THEN NULL ELSE :now END,
                    observed_side=:side, interrupted=0
                   WHERE coin=:coin AND window_close=:window
                     AND (observed_side IS NOT :side OR interrupted=1)""",
                [{"now": when, "window": window_close, "coin": name,
                  "side": side if name == coin else None} for name in ("BTC", "ETH")],
            )

    async def alert_allowed(self, coin, window_close, side, *, now=None) -> bool:
        coin, side = _coin_side(coin, side)
        async with self._transaction() as conn:
            return await self._allowed(conn, coin, window_close, side,
                                       time.time() if now is None else now)

    async def reserve_alert(self, coin, window_close, side, ticker, contracts, entry_cents,
                            *, now=None) -> int | None:
        coin, side = _coin_side(coin, side)
        price = fill_price(entry_cents)
        size = full_contracts(contracts)
        async with self._transaction(write=True) as conn:
            timestamp = time.time() if now is None else now
            if not await self._allowed(conn, coin, window_close, side, timestamp):
                return None
            async with conn.execute(
                "INSERT INTO alerts(coin,window_close,side,ticker,contracts,entry_ticks,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (coin, window_close, side, ticker, size, int(100 * price), timestamp),
            ) as cursor:
                alert_id = cursor.lastrowid
            await conn.execute(
                "INSERT INTO signal_runs(coin,window_close,first_alert_id,observed_side,started_at,"
                "interrupted) VALUES(?,?,?,?,?,0) ON CONFLICT(coin,window_close) DO NOTHING",
                (coin, window_close, alert_id, side, timestamp),
            )
            return alert_id

    async def mark_sent(self, alert_id: int, message_id: int) -> None:
        async with (
            self._transaction(write=True) as conn,
            conn.execute(
                "UPDATE alerts SET message_id=? WHERE id=? AND (message_id IS NULL OR message_id=?)",
                (message_id, alert_id, message_id),
            ) as cursor,
        ):
            if cursor.rowcount != 1:
                raise ValueError("Alert is missing or belongs to another message.")

    async def release_alert(self, alert_id: int) -> None:
        """Release only a reservation whose delivery definitely failed."""
        async with self._transaction(write=True) as conn:
            await conn.execute("DELETE FROM alerts WHERE id=? AND message_id IS NULL "
                               "AND decision IS NULL", (alert_id,))

    async def lotto_alert_allowed(self, ticker: str, side: str) -> bool:
        key = _lotto_key(ticker, side)
        async with self._transaction() as conn:
            row = await self._one(conn, "SELECT 1 FROM lotto_alerts WHERE ticker=? AND side=?", key)
            return row is None

    async def reserve_lotto_alert(self, ticker: str, side: str) -> int | None:
        """Keep the lotto reservation across crashes and uncertain delivery outcomes."""
        key = _lotto_key(ticker, side)
        async with (
            self._transaction(write=True) as conn,
            conn.execute(
                "INSERT INTO lotto_alerts(ticker,side,created_at,state) VALUES(?,?,?,'reserved') "
                "ON CONFLICT(ticker,side) DO NOTHING", (*key, time.time()),
            ) as cursor,
        ):
            return cursor.lastrowid if cursor.rowcount == 1 else None

    async def mark_lotto_sent(self, alert_id: int, message_id: int) -> None:
        async with (
            self._transaction(write=True) as conn,
            conn.execute(
                "UPDATE lotto_alerts SET state='sent',message_id=? "
                "WHERE id=? AND (message_id IS NULL OR message_id=?)",
                (message_id, alert_id, message_id),
            ) as cursor,
        ):
            if cursor.rowcount != 1:
                raise ValueError("Lotto reservation is missing or already linked to a different message.")

    async def mark_lotto_ambiguous(self, alert_id: int) -> None:
        async with self._transaction(write=True) as conn:
            await conn.execute("UPDATE lotto_alerts SET state='ambiguous' "
                               "WHERE id=? AND state='reserved'", (alert_id,))

    async def release_lotto_alert(self, alert_id: int) -> None:
        """Call only after a definitive rejection or a cancellation before the POST."""
        async with self._transaction(write=True) as conn:
            await conn.execute("DELETE FROM lotto_alerts WHERE id=? AND state='reserved'", (alert_id,))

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
                " AS skipped FROM alerts WHERE message_id IS NOT NULL AND created_at>=?", (start,),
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
