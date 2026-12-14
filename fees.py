"""Kalshi alert estimates and the Robinhood manual journal. Prices are in cents, monetary results in USD."""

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


def kalshi_taker_fee(price_cents: Number) -> Decimal:
    """Conservative single-contract estimate in USD, rounded up to a cent."""
    p = fill_price(price_cents) * CENT
    return (Decimal("0.07") * p * (1 - p)).quantize(CENT, rounding=ROUND_CEILING)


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
