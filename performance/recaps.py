"""Send a single, silent recap per alerted contract window and edit pending results."""

import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime

import discord

from market import ET, WINDOW_SECONDS
from performance.recap_embed import build_recap

LOG = logging.getLogger("crypto_scanner.recaps")
CHANNEL_NAME = "15min-performance"
GRACE = 30  # Allow the final trade pages and quotes to reach the tracker.
REFRESH = 30


def destination(client):
    """Restrict reports to a unique, writable text channel in the scanner's server."""
    cfg = client.config
    if cfg.channel_id:
        scalp = client.get_channel(cfg.channel_id)
        if not isinstance(scalp, discord.TextChannel) or scalp.name != "15min-scalp":
            return None
        guild = scalp.guild
        if cfg.guild_id and guild.id != cfg.guild_id:
            return None
    else:
        guild = client.get_guild(cfg.guild_id)
    if not guild or not guild.me:
        return None
    channels = [c for c in guild.text_channels if c.name == CHANNEL_NAME]
    if len(channels) != 1 or channels[0].is_news():
        return None
    channel = channels[0]
    perms = channel.permissions_for(guild.me)
    if perms.view_channel and perms.send_messages and perms.embed_links:
        return channel
    return None


def status(client):
    channel = destination(client)
    if channel:
        return f"<#{channel.id}> · one silent recap after each window with a Discord alert."
    return ("Waiting for one #15min-performance text channel in the scanner server "
            "with View Channel, Send Messages and Embed Links.")


async def setup(db, now):
    async with db._transaction(write=True) as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS performance_recaps (
                window_close INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL,
                attempted_at REAL NOT NULL, message_id INTEGER, digest TEXT,
                pending INTEGER NOT NULL DEFAULT 1
            )
        """)
        # Start with the window in progress. Never dump the historical ledger on first run.
        first = ((int(now) - GRACE) // WINDOW_SECONDS + 1) * WINDOW_SECONDS
        await conn.execute("INSERT OR IGNORE INTO perf_meta VALUES('first_recap',?)", (first,))


async def _due(db, now):
    latest = (int(now) - GRACE) // WINDOW_SECONDS * WINDOW_SECONDS
    async with db._transaction() as conn:
        rows = await conn.execute_fetchall("""
            SELECT DISTINCT a.window_close
            FROM alerts a
            WHERE a.window_close=? AND a.window_close >= (SELECT value FROM perf_meta WHERE name='first_recap')
              AND a.mode IN ('SURGE','FLIP') AND a.state='sent'
              AND a.message_id IS NOT NULL AND a.sent_at IS NOT NULL
            UNION
            SELECT window_close FROM performance_recaps
            WHERE pending=1 AND message_id IS NOT NULL AND window_close BETWEEN ? AND ?
            ORDER BY window_close DESC
        """, (latest, now - 90000, latest))
    return [r[0] for r in rows]


async def _snapshot(db, close):
    day = datetime.fromtimestamp(close - WINDOW_SECONDS, ET).replace(hour=0, minute=0, second=0, microsecond=0)
    async with db._transaction() as conn:
        previous = await db._one(conn, "SELECT * FROM performance_recaps WHERE window_close=?", (close,))
        # Anchor on actual Discord receipts, even if the replay worker is still catching up.
        rows = await conn.execute_fetchall("""
            SELECT a.window_close, a.coin, a.side, a.contracts, a.entry_ticks/100.0 AS maker,
                   s.quality, r.status, r.trigger, r.exit_cents, r.net
            FROM alerts a LEFT JOIN perf_signals s ON s.alert_id=a.id
            LEFT JOIN perf_results r ON r.signal_id=s.id AND r.variant='baseline' AND r.delay=0
            WHERE a.window_close>? AND a.window_close<=? AND a.mode IN ('SURGE','FLIP')
              AND a.state='sent' AND a.message_id IS NOT NULL AND a.sent_at IS NOT NULL
            ORDER BY a.sent_at, a.id
        """, (day.timestamp(), close))
    return previous, [dict(r) for r in rows]


async def _recover(channel, client, embed):
    # A crash between Discord's receipt and the SQLite commit can leave an uncertain POST.
    async for msg in channel.history(limit=100, after=embed.timestamp):
        if (msg.author.id == client.user.id and msg.embeds and msg.embeds[0].title == embed.title
                and msg.embeds[0].timestamp == embed.timestamp):
            return msg
    return None


async def _publish(client, channel, close, now):
    db = client.db
    previous, day = await _snapshot(db, close)
    rows = [r for r in day if r["window_close"] == close]
    if not rows or (previous and channel.id != previous["channel_id"]):
        return
    embed = build_recap(rows, day, close)
    digest = hashlib.sha256(json.dumps(embed.to_dict(), sort_keys=True).encode()).hexdigest()
    if previous and previous["digest"] in (digest, "deleted"):
        return
    mentions = discord.AllowedMentions.none()
    message_id = previous["message_id"] if previous else None
    if previous and not message_id:
        if now - previous["attempted_at"] < REFRESH:
            return
        message = await _recover(channel, client, embed)
        if message:
            message_id = message.id
    if message_id:
        try:
            await channel.get_partial_message(message_id).edit(embed=embed, allowed_mentions=mentions)
        except discord.NotFound:
            # Respect intentional deletion, including on subsequent polls.
            digest = "deleted"
    else:
        async with db._transaction(write=True) as conn:
            async with conn.execute("""
                INSERT INTO performance_recaps(window_close,channel_id,attempted_at) VALUES(?,?,?)
                ON CONFLICT(window_close) DO UPDATE SET attempted_at=excluded.attempted_at
                WHERE performance_recaps.message_id IS NULL AND performance_recaps.channel_id=excluded.channel_id
                  AND performance_recaps.attempted_at<=?
            """, (close, channel.id, now, now-REFRESH)) as cursor:
                if cursor.rowcount != 1:
                    return
        message = await channel.send(embed=embed, allowed_mentions=mentions, silent=True,
                                     nonce=f"scalp-recap-{close}")
        message_id = message.id
    pending = digest != "deleted" and any(r["status"] in (None, "open", "waiting") for r in day)
    async with db._transaction(write=True) as conn:
        await conn.execute("""
            UPDATE performance_recaps SET message_id=?,digest=?,pending=?
            WHERE window_close=? AND channel_id=?
        """, (message_id, digest, int(pending), close, channel.id))
    LOG.info("Performance recap for %d, message %d, pending=%s", close, message_id, pending)


async def tick(client, now):
    channel = destination(client)
    if not channel:
        return
    for close in await _due(client.db, now):
        if not client.is_ready() or destination(client) != channel:
            return
        try:
            await _publish(client, channel, close, now)
        except Exception:
            LOG.exception("Will retry performance recap for %d", close)


async def run(client):
    last = None
    while True:
        try:
            await client.wait_until_ready()
            route = status(client)
            if route != last:
                LOG.info("%s", route)
                last = route
            await tick(client, time.time())
        except Exception:
            LOG.exception("Performance recaps will retry")
        await asyncio.sleep(REFRESH - time.time() % REFRESH)
