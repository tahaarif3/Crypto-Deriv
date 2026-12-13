"""Shared Discord alert rendering and guarded, idempotent message delivery."""

import asyncio
import csv
import io
import logging
import math
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import discord

from market import COINS, WINDOW_SECONDS, MarketRecorder


def price_report(start: datetime, end: datetime, prices: dict) -> tuple[str, bytes]:
    """Render the same two Coinbase observations in Discord and the CSV."""
    lines = [f"**15-minute Coinbase spot** · {start:%Y-%m-%d %H:%M}–{end:%H:%M} UTC"]
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(("window_start_utc", "window_end_utc", "coin", "start_usd", "end_usd",
                     "change_usd", "change_pct", "direction"))
    for coin in COINS:
        opening, closing = prices.get(coin, (None, None))
        first = money(Decimal(opening)) if opening else "N/A"
        last = money(Decimal(closing)) if closing else "N/A"
        change = pct = direction = "N/A"
        detail = "missing boundary price"
        if opening and closing:
            change = Decimal(closing) - Decimal(opening)
            pct = (change * 100 / Decimal(opening)).quantize(Decimal("0.000001"))
            direction = "Up" if change > 0 else "Down" if change < 0 else "Flat"
            detail = f"{money(change, signed=True)} ({pct:+.4f}%)"
        lines.append(f"**{coin} · {direction}**  {first} → {last} · {detail}")
        writer.writerow((start.isoformat(), end.isoformat(), coin, opening or "N/A", closing or "N/A",
                         change, pct, direction))
    return "\n".join(lines), stream.getvalue().encode()


async def upload_market_csv(client, channel_id: int, recorder: MarketRecorder) -> bool:
    rows = await recorder.db.next_price_window(recorder.ready_before)
    if not rows:
        return False
    window = rows[0]["window_start"]
    start = datetime.fromtimestamp(window, UTC)
    end = datetime.fromtimestamp(window + WINDOW_SECONDS, UTC)
    prices = {row["coin"]: (row["start_usd"], row["end_usd"]) for row in rows}
    text, data = price_report(start, end, prices)
    filename = f"BTC-ETH_{start:%Y-%m-%d_%H%M}-{end:%H%M}_UTC.csv"
    channel = client.get_partial_messageable(channel_id)
    with io.BytesIO(data) as stream:
        message = await channel.send(
            text, file=discord.File(stream, filename=filename), nonce=f"prices-{window}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    await recorder.db.confirm_price_window(window, message.id)
    recorder.upload_status = f"Sent {filename}"
    return True


async def deliver_market_csv(client, channel_id: int, recorder: MarketRecorder):
    while True:
        await recorder.ready.wait()
        recorder.ready.clear()
        try:
            await client.wait_until_ready()
            while await upload_market_csv(client, channel_id, recorder):
                pass
        except Exception as exc:
            recorder.upload_status = f"Upload failed ({type(exc).__name__}), retrying in 60s"
            logging.getLogger(__name__).exception(recorder.upload_status)
            await asyncio.sleep(60)
            recorder.ready.set()


def number(value) -> str:
    if value is None:
        return "—"
    return format(Decimal(str(value)).normalize(), "f")


def money(value, *, signed=False) -> str:
    sign = "−" if value < 0 else "+" if signed and value > 0 else ""
    whole, decimal = f"{abs(value):,.4f}".split(".")
    return f"{sign}${whole}.{decimal.rstrip('0').ljust(2, '0')}"


def timer_text(close_time: datetime, now: datetime) -> str:
    seconds = max(0, math.ceil((close_time - now).total_seconds()))
    if not seconds:
        return f"Closed {discord.utils.format_dt(close_time, 'R')}"
    minutes, seconds = divmod(seconds, 60)
    return f"**{minutes:02}:{seconds:02}** remaining · closes {discord.utils.format_dt(close_time, 'R')}"


class StaleAlert(Exception):
    """The proposed message stopped qualifying before Discord received this attempt."""


@dataclass
class AlertPost:
    route_suffix: str
    qualifies: Callable[[], bool]
    retry_ambiguous: bool
    unresolved_attempts: int = 0


# Only the alert task's message POSTs use this guard. Slash replies, clock edits
# and other HTTP calls can run concurrently on the same Discord client.
_active_post: ContextVar[AlertPost | None] = ContextVar("active_alert_post", default=None)


def traced_post(params) -> AlertPost | None:
    pending = _active_post.get()
    if pending and params.method == "POST" and params.url.path.endswith(pending.route_suffix):
        return pending
    return None


async def check_alert_headers(session, context, params):
    pending = traced_post(params)
    if pending:
        # aiohttp invokes this signal before writing the request headers, after
        # discord.py's rate-limit waits and separately for every network attempt.
        if (pending.unresolved_attempts and not pending.retry_ambiguous) or not pending.qualifies():
            raise StaleAlert
        pending.unresolved_attempts += 1


async def record_alert_response(session, context, params):
    pending = traced_post(params)
    if pending and 400 <= params.response.status < 500 and params.response.status != 408:
        # This particular POST was rejected. Older timed-out or 5xx attempts
        # are still ambiguous, even if a later retry receives a definite 4xx.
        pending.unresolved_attempts -= 1


async def post_alert(client, channel_id: int, user_id: int, *, embed: discord.Embed,
                     nonce: str, seconds_left: float, qualifies: Callable[[], bool],
                     release: Callable[[], Awaitable[None]], view=None,
                     mark_ambiguous: Callable[[], Awaitable[None]] | None = None) -> discord.Message | None:
    """Check eligibility again immediately before any actual HTTP message write."""
    if seconds_left <= 0:
        await release()
        return None
    pending = AlertPost(f"/channels/{channel_id}/messages", qualifies, retry_ambiguous=mark_ambiguous is None)
    token = _active_post.set(pending)
    try:
        async with asyncio.timeout(seconds_left):
            return await client.get_partial_messageable(channel_id).send(
                f"<@{user_id}>", embed=embed, view=view, nonce=nonce,
                allowed_mentions=discord.AllowedMentions(
                    users=[discord.Object(user_id)], roles=False, everyone=False, replied_user=False,
                ),
            )
    except BaseException as error:
        if not pending.unresolved_attempts:
            await release()
        elif mark_ambiguous:
            await mark_ambiguous()
        if isinstance(error, StaleAlert):
            return None
        raise
    finally:
        _active_post.reset(token)
