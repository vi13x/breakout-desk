from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

Side = Literal["long", "short"]
INTERVAL_MS = {"1m": 60_000, "5m": 300_000}
ZERO = Decimal("0")
ONE = Decimal("1")


def dec(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid decimal") from exc
    if not result.is_finite():
        raise ValueError("Non-finite decimal")
    return result


def jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "__dataclass_fields__"):
        return jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    return value


@dataclass(frozen=True)
class Candle:
    symbol: str
    interval: str
    start_ms: int
    end_ms: int  # Exclusive, normalized from Hyperliquid's inclusive T.
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def __post_init__(self) -> None:
        if self.interval not in INTERVAL_MS:
            raise ValueError("Unsupported interval")
        width = INTERVAL_MS[self.interval]
        if self.start_ms < 0 or self.start_ms % width or self.end_ms - self.start_ms != width:
            raise ValueError("Misaligned candle")
        values = (self.open, self.high, self.low, self.close, self.volume)
        if not all(x.is_finite() for x in values):
            raise ValueError("Non-finite OHLCV")
        if min(values[:4]) <= 0 or self.volume < 0:
            raise ValueError("Invalid OHLCV")
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("Inconsistent OHLC")
        if self.low > self.high:
            raise ValueError("Inverted range")

    @classmethod
    def from_wire(cls, row: dict) -> Candle:
        return cls(
            str(row["s"]),
            str(row["i"]),
            int(row["t"]),
            int(row["T"]) + 1,
            *(dec(row[k]) for k in ("o", "h", "l", "c", "v")),
        )


@dataclass(frozen=True)
class Quote:
    symbol: str
    timestamp_ms: int
    bid: Decimal
    ask: Decimal

    def __post_init__(self) -> None:
        if not self.bid.is_finite() or not self.ask.is_finite():
            raise ValueError("Non-finite quote")
        if self.bid <= 0 or self.ask < self.bid or self.timestamp_ms < 0:
            raise ValueError("Invalid quote")

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> Decimal:
        return (self.ask - self.bid) / self.mid * 10_000


@dataclass(frozen=True)
class Signal:
    symbol: str
    side: Side
    interval: str
    end_ms: int
    reference: Decimal
    stop: Decimal
    target: Decimal
    level: Decimal
    atr: Decimal
    strategy: str = "breakout"
    quality: int = 0
    manual_only: bool = False
    explanation: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        base = f"{self.symbol}:{self.interval}:{self.end_ms}:{self.side}"
        return (
            base
            if self.strategy == "breakout" and not self.manual_only
            else f"{base}:{self.strategy}:{'manual' if self.manual_only else 'auto'}"
        )


@dataclass(frozen=True)
class MarketRules:
    qty_step: Decimal
    min_qty: Decimal
    min_margin: Decimal
    min_notional: Decimal = ZERO


@dataclass
class Position:
    symbol: str
    side: Side
    quantity: Decimal
    entry: Decimal
    stop: Decimal
    target: Decimal
    margin: Decimal
    risk: Decimal
    opened_ms: int
    last_cost_ms: int
    entry_fee: Decimal
    signal_key: str
    funding: Decimal = ZERO
    last_bar_end_ms: int = 0

    @property
    def sign(self) -> Decimal:
        return ONE if self.side == "long" else -ONE

    def pnl(self, price: Decimal) -> Decimal:
        return (price - self.entry) * self.quantity * self.sign

    @classmethod
    def from_dict(cls, row: dict) -> Position:
        row = dict(row)
        for key in (
            "quantity",
            "entry",
            "stop",
            "target",
            "margin",
            "risk",
            "entry_fee",
            "funding",
        ):
            row[key] = dec(row[key])
        return cls(**row)


@dataclass
class Account:
    cash: Decimal
    peak_equity: Decimal
    day_start_equity: Decimal
    day: str = ""
    day_entries: int = 0
    loss_streak: int = 0
    next_entry_ms: int = 0
    halted: str = ""
    day_halted: str = ""
    clock_ms: int = 0
    positions: dict[str, Position] = field(default_factory=dict)
    marks: dict[str, Decimal] = field(default_factory=dict)

    def equity(self) -> Decimal:
        return self.cash + sum(
            (p.pnl(self.marks.get(s, p.entry)) for s, p in self.positions.items()), ZERO
        )

    @property
    def reserved_margin(self) -> Decimal:
        return sum((p.margin for p in self.positions.values()), ZERO)

    @classmethod
    def from_dict(cls, row: dict) -> Account:
        row = dict(row)
        for key in ("cash", "peak_equity", "day_start_equity"):
            row[key] = dec(row[key])
        row["marks"] = {k: dec(v) for k, v in row["marks"].items()}
        row["positions"] = {k: Position.from_dict(v) for k, v in row["positions"].items()}
        return cls(**row)
