"""Public quarter-hour summaries of confirmed Discord alerts."""

from collections import Counter
from datetime import datetime
from decimal import Decimal

import discord

from alerts import money, number
from market import ET, WINDOW_SECONDS
from performance import report

_EXITS = {"target": "Target", "stop": "Stop", "recross": "Strike recross", "settlement": "Settlement"}


def _scoreline(rows):
    closed, wins, rate = report._score(rows)
    if closed:
        net = money(report._total(closed, "net"), signed=True)
        parts = [f"{wins}/{len(closed)} wins ({rate})", f"**{net} net**"]
    else:
        parts = ["No closed fills"]
    counts = Counter(r["status"] for r in rows)
    for count, label in ((counts["unfilled"], "unfilled"), (report._pending(counts), "pending"),
                         (counts["unknown"], "unknown")):
        if count:
            parts.append(f"{count} {label}")
    return " · ".join(parts)


def _alert_line(row):
    side = "Yes" if row["side"] == "Up" else "No"
    entry = f"**{row['coin']} {side}** · {row['contracts']} × {number(row['maker'])}¢"
    if row["status"] == "closed":
        exit_price = number(round(Decimal(row["exit_cents"]), 2))
        reason = _EXITS[row["trigger"]]
        net = money(Decimal(row["net"]), signed=True)
        return f"{entry} → {exit_price}¢ · {reason} · **{net}**"
    if row["status"] == "open" and row["trigger"] == "settlement":
        return f"{entry} · Settlement pending"
    status = {"unfilled": "Unfilled", "unknown": "Unknown"}.get(row["status"], "Pending")
    return f"{entry} · {status}"


def build_recap(rows, day_rows, window_close) -> discord.Embed:
    """Both sets contain only the baseline at zero delay, including queued alerts."""
    start = datetime.fromtimestamp(window_close - WINDOW_SECONDS, ET)
    end = datetime.fromtimestamp(window_close, ET)
    clock = start.strftime("%H:%M %Z" if start.utcoffset() != end.utcoffset() else "%H:%M")
    embed = discord.Embed(
        title=f"Scalp performance · {start:%b %d} · {clock}–{end:%H:%M %Z}",
        description=_scoreline(rows),
        timestamp=end,
        color=discord.Color.teal(),
    )
    embed.add_field(name=f"{report._count(len(rows), 'alert')} · simulated maker orders",
                    value="\n".join(_alert_line(row) for row in rows), inline=False)
    embed.add_field(name=f"{start:%b %d} through this window · {report._count(len(day_rows), 'alert')}",
                    value=_scoreline(day_rows), inline=False)
    footer = "Baseline · 0s delay · net after estimated fees · win rate uses closed fills only"
    if any(row.get("quality") in ("gap", "sampled") for row in rows):
        footer += " · incomplete price coverage"
    embed.set_footer(text=footer)
    return embed
