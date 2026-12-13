"""Robinhood order-level fee model. Prices are in cents, monetary results in USD."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation

Number = Decimal | int | str | float
CENT = Decimal("0.01")
ZERO = Decimal(0)


def decimal_value(value: Number) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Expected a decimal number.") from exc
    if not result.is_finite():
        raise ValueError("Expected a finite number.")
    return result


def fill_price(price_cents: Number) -> Decimal:
    price = decimal_value(price_cents)
    if not ZERO < price < 100:
        raise ValueError("Order prices must be greater than 0¢ and below 100¢.")
    if price != price.quantize(CENT):
        raise ValueError("Use at most two decimal places in a price expressed in cents.")
    return price


def full_contracts(contracts: int) -> int:
    if type(contracts) is not int or not 1 <= contracts <= 2_147_483_647:
        raise ValueError("Enter a positive whole number of contracts (up to 2,147,483,647).")
    return contracts


def order_fee(contracts: int, price_cents: Number, gold: bool) -> Decimal:
    """One executed buy or sell order: exchange fee plus capped, rounded commission."""
    size = full_contracts(contracts)
    price = fill_price(price_cents) * CENT
    if type(gold) is not bool:
        raise ValueError("Gold tier must be true or false.")
    rate = Decimal("0.05") if gold else Decimal("0.10")
    commission = (rate * price * (1 - price) * size).quantize(CENT, rounding=ROUND_CEILING)
    return CENT * size + min(CENT * size, commission)


def position_size(entry_cents: Number, max_risk_usd: Number, gold: bool) -> int:
    price = fill_price(entry_cents)
    cap = decimal_value(max_risk_usd)
    if cap <= 0:
        raise ValueError("The risk cap must be positive.")
    for size in (8, 6, 4):
        if price * CENT * size + order_fee(size, price, gold) <= cap:
            return size
    return 0


@dataclass(frozen=True)
class Pnl:
    gross: Decimal
    fees: Decimal

    @property
    def net(self) -> Decimal:
        return self.gross - self.fees


def settlement_price(price_cents: Number) -> Decimal:
    price = decimal_value(price_cents)
    if price not in (0, 100):
        raise ValueError("Settlement value must be 0¢ or 100¢.")
    return price


def trade_pnl(contracts: int, entry_cents: Number, exit_cents: Number, gold: bool,
              *, settlement: bool = False) -> Pnl:
    entry = fill_price(entry_cents)
    exit_price = settlement_price(exit_cents) if settlement else fill_price(exit_cents)
    fees = order_fee(contracts, entry, gold)
    if not settlement:
        fees += order_fee(contracts, exit_price, gold)
    return Pnl((exit_price - entry) * CENT * contracts, fees)


@dataclass(frozen=True)
class Plan:
    contracts: int
    entry_cents: Decimal
    entry_fee_usd: Decimal
    all_in_usd: Decimal
    targets: dict[int, Pnl]
    stop_cents: Decimal
    stop_pnl: Pnl
    hybrid_win: Pnl
    hybrid_loss: Pnl
    anchor_probability: Decimal
    settlement_ev_usd: Decimal
    convergence_pnl: Pnl

    @property
    def target_cents(self) -> Decimal:
        return self.entry_cents + 17

    @property
    def target_pnl(self) -> Pnl:
        return self.targets[17]


@dataclass(frozen=True)
class PlanDecision:
    plan: Plan | None
    reason: str


def invalidation_price(entry_cents: Number, remaining_seconds: Number,
                       spread_cents: Number) -> Decimal:
    """One spread plus a 1–7¢ time cushion, rounded up to a whole-cent distance."""
    entry = fill_price(entry_cents)
    remaining = decimal_value(remaining_seconds)
    spread = decimal_value(spread_cents)
    if not 0 < spread <= 2:
        raise ValueError("Invalidation requires an executable spread above 0¢ and at most 2¢.")
    time_fraction = max(ZERO, min(Decimal(1), (remaining - 240) / 570))
    distance = (1 + spread + 6 * time_fraction).to_integral_value(rounding=ROUND_CEILING)
    return fill_price(entry - distance)


def execution_plan(entry_cents: Number, max_risk_usd: Number, gold: bool, *,
                   anchor_bid_cents: Number, spread_cents: Number, bid_depth: Number,
                   remaining_seconds: Number) -> PlanDecision:
    """Price the hypothetical order with one synchronized set of live quotes.

    Conditional settlement EV assumes the target side is worth the same as
    the corresponding anchor bid. It does not model the odds of a scalp fill.
    """
    entry = fill_price(entry_cents)
    spread = decimal_value(spread_cents)
    remaining = decimal_value(remaining_seconds)
    if remaining < 240:
        return PlanDecision(None, "Less than 240 seconds remain before settlement.")
    if not 0 < spread <= 2:
        return PlanDecision(None, f"Target spread {spread:g}¢ fails the 0 < spread ≤ 2¢ exit gate.")
    size = position_size(entry, max_risk_usd, gold)
    if not size:
        return PlanDecision(None, f"Four full contracts with entry fees exceed the ${max_risk_usd} cap.")
    depth = decimal_value(bid_depth)
    if depth < size:
        return PlanDecision(None, f"Exit bid depth {depth:g} is below the {size}-contract position.")
    entry_fee = order_fee(size, entry, gold)
    all_in = size * entry * CENT + entry_fee
    anchor_bid = fill_price(anchor_bid_cents)
    anchor_probability = anchor_bid * CENT
    ev = size * anchor_probability - all_in
    if ev <= 0:
        return PlanDecision(None, f"Conditional settlement EV {ev:+.4f} USD after entry fees must be positive.")
    convergence = trade_pnl(size, entry, anchor_bid, gold)
    if convergence.net <= 0:
        return PlanDecision(None, f"Net convergence value {convergence.net:+.4f} USD at the "
                            f"{anchor_bid:g}¢ anchor bid must be positive after both order fees.")
    targets = {offset: trade_pnl(size, entry, entry + offset, gold) for offset in range(16, 20)}
    stop = invalidation_price(entry, remaining, spread)
    stop_pnl = trade_pnl(size, entry, stop, gold)
    half = size // 2
    sale = entry + 17
    hybrid_fees = entry_fee + order_fee(half, sale, gold)
    gross_if_loss = (half * sale - size * entry) * CENT
    plan = Plan(size, entry, entry_fee, all_in, targets, stop, stop_pnl,
                Pnl(gross_if_loss + half, hybrid_fees), Pnl(gross_if_loss, hybrid_fees),
                anchor_probability, ev, convergence)
    return PlanDecision(plan, "Exit depth covers the position. Conditional settlement EV and "
                        "net convergence value are positive.")


LOTTO_MAX_RISK_USD = Decimal("2.40")


@dataclass(frozen=True)
class LottoSplit:
    sold: int
    held: int
    sale_fee_usd: Decimal
    cash_recovered_usd: Decimal
    unrecovered_usd: Decimal
    win: Pnl
    loss: Pnl


@dataclass(frozen=True)
class LottoPlan:
    contracts: int
    entry_cents: Decimal
    principal_usd: Decimal
    entry_fee_usd: Decimal
    all_in_usd: Decimal
    gross_payout_usd: Decimal
    gross_payout_multiple: Decimal
    net_roi_pct: Decimal
    win: Pnl
    loss: Pnl
    split_exits: dict[int, LottoSplit]


def lotto_plan(entry_cents: Number, gold: bool, *, max_contracts: int | None = None) -> LottoPlan:
    """Model one whole-contract buy and fee-free settlement under the fixed $2.40 cap."""
    entry = fill_price(entry_cents)
    cost_per_contract = entry * CENT
    # The fixed exchange fee alone bounds the search, including sub-cent quotes.
    size = int(LOTTO_MAX_RISK_USD / (cost_per_contract + CENT))
    if max_contracts is not None:
        if type(max_contracts) is not int or max_contracts < 1:
            raise ValueError("The executable ask must cover at least one whole contract.")
        size = min(size, max_contracts)
    while True:
        entry_fee = order_fee(size, entry, gold)
        principal = size * cost_per_contract
        all_in = principal + entry_fee
        if all_in <= LOTTO_MAX_RISK_USD:
            break
        size -= 1

    payout = Decimal(size)
    win = Pnl(payout - principal, entry_fee)
    loss = Pnl(-principal, entry_fee)
    sold = size // 2
    held = size - sold
    exits = {}
    split_prices = (50, 55) if sold else ()
    for price in split_prices:
        proceeds = sold * price * CENT
        sale_fee = order_fee(sold, price, gold)
        recovered = proceeds - sale_fee
        total_fees = entry_fee + sale_fee
        exits[price] = LottoSplit(
            sold=sold, held=held, sale_fee_usd=sale_fee,
            cash_recovered_usd=recovered, unrecovered_usd=max(ZERO, all_in - recovered),
            win=Pnl(proceeds + held - principal, total_fees),
            loss=Pnl(proceeds - principal, total_fees),
        )
    return LottoPlan(
        contracts=size, entry_cents=entry, principal_usd=principal, entry_fee_usd=entry_fee,
        all_in_usd=all_in, gross_payout_usd=payout, gross_payout_multiple=payout / principal,
        net_roi_pct=100 * win.net / all_in, win=win, loss=loss, split_exits=exits,
    )
