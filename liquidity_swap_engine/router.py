"""Async liquidity router: depth quotes, TTL cache, smart execution."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID

from .exchanges.ccxt_client import ExchangeClient, OrderBookSnapshot
from .rate_limit import RateLimitState, backoff_on_weight
from .types import (
    ExecutionOrder,
    LiquiditySource,
    OrderStatus,
    QuoteResponse,
    Side,
    SwapResult,
    new_order_id,
    new_quote_id,
)

QUOTE_TTL_SECONDS = 10
DEFAULT_SPREAD_BPS = 8.0


@dataclass
class DepthFill:
    average_price: float
    total_quantity: float
    total_cost: float


@dataclass
class LiquidityRouter:
    """Compare venue depth, quote with spread, route swaps with slippage guards."""

    binance: ExchangeClient
    bybit: ExchangeClient
    spread_bps: float = DEFAULT_SPREAD_BPS
    quote_ttl: timedelta = field(default_factory=lambda: timedelta(seconds=QUOTE_TTL_SECONDS))
    internal_inventory: dict[str, float] = field(default_factory=dict)
    binance_rate_limit: RateLimitState = field(default_factory=RateLimitState)
    _quotes: dict[UUID, QuoteResponse] = field(default_factory=dict, repr=False)
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._fetch_binance_book = backoff_on_weight(
            self.binance_rate_limit,
            request_weight=10,
        )(self._fetch_binance_book_impl)

    def _lock_for(self, symbol: str) -> asyncio.Lock:
        if symbol not in self._locks:
            self._locks[symbol] = asyncio.Lock()
        return self._locks[symbol]

    async def _fetch_binance_book_impl(self, symbol: str) -> OrderBookSnapshot:
        snap, headers = await self.binance.fetch_order_book(symbol)
        self.binance_rate_limit.apply_headers(headers)
        return snap

    async def _fetch_bybit_book(self, symbol: str) -> OrderBookSnapshot:
        snap, _ = await self.bybit.fetch_order_book(symbol)
        return snap

    @staticmethod
    def walk_book(
        book: OrderBookSnapshot,
        side: Side,
        amount: float,
    ) -> DepthFill | None:
        """VWAP fill simulation against bid or ask ladder."""
        levels = book.asks if side == Side.BUY else book.bids
        if not levels or amount <= 0:
            return None
        remaining = amount
        cost = 0.0
        filled = 0.0
        for lvl in levels:
            take = min(remaining, lvl.quantity)
            if take <= 0:
                continue
            cost += take * lvl.price
            filled += take
            remaining -= take
            if remaining <= 1e-12:
                break
        if filled <= 0:
            return None
        if remaining > 1e-12:
            # insufficient depth at top of book — still quote partial with last level extrapolation discouraged;
            # return None to signal incomplete liquidity for full size
            return None
        return DepthFill(
            average_price=cost / filled,
            total_quantity=filled,
            total_cost=cost,
        )

    def _apply_spread(self, raw_price: float, side: Side) -> float:
        factor = 1.0 + (self.spread_bps / 10_000.0)
        return raw_price * factor if side == Side.BUY else raw_price / factor

    async def get_best_quote(self, symbol: str, amount: float, side: Side) -> QuoteResponse:
        async with self._lock_for(symbol):
            binance_book, bybit_book = await asyncio.gather(
                self._fetch_binance_book(symbol),
                self._fetch_bybit_book(symbol),
            )
            candidates: list[tuple[LiquiditySource, DepthFill, float]] = []
            for source, book in (
                (LiquiditySource.BINANCE, binance_book),
                (LiquiditySource.BYBIT, bybit_book),
            ):
                fill = self.walk_book(book, side, amount)
                if fill:
                    eff = self._apply_spread(fill.average_price, side)
                    notional = eff * amount
                    candidates.append((source, fill, notional))

            internal_qty = self.internal_inventory.get(symbol, 0.0)
            if internal_qty >= amount:
                ref = candidates[0][1].average_price if candidates else 0.0
                if ref > 0:
                    eff = self._apply_spread(ref, side)
                    candidates.append(
                        (
                            LiquiditySource.INTERNAL,
                            DepthFill(eff, amount, eff * amount),
                            eff * amount,
                        )
                    )

            if not candidates:
                raise ValueError(f"No liquidity for {symbol} {side.value} amount={amount}")

            # BUY: minimize notional cost; SELL: maximize proceeds
            best = min(
                candidates,
                key=lambda c: c[2] if side == Side.BUY else -c[2],
            )
            source, fill, total_cost = best
            eff_price = total_cost / amount

            now = datetime.now(timezone.utc)
            quote = QuoteResponse(
                quote_id=new_quote_id(),
                symbol=symbol,
                side=side,
                amount=amount,
                effective_price=eff_price,
                total_cost=total_cost,
                source=source,
                spread_bps=self.spread_bps,
                expires_at=now + self.quote_ttl,
                created_at=now,
            )
            self._quotes[quote.quote_id] = quote
            return quote

    def _slippage_exceeded(
        self,
        quote: QuoteResponse,
        executed_price: float,
        slippage_tolerance: float,
    ) -> bool:
        if quote.side == Side.BUY:
            return executed_price > quote.effective_price * (1.0 + slippage_tolerance)
        return executed_price < quote.effective_price * (1.0 - slippage_tolerance)

    async def execute_swap(
        self,
        quote_id: UUID,
        slippage_tolerance: float = 0.005,
    ) -> SwapResult:
        quote = self._quotes.get(quote_id)
        if quote is None:
            return SwapResult.failed(quote_id, "Unknown quote_id")
        if quote.is_expired():
            return SwapResult.failed(quote_id, "Quote expired")

        orders: list[ExecutionOrder] = []
        internal_qty = self.internal_inventory.get(quote.symbol, 0.0)
        fill_from_internal = min(internal_qty, quote.amount)
        external_amount = quote.amount - fill_from_internal
        filled = 0.0
        cost_sum = 0.0
        source = quote.source

        if fill_from_internal > 0:
            self.internal_inventory[quote.symbol] = internal_qty - fill_from_internal
            px = quote.effective_price
            filled += fill_from_internal
            cost_sum += fill_from_internal * px
            orders.append(
                ExecutionOrder(
                    order_id=new_order_id(),
                    quote_id=quote_id,
                    symbol=quote.symbol,
                    side=quote.side,
                    amount=fill_from_internal,
                    limit_price=None,
                    time_in_force="IOC",
                    source=LiquiditySource.INTERNAL,
                    status=OrderStatus.FILLED,
                )
            )

        if external_amount <= 1e-12:
            avg = cost_sum / filled if filled else quote.effective_price
            return SwapResult(
                quote_id=quote_id,
                success=True,
                filled_amount=filled,
                average_price=avg,
                source=LiquiditySource.INTERNAL if filled == quote.amount else source,
                status=OrderStatus.FILLED,
                message="Filled from internal inventory",
                orders=orders,
            )

        venue: ExchangeClient
        if quote.source == LiquiditySource.BYBIT:
            venue = self.bybit
        else:
            venue = self.binance

        tif = "FOK" if external_amount >= quote.amount * 0.5 else "IOC"
        side_str = "buy" if quote.side == Side.BUY else "sell"
        try:
            result = await venue.create_order(
                quote.symbol,
                side_str,
                external_amount,
                order_type="market",
                time_in_force=tif,
            )
        except Exception as exc:  # noqa: BLE001 — surface as rejected swap
            return SwapResult.failed(quote_id, f"External route failed: {exc}")

        if result.filled <= 0:
            return SwapResult(
                quote_id=quote_id,
                success=False,
                filled_amount=filled,
                average_price=cost_sum / filled if filled else 0.0,
                source=quote.source,
                status=OrderStatus.REJECTED,
                message="External FOK/IOC rejected",
                orders=orders,
            )

        if self._slippage_exceeded(quote, result.average_price, slippage_tolerance):
            return SwapResult(
                quote_id=quote_id,
                success=False,
                filled_amount=filled + result.filled,
                average_price=result.average_price,
                source=quote.source,
                status=OrderStatus.REJECTED,
                external_order_id=result.id,
                message="Slippage tolerance exceeded",
                orders=orders,
            )

        filled += result.filled
        cost_sum += result.filled * result.average_price
        orders.append(
            ExecutionOrder(
                order_id=new_order_id(),
                quote_id=quote_id,
                symbol=quote.symbol,
                side=quote.side,
                amount=external_amount,
                limit_price=None,
                time_in_force=tif,
                source=quote.source,
                status=OrderStatus.FILLED
                if result.status == "closed"
                else OrderStatus.PARTIALLY_FILLED,
            )
        )
        avg = cost_sum / filled if filled else 0.0
        return SwapResult(
            quote_id=quote_id,
            success=True,
            filled_amount=filled,
            average_price=avg,
            source=quote.source,
            status=OrderStatus.ROUTED_EXTERNAL if external_amount > 0 else OrderStatus.FILLED,
            external_order_id=result.id,
            message="Routed to external venue",
            orders=orders,
        )

    async def close(self) -> None:
        await asyncio.gather(self.binance.close(), self.bybit.close())