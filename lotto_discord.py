"""Discord delivery for the independent late-window strike breakout scanner."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import discord

from discord_alerts import money, number, post_alert, timer_text
from fee_engine import LottoPlan, lotto_plan
from lotto import LottoSignal, evaluate_lotto
from scanner import COINS, Market, Snapshot, distance_pct

LOG = logging.getLogger("crypto_scanner.lotto")


@dataclass(frozen=True)
class Opportunity:
    signal: LottoSignal
    plan: LottoPlan


def assess_lotto(snapshot: Snapshot, gold: bool, now: datetime) -> tuple[dict[str, Opportunity], dict[str, str]]:
    evaluation = evaluate_lotto(snapshot, now)
    reasons = dict(evaluation.reasons)
    entries = {}
    for signal in evaluation.signals:
        coin = signal.target.coin
        available = int(signal.ask_depth)
        if available < 1:
            reasons[coin] = "Less than one full contract is available at the qualifying ask."
            continue
        plan = lotto_plan(signal.ask_cents, gold, max_contracts=available)
        entries[coin] = Opportunity(signal, plan)
    return entries, reasons


def signed_dollars(value: Decimal) -> str:
    return f"{'−' if value < 0 else '+'}${number(abs(value))}"


def market_detail(snapshot: Snapshot, market: Market) -> str:
    book = market.book
    spot = snapshot.spots[market.coin]
    delta = spot.price - market.strike
    return (
        f"`{market.ticker}`\nSpot ${number(spot.price)} · strike ${number(market.strike)} · "
        f"{signed_dollars(delta)} ({distance_pct(market, spot):+.6f}%)\n"
        f"Yes bid {number(book.yes_bid)}¢ × {number(book.yes_depth)} · "
        f"ask {number(book.yes_ask)}¢ × {number(book.no_depth)}\n"
        f"No bid {number(book.no_bid)}¢ × {number(book.no_depth)} · "
        f"ask {number(book.no_ask)}¢ × {number(book.yes_depth)} · spread {number(book.spread)}¢"
    )


def lotto_embed(snapshot: Snapshot, opportunity: Opportunity, gold: bool, now: datetime) -> discord.Embed:
    signal, plan = opportunity.signal, opportunity.plan
    target, anchor = signal.target, signal.anchor
    outcome = "Yes" if signal.side == "Up" else "No"
    embed = discord.Embed(
        title=f"[LOTTO] {target.coin} {outcome} Strike Pin Breakout · {number(signal.ask_cents)}¢",
        color=discord.Color.gold(), timestamp=now,
    )
    embed.add_field(name="Window clock", value=timer_text(target.close_time, now), inline=False)
    for label, market in (("Target", target), ("Anchor", anchor)):
        embed.add_field(name=f"{label} · {market.coin}", value=market_detail(snapshot, market), inline=False)
    prices = " → ".join(f"${number(tick.price)}" for tick in signal.samples)
    embed.add_field(
        name="Strike approach",
        value=f"Four completed 5s closes · {prices}\n"
              f"{signal.speed_pct_per_second:.6f}%/s toward strike · {signal.seconds_to_strike:.1f}s to strike "
              f"at that pace. {signal.anchor_confirmation}",
        inline=False,
    )
    embed.add_field(
        name=f"Hypothetical entry · {outcome} ask",
        value=f"{plan.contracts} {'contract' if plan.contracts == 1 else 'contracts'} × "
              f"{number(plan.entry_cents)}¢ = {money(plan.principal_usd)} premium "
              f"+ {money(plan.entry_fee_usd)} estimated {'Gold' if gold else 'standard'} fees.\n"
              f"**No Stop-Loss. Maximum loss {money(plan.all_in_usd)}** (all-in risk cap $2.40).",
        inline=False,
    )
    embed.add_field(
        name="Primary plan · hold to settlement",
        value=f"At $1.00 · {money(plan.gross_payout_usd)} payout ({plan.gross_payout_multiple:.2f}× premium) · "
              f"**{money(plan.win.net, signed=True)} net** ({plan.net_roi_pct:+.1f}% on all-in cost).\n"
              f"At $0.00 · **{money(plan.loss.net, signed=True)} net**.",
        inline=False,
    )
    split_name = "Optional half exit · 50–55¢"
    if plan.split_exits:
        example = plan.split_exits[50]
        if not example.unrecovered_usd:
            split_name = "Optional free-roll · 50–55¢"
        elif not plan.split_exits[55].unrecovered_usd:
            split_name = "Optional half exit · free-roll at 55¢"
        lines = [f"If spot crosses early, sell {example.sold} and hold {example.held}."]
        for price, split in plan.split_exits.items():
            coverage = f"{money(split.unrecovered_usd)} unrecovered" if split.unrecovered_usd else "covers all-in cost"
            lines.append(f"At {price}¢ · {money(split.cash_recovered_usd)} recovered after sale fee ({coverage}) · "
                         f"net on win {money(split.win.net, signed=True)}, loss {money(split.loss.net, signed=True)}")
        split_text = "\n".join(lines)
    else:
        split_text = "One whole contract fits at the displayed ask. A half exit requires at least two."
    embed.add_field(name=split_name, value=split_text, inline=False)
    embed.set_footer(text="Coinbase spot proxy · quotes and countdown at signal time")
    return embed


class LottoDelivery:
    def __init__(self, client):
        self.client = client
        self.events = {coin: asyncio.Event() for coin in COINS}
        self.status = dict.fromkeys(COINS, "watching")

    @property
    def channel_id(self) -> int | None:
        config = self.client.config
        channel = config.lotto_channel_id
        return channel if type(channel) is int and 0 < channel < 2**64 and channel != config.channel_id else None

    def notify(self):
        for event in self.events.values():
            event.set()

    def quote(self, coin, now):
        snap = self.client.scanner.snapshot()
        entries, _ = assess_lotto(snap, self.client.config.gold, now)
        return snap, entries.get(coin)

    async def run(self, coin: str):
        delay = 2
        event = self.events[coin]
        while True:
            await event.wait()
            event.clear()
            await self.client.wait_until_ready()
            try:
                await self.send(coin)
                delay = 2
            except Exception as exc:
                LOG.exception("Lotto delivery failed for %s", coin)
                self.status[coin] = f"delivery issue ({type(exc).__name__})"
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    async def send(self, coin: str):
        channel = self.channel_id
        if channel is None:
            return
        _, candidate = self.quote(coin, datetime.now(UTC))
        if candidate is None:
            return
        ticker, side = candidate.signal.target.ticker, candidate.signal.side
        db = self.client.db
        alert_id = await db.reserve_lotto_alert(ticker, side)
        if alert_id is None:
            return
        now = datetime.now(UTC)
        try:
            snapshot, latest = self.quote(coin, now)
            if latest is None or latest.signal.target.ticker != ticker or latest.signal.side != side or self.channel_id != channel:
                await db.release_lotto_alert(alert_id)
                return
            embed = lotto_embed(snapshot, latest, self.client.config.gold, now)
        except BaseException:
            await db.release_lotto_alert(alert_id)
            raise

        def still_qualifies():
            checked_at = datetime.now(UTC)
            if self.channel_id != channel or checked_at >= latest.signal.valid_until:
                return False
            _, live = self.quote(coin, checked_at)
            return bool(live and live.signal.target.ticker == ticker and live.signal.side == side
                        and live.plan == latest.plan)

        async def mark_ambiguous():
            await db.mark_lotto_ambiguous(alert_id)
            self.status[coin] = f"{ticker} {side} delivery unconfirmed"

        message = await post_alert(
            self.client, channel, self.client.config.user_id, embed=embed, nonce=f"lotto15-{alert_id}",
            seconds_left=(latest.signal.valid_until - datetime.now(UTC)).total_seconds(), qualifies=still_qualifies,
            release=lambda: db.release_lotto_alert(alert_id),
            mark_ambiguous=mark_ambiguous,
        )
        if message is not None:
            await db.mark_lotto_sent(alert_id, message.id)
            self.status[coin] = f"{ticker} {side} delivered {discord.utils.format_dt(now, 'R')}"

    def register_command(self):
        @self.client.tree.command(name="lotto", description="Preview late-window strike breakout signals in the lotto channel.")
        async def lotto(interaction: discord.Interaction):
            if self.channel_id is None or interaction.channel_id != self.channel_id:
                await interaction.response.send_message("Open the configured lotto channel to use /lotto.", ephemeral=True)
                return
            now = datetime.now(UTC)
            snap = self.client.scanner.snapshot()
            entries, reasons = assess_lotto(snap, self.client.config.gold, now)
            embeds = [lotto_embed(snap, item, self.client.config.gold, now) for item in entries.values()]
            if embeds:
                text = "Private lotto preview. This check sends no ping."
            else:
                text = "No qualifying lotto signal. No ping.\n" + "\n".join(f"**{c}** · {reasons[c]}" for c in COINS)
            await interaction.response.send_message(text[:2000], embeds=embeds, ephemeral=True)
