"""Thin async CCXT wrapper with mock order books for keyless tests."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

try:
    import ccxt.async_support as ccxt_async  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    ccxt_async = None  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class OrderBookLevel:
    price: float
    quantity: float


@dataclass(frozen=True, slots=True)
class OrderBookSnapshot:
    symbol: str
    bids: tuple[OrderBookLevel, ...]
    asks: tuple[OrderBookLevel, ...]
    timestamp_ms: int | None = None


@dataclass(frozen=True, slots=True)
class PlaceOrderResult:
    id: str
    filled: float
    average_price: float
    status: str
    response_headers: dict[str, str]


class ExchangeClient(ABC):
    """Minimal surface for routing depth and external fills."""

    @abstractmethod
    async def fetch_order_book(
        self, symbol: str, *, limit: int = 50
    ) -> tuple[OrderBookSnapshot, dict[str, str]]:
        ...

    @abstractmethod
    async def create_order(
        self,
        symbol: str,
        side: str,
        amount: float,
        *,
        order_type: str,
        time_in_force: str,
        price: float | None = None,
    ) -> PlaceOrderResult:
        ...

    @abstractmethod
    async def close(self) -> None:
        ...


def _parse_ccxt_book(symbol: str, raw: dict[str, Any]) -> OrderBookSnapshot:
    bids = tuple(
        OrderBookLevel(float(p), float(q)) for p, q in raw.get("bids", [])[:50]
    )
    asks = tuple(
        OrderBookLevel(float(p), float(q)) for p, q in raw.get("asks", [])[:50]
    )
    ts = raw.get("timestamp")
    return OrderBookSnapshot(
        symbol=symbol,
        bids=bids,
        asks=asks,
        timestamp_ms=int(ts) if ts is not None else None,
    )


class CcxtExchangeClient(ExchangeClient):
    """Live CCXT client; returns simulated weight headers when absent."""

    def __init__(
        self,
        exchange_id: str,
        *,
        api_key: str | None = None,
        secret: str | None = None,
        simulate_headers: bool = True,
        header_state: dict[str, int] | None = None,
    ) -> None:
        if ccxt_async is None:
            raise RuntimeError("ccxt is not installed")
        exchange_class = getattr(ccxt_async, exchange_id, None)
        if exchange_class is None:
            raise ValueError(f"Unknown ccxt exchange: {exchange_id}")
        opts: dict[str, Any] = {"enableRateLimit": True}
        if api_key and secret:
            opts["apiKey"] = api_key
            opts["secret"] = secret
        self._exchange = exchange_class(opts)
        self._simulate_headers = simulate_headers
        self._simulated_weight = header_state if header_state is not None else {}

    def _maybe_simulate_weight(self, exchange_id: str) -> dict[str, str]:
        if not self._simulate_headers:
            return {}
        key = exchange_id
        w = self._simulated_weight.get(key, 0) + 10
        self._simulated_weight[key] = w
        return {"x-mbx-used-weight-1m": str(w)}

    async def fetch_order_book(
        self, symbol: str, *, limit: int = 50
    ) -> tuple[OrderBookSnapshot, dict[str, str]]:
        raw = await self._exchange.fetch_order_book(symbol, limit=limit)
        headers: dict[str, str] = {}
        last = getattr(self._exchange, "last_response_headers", None)
        if isinstance(last, dict):
            headers = {str(k).lower(): str(v) for k, v in last.items()}
        if not headers and self._simulate_headers:
            headers = self._maybe_simulate_weight(self._exchange.id)
        return _parse_ccxt_book(symbol, raw), headers

    async def create_order(
        self,
        symbol: str,
        side: str,
        amount: float,
        *,
        order_type: str,
        time_in_force: str,
        price: float | None = None,
    ) -> PlaceOrderResult:
        params: dict[str, Any] = {"timeInForce": time_in_force}
        raw = await self._exchange.create_order(
            symbol, order_type, side.lower(), amount, price, params
        )
        filled = float(raw.get("filled") or 0)
        avg = float(raw.get("average") or raw.get("price") or price or 0)
        return PlaceOrderResult(
            id=str(raw.get("id", "")),
            filled=filled,
            average_price=avg,
            status=str(raw.get("status", "closed")),
            response_headers=self._maybe_simulate_weight(self._exchange.id),
        )

    async def close(self) -> None:
        await self._exchange.close()


class MockExchangeClient(ExchangeClient):
    """Deterministic books and instant FOK/IOC fills for smoke tests."""

    def __init__(
        self,
        exchange_id: str,
        *,
        bids: list[tuple[float, float]] | None = None,
        asks: list[tuple[float, float]] | None = None,
        internal_balance: float = 1_000_000.0,
    ) -> None:
        self.exchange_id = exchange_id
        self._bids = bids or [(99.5, 50.0), (99.4, 100.0), (99.3, 200.0)]
        self._asks = asks or [(100.0, 40.0), (100.1, 80.0), (100.2, 150.0)]
        self._internal_balance = internal_balance
        self._weight = 0

    async def fetch_order_book(
        self, symbol: str, *, limit: int = 50
    ) -> tuple[OrderBookSnapshot, dict[str, str]]:
        await asyncio.sleep(0)  # yield to event loop
        snap = OrderBookSnapshot(
            symbol=symbol,
            bids=tuple(OrderBookLevel(p, q) for p, q in self._bids[:limit]),
            asks=tuple(OrderBookLevel(p, q) for p, q in self._asks[:limit]),
            timestamp_ms=1,
        )
        self._weight = min(1200, self._weight + 5)
        return snap, {"x-mbx-used-weight-1m": str(self._weight)}

    async def create_order(
        self,
        symbol: str,
        side: str,
        amount: float,
        *,
        order_type: str,
        time_in_force: str,
        price: float | None = None,
    ) -> PlaceOrderResult:
        await asyncio.sleep(0)
        book, _ = await self.fetch_order_book(symbol)
        levels = book.asks if side.upper() == "BUY" else book.bids
        filled = 0.0
        cost = 0.0
        remaining = amount
        for lvl in levels:
            take = min(remaining, lvl.quantity)
            filled += take
            cost += take * lvl.price
            remaining -= take
            if remaining <= 1e-12:
                break
        if time_in_force.upper() == "FOK" and remaining > 1e-12:
            return PlaceOrderResult(
                id="mock-reject",
                filled=0.0,
                average_price=0.0,
                status="rejected",
                response_headers={"x-mbx-used-weight-1m": str(self._weight)},
            )
        avg = cost / filled if filled else 0.0
        status = "closed" if remaining <= 1e-12 else "partial"
        if time_in_force.upper() == "IOC" and remaining > 1e-12:
            status = "partial"
        return PlaceOrderResult(
            id=f"mock-{self.exchange_id}-1",
            filled=filled,
            average_price=avg,
            status=status,
            response_headers={"x-mbx-used-weight-1m": str(self._weight)},
        )

    async def close(self) -> None:
        return None

    @property
    def internal_available(self) -> float:
        return self._internal_balance