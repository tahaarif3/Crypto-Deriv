"""Export completed UTC quarter-hours and their available Kalshi results as CSV."""

import argparse
import csv
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from config import collection_config
from market import DATASET_COINS, WINDOW_SECONDS

DAY_SECONDS = 86400
WINDOWS_PER_DAY = DAY_SECONDS // WINDOW_SECONDS


def recent_coverage(database, now):
    """Read a bounded set of saved rows, independent of the scanner's in-memory feeds."""
    end = int(now) // WINDOW_SECONDS * WINDOW_SECONDS
    uri = Path(database).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        completed = {coin: (windows, results) for coin, windows, results in conn.execute("""
            SELECT coin, count(*), count(kalshi_result) FROM spot_window_dataset
            WHERE window_start >= ? AND window_start < ? GROUP BY coin
        """, (end - DAY_SECONDS, end))}
        latest = dict(conn.execute("""
            SELECT coin, max(observed_at) FROM snapshots JOIN markets USING(ticker)
            WHERE source = 'live_5s' AND bucket_ts >= ? AND observed_at <= ?
            GROUP BY coin
        """, (int(now) - WINDOW_SECONDS, now)))
    return {coin: (*completed.get(coin, (0, 0)), latest.get(coin)) for coin in DATASET_COINS}


def export_windows(database, output, days=None):
    """Stream a read-only snapshot into a text file and return its data row count."""
    if days is not None and days < 1:
        raise ValueError("Choose at least one day")
    end = int(time.time()) // WINDOW_SECONDS * WINDOW_SECONDS
    start = 0 if days is None else end - days * DAY_SECONDS
    uri = Path(database).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        rows = conn.execute("""
            SELECT window_start, window_end, coin, spot_open, spot_high, spot_low, spot_close,
                   high_minus_open_usd, low_minus_open_usd, spot_direction, kalshi_ticker,
                   kalshi_strike_usd, kalshi_result, kalshi_settlement_price_usd,
                   ROUND(100.0 * (spot_close - spot_open) / spot_open, 8) AS spot_change_pct,
                   ROUND(100.0 * (spot_high - spot_low) / spot_open, 8) AS spot_range_pct
            FROM spot_window_dataset WHERE window_start >= ? AND window_end <= ?
            ORDER BY window_start, coin
        """, (start, end))
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(("start_utc", "end_utc", *(column[0] for column in rows.description[2:])))
        count = 0
        for opened, closed, *values in rows:
            writer.writerow((datetime.fromtimestamp(opened, UTC).isoformat(),
                             datetime.fromtimestamp(closed, UTC).isoformat(), *values))
            count += 1
    return count


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--database", type=Path, help="override DATABASE_PATH")
    cli.add_argument("--days", type=int, help="export the last N days of completed windows")
    args = cli.parse_args()
    if args.days is not None and args.days < 1:
        cli.error("--days must be positive")
    try:
        export_windows(args.database or collection_config()[1], sys.stdout, args.days)
    except (ValueError, OSError, sqlite3.Error) as exc:
        cli.exit(1, f"Could not export windows: {exc}\n")


if __name__ == "__main__":
    main()
