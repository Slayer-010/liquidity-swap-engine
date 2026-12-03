"""Domain types for liquidity routing and swap execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from uuid import UUID, uuid4


class LiquiditySource(str, Enum):
    INTERNAL = "INTERNAL"
    BINANCE = "BINANCE"
    BYBIT = "BYBIT"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    ROUTED_EXTERNAL = "ROUTED_EXTERNAL"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True, slots=True)
class QuoteRequest:
    symbol: str
    amount: float
    side: Side
    client_id: str | None = None


@dataclass(frozen=True, slots=True)
class QuoteResponse:
    quote_id: UUID
    symbol: str
    side: Side
    amount: float
    effective_price: float
    total_cost: float
    source: LiquiditySource
    spread_bps: float
    expires_at: datetime
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def is_expired(self, now: datetime | None = None) -> bool:
        ts = now or datetime.now(timezone.utc)
        return ts >= self.expires_at


@dataclass(frozen=True, slots=True)
class ExecutionOrder:
    order_id: UUID
    quote_id: UUID
    symbol: str
    side: Side
    amount: float
    limit_price: float | None
    time_in_force: str  # FOK | IOC | GTC
    source: LiquiditySource
    status: OrderStatus = OrderStatus.PENDING


@dataclass
class SwapResult:
    quote_id: UUID
    success: bool
    filled_amount: float
    average_price: float
    source: LiquiditySource
    status: OrderStatus
    external_order_id: str | None = None
    message: str = ""
    orders: list[ExecutionOrder] = field(default_factory=list)

    @staticmethod
    def failed(quote_id: UUID, message: str) -> SwapResult:
        return SwapResult(
            quote_id=quote_id,
            success=False,
            filled_amount=0.0,
            average_price=0.0,
            source=LiquiditySource.INTERNAL,
            status=OrderStatus.REJECTED,
            message=message,
        )


def new_quote_id() -> UUID:
    return uuid4()


def new_order_id() -> UUID:
    return uuid4()