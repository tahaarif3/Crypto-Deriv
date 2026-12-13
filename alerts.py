"""Shared Discord alert rendering and guarded, idempotent message delivery."""

import asyncio
import math
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import discord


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
