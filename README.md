# Liquidity Swap Engine

Async **liquidity routing** and **convert/swap** microservice skeleton for Python 3.11+, built on `asyncio` and [CCXT](https://github.com/ccxt/ccxt). It compares venue depth (Binance, Bybit, internal inventory), quotes with spread and TTL, and routes execution via smart FOK/IOC external orders with slippage guards and Binance IP-weight backoff.

## Architecture

```
  +--------+     REST/WS      +---------------+     parallel depth     +------------------+
  | Client | ---------------->| Quote Engine  |----------------------->| Liquidity Router |
  +--------+                  |(10s TTL quote)|                        +--------+---------+
       ^                      +---------------+                                 |
       |                              |                                        |
       |                    spread + venue pick                                 v
       |                              |                          +------------+------------+
       +------------------------------+                          |           |             |
         execute_swap(quote_id)                                   v           v             v
                                                            +----------+ +----------+ +-----------+
                                                            | Internal | |  Binance | |   Bybit   |
                                                            |inventory | | REST/WS  | |  REST/WS  |
                                                            +----------+ +----------+ +-----------+
```

**Flow:** `get_best_quote(symbol, amount, side)` fetches order books concurrently, walks depth for VWAP, applies spread (bps), caches a quote for **10 seconds**, and picks the best venue. `execute_swap(quote_id, slippage_tolerance)` fills internal inventory first; remainder routes to the quoted venue as **FOK** or **IOC** market orders with **slippage rejection** if average fill price breaches tolerance.

## Components

| Module | Role |
|--------|------|
| `liquidity_swap_engine/types.py` | `QuoteRequest`, `QuoteResponse`, `ExecutionOrder`, `SwapResult`; enums `LiquiditySource`, `OrderStatus`, `Side` |
| `liquidity_swap_engine/router.py` | `LiquidityRouter` — depth quotes, TTL cache, execution routing |
| `liquidity_swap_engine/rate_limit.py` | Binance `x-mbx-used-weight-1m` tracking + exponential backoff decorator |
| `liquidity_swap_engine/exchanges/ccxt_client.py` | Thin `ExchangeClient`; `MockExchangeClient` for keyless tests; optional live `CcxtExchangeClient` |

## Production notes

- **Sub-second latency:** order-book fetches run in parallel (`asyncio.gather`); mocks yield cleanly on the event loop for local benchmarking.
- **Zero 429 guarantees (design intent):** proactive backoff when weight utilization crosses ~85%; parses live response headers when CCXT exposes them, otherwise simulates weight for tests.
- **Slippage guards:** post-trade check against quoted effective price; reject with `OrderStatus.REJECTED` when tolerance exceeded.
- **Liquidity fallbacks:** internal → external FOK/IOC; partial internal + external hybrid supported.

## Install

```bash
cd liquidity-swap-engine
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

## Smoke example (no API keys)

```bash
python -m liquidity_swap_engine.examples.smoke
```

Or:

```bash
python liquidity_swap_engine/examples/smoke.py
```

## Live CCXT (API keys)

```python
from liquidity_swap_engine.exchanges.ccxt_client import CcxtExchangeClient
from liquidity_swap_engine.router import LiquidityRouter
from liquidity_swap_engine.types import Side

router = LiquidityRouter(
    binance=CcxtExchangeClient("binance", api_key="...", secret="..."),
    bybit=CcxtExchangeClient("bybit", api_key="...", secret="..."),
    internal_inventory={"BTC/USDT": 0.5},
)
quote = await router.get_best_quote("BTC/USDT", 0.01, Side.BUY)
result = await router.execute_swap(quote.quote_id, slippage_tolerance=0.005)
await router.close()
```

## License

Skeleton code for integration into your stack; add auth, persistence, metrics, and deployment as needed.