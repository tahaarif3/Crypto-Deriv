"""Private Eastern-time summaries of modeled scalp results. No journal joins."""

import asyncio
import csv
import io
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

import discord
from discord import app_commands

from alerts import money
from market import ET
from performance import engine, store


def bounds(period, now):
    midnight = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "yesterday":
        return midnight - timedelta(days=1), midnight
    if period == "week":
        return midnight - timedelta(days=6), midnight + timedelta(days=1)
    if period != "today":
        raise ValueError("Choose today, yesterday or week.")
    return midnight, midnight + timedelta(days=1)


def _rate(wins, n):
    return f"{100 * wins / n:.1f}%" if n else "—"


def _total(rows, field):
    return sum((Decimal(r[field]) for r in rows), Decimal(0))


def _score(rows):
    closed = [r for r in rows if r["status"] == "closed"]
    wins = sum(Decimal(r["net"]) > 0 for r in closed)
    return closed, wins, _rate(wins, len(closed))


def _line(label, rows):
    closed, wins, rate = _score(rows)
    missed = sum(r["status"] == "unfilled" for r in rows)
    net = money(_total(closed, "net"), signed=True) if closed else "—"
    return f"**{label}** · {wins}/{len(closed)} wins ({rate}) · {net} net · {missed} unfilled"


def _summary(rows, delay):
    closed, wins, rate = _score(rows)
    counts = Counter(r["status"] for r in rows)
    fills = sum(r["filled_at"] is not None for r in rows)
    pending = counts[None] + counts["waiting"] + counts["open"]
    lines = [f"**{len(rows)} signals** · {fills} fills · {counts['unfilled']} unfilled · "
             f"{pending} pending · {counts['unknown']} unknown"]
    if closed:
        losses = sum(Decimal(r["net"]) < 0 for r in closed)
        flat = len(closed) - wins - losses
        lines.append(f"**{rate} profitable** · {wins} wins / {losses} losses / {flat} flat")
        lines.append(f"Gross {money(_total(closed, 'gross'), signed=True)} · "
                     f"fees {money(_total(closed, 'fees'))} · **net {money(_total(closed, 'net'), signed=True)}**")
    else:
        lines.append("No closed paper fills yet.")
    return "\n".join(lines)


def build_embed(rows, start, end, delay, now):
    label = f"{start:%b %d}" if (end - start).days == 1 else f"{start:%b %d}–{end-timedelta(days=1):%b %d}"
    embed = discord.Embed(title=f"Scalp performance · {label} ET", timestamp=now, color=discord.Color.teal())
    base = [r for r in rows if r["variant"] in (None, "baseline")]
    selected = [r for r in base if r["delay"] in (None, delay)]
    embed.description = f"Simulated maker entries · {delay}s delay · Discord alerts"
    if not selected:
        embed.add_field(name="No signals", value="No confirmed alerts for this selection.", inline=False)
        return embed
    embed.add_field(name="Modeled fills", value=_summary(selected, delay), inline=False)
    triggers = Counter(r["trigger"] for r in selected)
    target, stopped, crossed = (triggers[t] for t in ("target", "stop", "recross"))
    settled = [r for r in selected if r["settlement"] in ("yes", "no")]
    right = sum((r["side"] == "Up") == (r["settlement"] == "yes") for r in settled)
    embed.add_field(name="Signal outcomes · even if unfilled",
                    value=f"{target} targets first · {stopped} stops · {crossed} strike recrosses\n"
                          f"Correct settlement direction {right}/{len(settled)} ({_rate(right, len(settled))})",
                    inline=False)
    modes = [_line(mode, [r for r in selected if r["mode"] == mode])
             for mode in ("SURGE", "FLIP") if any(r["mode"] == mode for r in selected)]
    embed.add_field(name="By mode · wins / closed fills", value="\n".join(modes), inline=False)
    embed.add_field(name="Order delay · same signals", value="\n".join(
        _line(f"{d}s", [r for r in base if r["delay"] in (None, d)]) for d in engine.DELAYS), inline=False)
    counts = Counter(r["quality"] for r in selected)
    labels = {"live": "live", "sampled": "5s estimates", "archive": "archived replay",
              "gap": "spot gaps", "pending": "queued", "missing": "missing evidence"}
    coverage = " · ".join(f"{n} {labels.get(k, k)}" for k, n in sorted(counts.items()))
    retrying = sum(r["failures"] > 0 for r in selected)
    if retrying:
        coverage += f" · {retrying} retrying"
    if counts["sampled"] or counts["gap"]:
        coverage += "\nSampled or incomplete feeds can miss brief moves and blur short delays."
    embed.add_field(name="Data coverage", value=coverage, inline=False)
    embed.set_footer(text="Paper only · public trades and quotes cannot prove fills · conservative Kalshi fees")
    return embed


def csv_bytes(rows):
    output = io.StringIO(newline="")
    columns = ("id", "alert_id", "coin", "ticker", "side", "mode", "sent_at", "contracts", "maker",
               "variant", "delay", "quality", "status", "trigger", "trigger_at", "filled_at", "exited_at",
               "exit_cents", "gross", "fees", "net", "settlement")
    writer = csv.writer(output)
    writer.writerow([{"id": "signal_id", "maker": "maker_cents", "delay": "delay_seconds",
                      "gross": "gross_usd", "net": "net_usd", "fees": "fees_usd"}.get(k,
                      k + "_et" if k.endswith("_at") else k) for k in columns])
    for r in rows:
        writer.writerow([datetime.fromtimestamp(r[k], ET).isoformat() if k.endswith("_at") and r[k] is not None
                         else r[k] for k in columns])
    return output.getvalue().encode("utf-8")


def register(bot):
    @bot.tree.command(description="Review simulated scalp fills, fees, exits and entry delays privately.")
    @app_commands.describe(period="Eastern calendar dates. Week includes today and the previous six days.",
                           delay="Seconds before placing the simulated maker order",
                           export="Attach all simulated outcomes and delays as a private CSV")
    async def performance(interaction: discord.Interaction,
                          period: Literal["today", "yesterday", "week"] = "today",
                          delay: Literal[0, 2, 5, 10] = 0, export: bool = False):
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(ET)
        start, end = bounds(period, now)
        await store.sync_alerts(bot.db)
        rows = await store.results(bot.db, start.timestamp(), end.timestamp())
        embed = build_embed(rows, start, end, delay, now)
        if export and rows:
            payload = await asyncio.to_thread(csv_bytes, rows)
            with io.BytesIO(payload) as data:
                await interaction.followup.send(embed=embed, ephemeral=True, file=discord.File(
                    data, filename=f"scalp-performance-{start:%Y-%m-%d}-{period}.csv"))
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)
