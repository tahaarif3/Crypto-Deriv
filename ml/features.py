"""Build paired features as of minute five, without changing the collector DB."""

import argparse
import csv
import math
import sqlite3
import statistics
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from itertools import chain, groupby, pairwise
from pathlib import Path

from config import collection_config
from market import DATASET_COINS, MAX_BOOK_AGE_SECONDS, MAX_SPOT_AGE_SECONDS, SAMPLE_SECONDS, WINDOW_SECONDS

HISTORY = "history_1m"
LIVE = "live_5s"
DEFAULT_PAIR = ("BTC", "ETH")
CHECKPOINTS = (60, 120, 180, 240, 300)
META = ("open_ts", "asof_ts", "coin", "ticker", "source")
FEATURE_COLUMNS = (
    "is_eth", "utc_sin", "utc_cos", "weekend",
    "distance_bps", "return_1m_bps", "return_3m_bps", "return_4m_bps",
    "acceleration_bps", "volatility_bps", "range_bps", "above_fraction", "crossings",
    "yes_mid", "spread_cents", "mid_change_1m_cents", "mid_change_4m_cents",
    "log_open_interest", "log_volume_4m", "last_minute_volume_share",
    "peer_distance_bps", "peer_return_1m_bps", "return_gap_3m_bps",
    "same_side", "return_correlation", "yes_mid_gap",
)


def feature_columns(pair=DEFAULT_PAIR):
    """Use the second asset as the binary indicator, retaining the BTC/ETH schema."""
    if len(pair) != 2 or pair[0] == pair[1] or not set(pair).issubset(DATASET_COINS):
        raise ValueError(f"Choose two distinct assets from {', '.join(DATASET_COINS)}")
    return (f"is_{pair[1].lower()}", *FEATURE_COLUMNS[1:])


def checkpoint_rows(rows, start, source):
    """Pick the last valid observation available at each checkpoint, never the next tick."""
    chosen = []
    for offset in CHECKPOINTS:
        cutoff = start + offset
        earliest = cutoff if source == HISTORY else cutoff - SAMPLE_SECONDS
        eligible = [
            r for r in rows
            if earliest <= r["observed_at"] <= cutoff and r["quality"] == "ok"
            and r["spot_ts"] is not None and r["book_ts"] is not None
            and cutoff - MAX_SPOT_AGE_SECONDS <= r["spot_ts"] <= r["observed_at"]
            and cutoff - MAX_BOOK_AGE_SECONDS <= r["book_ts"] <= r["observed_at"]
        ]
        if not eligible:
            raise ValueError("missing or stale checkpoint")
        chosen.append(max(eligible, key=lambda r: r["observed_at"]))
    return chosen


def bps(new, old):
    return 10000 * (new / old - 1)


def coin_features(rows, source):
    strike = rows[0]["strike_usd"]
    prices = [r["spot_usd"] for r in rows]
    if any(p is None or not math.isfinite(p) or p <= 0 for p in [strike, *prices]):
        raise ValueError("invalid spot or strike")
    mids = []
    for r in rows:
        bid, ask = r["yes_bid_cents"], r["yes_ask_cents"]
        if bid is None or ask is None or not 0 <= bid < ask <= 100:
            raise ValueError("invalid quote")
        mids.append(round((bid + ask) / 2, 6))
    # Historical candles report per-minute contracts. Live sizes are cumulative.
    if source == HISTORY:
        volumes = [r["market_volume_1m"] for r in rows[1:]]
    else:
        cumulative = [r["market_volume"] for r in rows]
        if None in cumulative:
            raise ValueError("missing volume")
        volumes = [b - a for a, b in pairwise(cumulative)]
    interest = rows[-1]["open_interest"]
    if any(v is None or not math.isfinite(v) or v < 0 for v in [interest, *volumes]):
        raise ValueError("invalid volume or open interest")

    returns = [bps(b, a) for a, b in pairwise(prices)]
    above = [p >= strike if rows[0]["strike_type"] == "greater_or_equal" else p > strike for p in prices]
    total = sum(volumes)
    features = dict(
        distance_bps=bps(prices[-1], strike),
        return_1m_bps=returns[-1], return_3m_bps=bps(prices[-1], prices[-4]),
        return_4m_bps=bps(prices[-1], prices[0]),
        acceleration_bps=returns[-1] - returns[-2],
        volatility_bps=statistics.pstdev(returns), range_bps=bps(max(prices), min(prices)),
        above_fraction=sum(above) / len(above), crossings=sum(a != b for a, b in pairwise(above)),
        yes_mid=round(mids[-1] / 100, 8),
        spread_cents=round(rows[-1]["yes_ask_cents"] - rows[-1]["yes_bid_cents"], 6),
        mid_change_1m_cents=round(mids[-1] - mids[-2], 6), mid_change_4m_cents=round(mids[-1] - mids[0], 6),
        log_open_interest=math.log1p(interest), log_volume_4m=math.log1p(total),
        last_minute_volume_share=volumes[-1] / total if total else 0.0,
    )
    return features, returns, above[-1]


def paired_features(start, checkpoints, source, pair=DEFAULT_PAIR):
    """Only same-window, same-source observations enter the model inputs."""
    columns = feature_columns(pair)
    values = {coin: coin_features(checkpoints[coin], source) for coin in pair}
    left, right = (values[coin][1] for coin in pair)
    corr = statistics.correlation(left, right) if len(set(left)) > 1 and len(set(right)) > 1 else 0.0
    asof = start + CHECKPOINTS[-1]
    phase = math.tau * (asof % 86400) / 86400
    result = {}
    for coin, peer in (pair, pair[::-1]):
        own, _, side = values[coin]
        other, _, peer_side = values[peer]
        result[coin] = dict(
            {columns[0]: int(coin == pair[1])}, utc_sin=math.sin(phase), utc_cos=math.cos(phase),
            weekend=int(datetime.fromtimestamp(asof, UTC).weekday() >= 5), **own,
            peer_distance_bps=other["distance_bps"], peer_return_1m_bps=other["return_1m_bps"],
            return_gap_3m_bps=own["return_3m_bps"] - other["return_3m_bps"],
            same_side=int(side == peer_side), return_correlation=corr,
            yes_mid_gap=round(own["yes_mid"] - other["yes_mid"], 8),
        )
        if not all(math.isfinite(result[coin][name]) for name in columns):
            raise ValueError("non-finite feature")
    return result


def examples(conn, source=HISTORY, *, require_labels=True, skipped=None, pair=DEFAULT_PAIR):
    """Yield complete pairs in chronological order. Labels are attached after feature construction."""
    feature_columns(pair)  # Validate before constructing the two-asset query.
    query = """
        SELECT m.open_ts,m.coin,m.ticker,m.strike_usd,m.strike_type,
               CASE WHEN m.status='finalized' THEN m.result END AS outcome,
               s.observed_at,s.spot_ts,s.book_ts,s.quality,s.spot_usd,s.yes_bid_cents,s.yes_ask_cents,
               s.market_volume,s.market_volume_1m,s.open_interest
        FROM snapshots s JOIN markets m USING(ticker)
        WHERE s.source=? AND m.close_ts=m.open_ts+? AND m.coin IN (?,?)
          AND s.observed_at BETWEEN m.open_ts AND m.open_ts+?
        ORDER BY m.open_ts,m.coin,s.observed_at
    """
    cursor = conn.execute(query, (source, WINDOW_SECONDS, *pair, CHECKPOINTS[-1]))
    for start, group in groupby(cursor, key=lambda r: r["open_ts"]):
        by_coin = {coin: [] for coin in pair}
        for r in group:
            by_coin[r["coin"]].append(r)
        try:
            if any(len({r["ticker"] for r in rows}) != 1 for rows in by_coin.values()):
                raise ValueError("missing or ambiguous pair")
            chosen = {c: checkpoint_rows(rows, start, source) for c, rows in by_coin.items()}
            features = paired_features(start, chosen, source, pair)
            labels = {c: {"yes": 1, "no": 0}.get(rows[0]["outcome"]) for c, rows in chosen.items()}
            if require_labels and None in labels.values():
                raise ValueError("unresolved outcome")
        except ValueError as exc:
            if skipped is not None:
                skipped[str(exc)] += 1
            continue
        for coin in pair:
            yield dict(open_ts=start, asof_ts=start + CHECKPOINTS[-1], coin=coin,
                       ticker=chosen[coin][0]["ticker"], source=source, **features[coin], label_yes=labels[coin])


def export(database, output, source=HISTORY, *, require_labels=True, pair=DEFAULT_PAIR):
    if output.suffix.lower() != ".csv" or output.resolve() == database.resolve():
        raise ValueError("Choose a separate .csv output file")
    skipped = Counter()
    labels = Counter()
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = examples(conn, source, require_labels=require_labels, skipped=skipped, pair=pair)
        first = next(rows, None)
        if first is None:
            raise ValueError(f"No complete {source} pairs. Skipped windows: {dict(skipped)}")
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, (*META, *feature_columns(pair), "label_yes"))
            writer.writeheader()
            for row in chain((first,), rows):
                writer.writerow(row)
                labels[row["label_yes"]] += 1
    return labels, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--source", choices=(HISTORY, LIVE), default=HISTORY)
    parser.add_argument("--pair", nargs=2, type=str.upper, choices=DATASET_COINS, default=DEFAULT_PAIR,
                        help="two distinct assets to compare, default BTC ETH")
    parser.add_argument("--include-unlabeled", action="store_true", help="also include unresolved pairs")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    db = args.database or Path(collection_config()[1])
    pair = tuple(args.pair)
    suffix = "" if pair == DEFAULT_PAIR else "_" + "_".join(pair).lower()
    output = args.output or Path("Private") / f"features_{args.source}{suffix}.csv"
    try:
        labels, skipped = export(db, output, args.source, require_labels=not args.include_unlabeled, pair=pair)
    except (ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(f"{output}: {labels.total()} rows, {len(FEATURE_COLUMNS)} features, "
          f"{labels[1]} YES, {labels[0]} NO, {labels[None]} unresolved. Skipped windows: {dict(skipped)}")


if __name__ == "__main__":
    main()
