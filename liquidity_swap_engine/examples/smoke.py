"""Minimal async smoke test using mock exchanges (no API keys)."""

from __future__ import annotations

import asyncio
import sys

from liquidity_swap_engine.exchanges.ccxt_client import MockExchangeClient
from liquidity_swap_engine.router import LiquidityRouter
from liquidity_swap_engine.types import Side


async def main() -> int:
    # Bybit mock slightly better ask → expect BYBIT on BUY
    binance = MockExchangeClient("binance")
    bybit = MockExchangeClient(
        "bybit",
        asks=[(99.95, 50.0), (100.0, 100.0)],
        bids=[(99.85, 50.0), (99.8, 100.0)],
    )
    router = LiquidityRouter(
        binance=binance,
        bybit=bybit,
        internal_inventory={"BTC/USDT": 1.0},
        spread_bps=5.0,
    )
    try:
        quote = await router.get_best_quote("BTC/USDT", amount=10.0, side=Side.BUY)
        print(
            f"quote_id={quote.quote_id} source={quote.source.value} "
            f"price={quote.effective_price:.4f} expires={quote.expires_at.isoformat()}"
        )
        result = await router.execute_swap(quote.quote_id, slippage_tolerance=0.01)
        print(
            f"success={result.success} filled={result.filled_amount} "
            f"avg={result.average_price:.4f} status={result.status.value} "
            f"msg={result.message}"
        )
        return 0 if result.success else 1
    finally:
        await router.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))