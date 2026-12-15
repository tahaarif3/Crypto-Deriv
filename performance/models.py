"""Times are UTC epoch seconds. Contract prices are cents, spot and P&L are USD."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Plan:
    coin: str
    ticker: str
    side: str
    mode: str
    sent_at: float
    window_close: int
    contracts: int
    maker: Decimal
    strike: Decimal


@dataclass(frozen=True, slots=True)
class Event:
    ts: float
    kind: str
    price: Decimal
    size: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class Variant:
    name: str
    target: int = 15
    stop: int = 10
    closes: int = 0
    hold: bool = False


@dataclass(frozen=True, slots=True)
class Outcome:
    variant: str
    delay: int
    status: str
    trigger: str | None = None
    trigger_at: float | None = None
    filled_at: float | None = None
    exited_at: float | None = None
    exit_cents: Decimal | None = None
    gross: Decimal | None = None
    fees: Decimal | None = None
    net: Decimal | None = None
