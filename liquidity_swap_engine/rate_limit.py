"""Binance-style IP weight tracking and exponential backoff."""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
R = TypeVar("R")

# Binance REST default bucket (per minute)
DEFAULT_WEIGHT_LIMIT = 1200
WEIGHT_HEADER = "x-mbx-used-weight-1m"


@dataclass
class RateLimitState:
    used_weight: int = 0
    weight_limit: int = DEFAULT_WEIGHT_LIMIT
    last_headers: dict[str, str] = field(default_factory=dict)
    backoff_until: float = 0.0

    def apply_headers(self, headers: dict[str, str]) -> None:
        self.last_headers = {k.lower(): v for k, v in headers.items()}
        raw = self.last_headers.get(WEIGHT_HEADER)
        if raw is not None:
            try:
                self.used_weight = int(raw)
            except ValueError:
                pass

    def utilization(self) -> float:
        if self.weight_limit <= 0:
            return 1.0
        return self.used_weight / self.weight_limit

    def should_backoff(self, threshold: float = 0.85) -> bool:
        return self.utilization() >= threshold

    async def wait_if_backing_off(self) -> None:
        now = time.monotonic()
        if now < self.backoff_until:
            await asyncio.sleep(self.backoff_until - now)


def backoff_on_weight(
    state: RateLimitState,
    *,
    request_weight: int = 1,
    threshold: float = 0.85,
    base_delay: float = 0.25,
    max_delay: float = 8.0,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Decorator: pace calls when simulated/parsed weight nears limit."""

    def decorator(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(fn)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            await state.wait_if_backing_off()
            if state.should_backoff(threshold):
                delay = min(max_delay, base_delay * (2 ** min(state.utilization() * 4, 5)))
                state.backoff_until = time.monotonic() + delay
                await asyncio.sleep(delay)
            state.used_weight = min(
                state.weight_limit,
                state.used_weight + request_weight,
            )
            return await fn(*args, **kwargs)

        return wrapper

    return decorator