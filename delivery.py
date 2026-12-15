"""Rank simultaneous signals and guard Discord delivery independently of polling."""

import asyncio
import logging
from datetime import UTC, datetime

import discord

from alerts import number, post_alert, timer_text
from market import COINS
from performance import store
from strategies import scalp

LOG = logging.getLogger("crypto_scanner.delivery")
CHANNEL_NAME = "15min-scalp"


def destination(client) -> int | None:
    """Never substitute an unrelated channel, including after a rename."""
    cfg = client.config
    if cfg.channel_id:
        channel = client.get_channel(cfg.channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.name != CHANNEL_NAME:
            return None
        if cfg.guild_id and channel.guild.id != cfg.guild_id:
            return None
    else:
        guild = client.get_guild(cfg.guild_id)
        matches = [c for c in guild.text_channels if c.name == CHANNEL_NAME] if guild else []
        if len(matches) != 1:
            return None
        channel = matches[0]
    if not channel.guild.me or channel.is_news():
        return None
    permissions = channel.permissions_for(channel.guild.me)
    if permissions.view_channel and permissions.send_messages and permissions.embed_links:
        return channel.id
    return None


def _now():
    return datetime.now(UTC)


class ScalpDelivery:
    def __init__(self, client, actions):
        self.client = client
        self.actions = actions
        self.updated = asyncio.Event()
        self.last_route = None
        self.report_at = 0
        self.warmed_up = False

    async def on_snapshot(self, snapshot):
        # Coalesce polls when Discord is busy. Never queue old prices for delivery.
        ready = [coin for coin in COINS if coin in snapshot.markets and coin in snapshot.range_60s
                 and coin in snapshot.velocity_30s and coin not in snapshot.errors]
        now = asyncio.get_running_loop().time()
        first_full = not self.warmed_up and len(ready) == len(COINS)
        if now >= self.report_at or first_full:
            LOG.info("Scalp feeds | books: %s | 60s range and 30s change ready: %s",
                     ", ".join(sorted(snapshot.markets)) or "waiting", ", ".join(ready) or "warming up")
            self.report_at = now + 300
            self.warmed_up |= first_full
        self.updated.set()

    def status(self):
        if not self.client.strategy.alerts_enabled:
            return "SURGE alerts paused. FLIP is paper-only."
        channel = destination(self.client)
        if channel is None:
            return ("Waiting for a unique #15min-scalp channel with View Channel, Send Messages and Embed Links. "
                    "FLIP is paper-only.")
        return f"Automatic alerts enabled in <#{channel}> for SURGE only. FLIP is paper-only."

    async def scan_embed(self):
        now = _now()
        snap = self.client.scanner.snapshot(now)
        embed = discord.Embed(title="15-minute scalp scan", description=self.status(), timestamp=now)
        for coin in COINS:
            result = scalp.assess(snap, coin, now, self.client.strategy.max_risk_usd)
            market, spot = snap.markets.get(coin), snap.spots.get(coin)
            lines = []
            if market:
                lines.append(f"`{market.ticker}` · {timer_text(market.close_time, now)}")
                if spot:
                    side = "Yes" if spot.price >= market.strike else "No"
                    ask = market.book.yes_ask if side == "Yes" else market.book.no_ask
                    lines.append(f"Spot ${number(spot.price)} / strike ${number(market.strike)} · "
                                 f"{side} ask {number(ask)}¢ · spread {number(market.book.spread)}¢")
            lines.append(result.reason)
            sig = result.signal
            if sig:
                if sig.mode == "FLIP":
                    lines.append("Paper-only · see /performance scope:paper.")
                elif await self.client.db.scalp_allowed(coin, sig.window_close):
                    lines.append(f"Maker {number(sig.maker_cents)}¢ · target {number(sig.target_cents)}¢ · "
                                 f"stop {number(sig.stop_cents)}¢")
                else:
                    lines.append("Alert suppressed by the per-asset or rolling limit.")
            embed.add_field(name=coin, value="\n".join(lines), inline=False)
        embed.set_footer(text="Private snapshot only · no orders or alert slots used.")
        return embed

    async def deliver_forever(self):
        await self.client.wait_until_ready()
        while True:
            await self.updated.wait()
            self.updated.clear()
            try:
                await self.process()
            except Exception:
                LOG.exception("Scalp delivery round failed")

    async def process(self):
        route = self.status()
        if self.last_route != route:
            LOG.info("%s", route)
            self.last_route = route
        channel = destination(self.client)
        if not self.client.is_ready():
            return
        now = _now()
        snapshot = self.client.scanner.snapshot(now)
        signals = []
        for coin in COINS:
            try:
                result = scalp.assess(snapshot, coin, now, self.client.strategy.max_risk_usd)
                signal = result.signal
                if signal and signal.mode == "FLIP":
                    if await store.paper_flip(self.client.db, signal, now.timestamp()):
                        LOG.info("Recorded paper FLIP %s %s", signal.ticker, signal.side)
                elif signal and signal.mode == "SURGE":
                    signals.append(signal)
            except Exception:
                LOG.exception("Could not assess %s", coin)
        if channel is None or not self.client.strategy.alerts_enabled:
            return
        for signal in sorted(signals, key=scalp.rank_key, reverse=True):
            try:
                await self.send(signal, channel)
            except Exception:
                LOG.exception("Alert delivery failed for %s", signal.ticker)

    def _current(self, proposed, channel):
        now = _now()
        client = self.client
        if (proposed.mode != "SURGE" or not client.is_ready() or not client.strategy.alerts_enabled
                or now >= proposed.valid_until
                or destination(client) != channel):
            return None
        latest = scalp.assess(client.scanner.snapshot(now), proposed.coin, now, client.strategy.max_risk_usd).signal
        if latest and all(getattr(latest, k) == getattr(proposed, k) for k in (
            "ticker", "window_close", "mode", "side", "bid_cents", "ask_cents", "maker", "sweep", "split",
            "risk_cap_usd",
        )):
            return latest
        return None

    async def send(self, proposed, channel):
        if proposed.mode != "SURGE":
            return
        db = self.client.db
        alert_id = await db.reserve_scalp(
            proposed.coin, proposed.window_close, proposed.side, proposed.ticker,
            proposed.contracts, proposed.maker_cents, proposed.mode, strike=proposed.strike,
        )
        if alert_id is None:
            return
        try:
            signal = self._current(proposed, channel)
            if not signal:
                await db.release_alert(alert_id)
                return
            embed = scalp.scalp_embed(signal, _now(), alert_id)
            view = self.actions(self.client)
        except BaseException:
            await db.release_alert(alert_id)
            raise
        try:
            message = await post_alert(
                self.client, channel, self.client.config.user_id, embed=embed,
                nonce=f"scalp15-{alert_id}", seconds_left=(signal.valid_until - _now()).total_seconds(),
                qualifies=lambda: self._current(signal, channel) is not None,
                release=lambda: db.release_alert(alert_id), view=view,
                mark_ambiguous=lambda: db.mark_ambiguous(alert_id),
            )
            if message is not None:
                await db.mark_sent(alert_id, message.id, now=message.created_at.timestamp())
                LOG.info("Delivered %s %s alert #%d", signal.ticker, signal.mode, alert_id)
        finally:
            # The single persistent handler also serves recovered and restarted alerts.
            view.stop()
