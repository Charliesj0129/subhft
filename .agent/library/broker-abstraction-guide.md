# Broker Abstraction Guide

> Multi-broker architecture reference for the HFT platform. Covers protocols, registry, factory pattern, and broker-specific differences.

Date: 2026-03-11
Status: Implementation in progress (protocols defined; Fubon adapter scaffolded)
Companion docs:
- `.agent/library/multi-broker-architecture.md` — design specification
- `.agent/library/current-architecture.md` — full platform architecture baseline
- `shioaji-client-resilience-decoupling-plan.md` — Shioaji decomposition plan (local only, not in the repo)
- `docs/architecture/current-architecture.md` — canonical architecture doc

---

## Architecture Overview

```
HFT_BROKER env var
  → broker_registry.get_broker_factory(name)
    → BrokerFactory.create_clients(symbols_path, config)
      → ClientFacade (composes sub-runtimes)
        → BrokerClientProtocol (protocol)
        → BrokerOrderCodec (protocol)
        → QuoteRuntimeProtocol (protocol)
        → SubscriptionManagerProtocol (protocol)
```

The platform uses structural subtyping (`typing.Protocol`) so broker adapters satisfy interfaces without inheritance. `runtime_checkable` decorators allow `isinstance()` checks at service injection points.

## File Map

| File | Purpose |
|------|---------|
| `feed_adapter/protocol.py` | `BrokerClientProtocol`, `BrokerOrderCodec`; re-exports `QuoteRuntimeProtocol`, `SubscriptionManagerProtocol` from `feed_adapter/_base/` (all runtime-checkable) |
| `feed_adapter/broker_registry.py` | Registry + factory pattern |
| `feed_adapter/normalizer.py` | `MarketDataNormalizer` and `SymbolMetadata` (per-symbol price scale) |
| `execution/field_map.py` | `BrokerExecFieldMap` for broker-specific execution-payload fields |
| `feed_adapter/shioaji/` | Shioaji broker package |
| `feed_adapter/fubon/` | Fubon broker package |
| `services/bootstrap.py` | Wires factory into platform startup |
| `services/market_data.py` | Accepts injectable `crash_detector` |

## Protocol Definitions (feed_adapter/protocol.py)

`protocol.py` defines two `@runtime_checkable` protocols and re-exports two more from `feed_adapter/_base/`:

### BrokerClientProtocol

The contract for broker client facades; its signatures are derived from `ShioajiClientFacade`. The services do not use it as a type yet (`services/registry.py` and `services/market_data.py` carry a TODO to switch to it).

```python
def login(self, *args: Any, **kwargs: Any) -> bool: ...
def place_order(self, *args: Any, **kwargs: Any) -> Any: ...
def cancel_order(self, trade: Any) -> Any: ...
def update_order(self, trade: Any, price: float | None = None, qty: int | None = None) -> Any: ...
def get_positions(self) -> list[Any] | None: ...
def subscribe_basket(self, cb: Any) -> None: ...
def set_execution_callbacks(self, on_order: Any, on_deal: Any) -> None: ...
def list_open_orders(self) -> list[Any]: ...
def is_connected(self) -> bool: ...
def get_default_account_id(self) -> str: ...
def close(self, logout: bool = False) -> None: ...
```

`get_positions()` returns `None` when the query fails (broker state unknown, not "no positions"); `[]` means the broker confirmed zero open positions.

Note: The `BrokerClientProtocol.update_order` signature uses `price: float | None` because that is the broker SDK API surface. The platform internally uses scaled integers (x10000). The broker adapter is responsible for converting: callers pass a scaled int, the Fubon adapter converts to the SDK's decimal string via `format_scaled_price()` (`feed_adapter/fubon/order_codec.py`, integer arithmetic only) before the SDK call. `float` never crosses the internal accounting boundary.

### BrokerOrderCodec

Consumed by `OrderAdapter` (`order/adapter.py`, optional `broker_codec` argument) to translate platform-neutral strings into broker SDK constants.

```python
def encode_side(self, side: Any) -> Any: ...
def encode_tif(self, tif: Any) -> Any: ...
def encode_price_type(self, price_type: str) -> Any: ...
```

### QuoteRuntimeProtocol

Re-exported from `feed_adapter/_base/quote_runtime.py`. Minimal interface for broker quote runtimes.

```python
def register_quote_callbacks(self, on_tick: Callable[..., Any], on_bidask: Callable[..., Any]) -> None: ...
def subscribe(self, symbols: list[str]) -> None: ...
def unsubscribe(self, symbols: list[str]) -> None: ...
def start_quote_watchdog(self, timeout_s: float = 30.0) -> None: ...
def stop(self) -> None: ...
```

### SubscriptionManagerProtocol

Re-exported from `feed_adapter/_base/subscription_manager.py`. Minimal interface for broker subscription managers.

```python
def subscribe_basket(self, cb: Callable[..., Any]) -> None: ...
def resubscribe(self) -> bool: ...
def set_execution_callbacks(self, on_order: Callable[..., Any], on_deal: Callable[..., Any]) -> None: ...
```

## Protocol Conformance

| Protocol | Shioaji | Fubon | Required |
|----------|---------|-------|----------|
| `BrokerClientProtocol` | `ShioajiClientFacade` | `FubonClientFacade` (lacks `is_connected`, `list_open_orders`) | Yes |
| `BrokerOrderCodec` | `ShioajiOrderCodec` | `FubonOrderCodec` | Not stated |
| `QuoteRuntimeProtocol` | `QuoteRuntime` (not conformant) | `FubonQuoteRuntime` | Not stated |
| `SubscriptionManagerProtocol` | `SubscriptionManager` | `FubonSubscriptionManager` | Not stated |

## Data Flow Differences

### Market Data

| Aspect | Shioaji | Fubon |
|--------|---------|-------|
| Transport | Callback-driven (`api.quote.subscribe()`) | WebSocket (`sdk.init_realtime()`, `trades`+`books` channels) |
| SDK Init | `sj.Shioaji()` | `FubonSDK()` |
| Tick Format | Dict with `close`, `volume`, `ts` | WebSocket message with trade data |
| Book Format | Parallel arrays (`bid_price[]`, `ask_price[]`) | Array of objects `bids[{price, size}]` → flattened |
| Thread Model | Broker thread → `loop.call_soon_threadsafe()` | Same pattern (WebSocket callback thread) |

### Price Handling

| Aspect | Shioaji | Fubon |
|--------|---------|-------|
| Incoming format | Native numeric (int or float from API) | Price strings (`"523.00"`) |
| Conversion | Multiply by scale (x10000) | `Decimal(str) * 10000` → int |
| Outgoing (orders) | Scaled int directly | Scaled int rendered to the SDK's decimal string by `format_scaled_price()` (integer arithmetic) |
| Rule | Never use `float` | Never use `float`; always `Decimal(str)` |

HFT Constitution law: All price values crossing the broker boundary must be scaled integers (x10000). Broker adapters own conversion in both directions.

### Order Placement

| Aspect | Shioaji | Fubon |
|--------|---------|-------|
| API | `api.place_order(contract, order)` | `sdk.stock.place_order(acc, Order(...))` |
| Contract resolution | `api.Contracts.Stocks[symbol]` | Direct symbol string |
| Enums | `sj.constant.Action.Buy` | `BSAction.Buy` (mapped via `ACTION_MAP`) |

## Bootstrap Sequence

1. `bootstrap.py` reads `HFT_BROKER` env var (default: `"shioaji"`)
2. Imports `feed_adapter.{broker}` package — triggers auto-registration in `__init__.py`
3. `get_broker_factory(broker_name)` retrieves registered factory
4. `factory.create_clients(symbols_path, config)` creates the facade
5. Facade sub-runtimes are wired into platform services
6. Broker-specific crash detector injected into `MarketDataService`
7. Broker-specific `BrokerExecFieldMap` (`get_field_map(broker_id)`) passed to the execution normalizer

If `HFT_BROKER` is not registered, `get_broker_factory()` raises immediately (fail-fast).

## Normalizer Field Map

`BrokerExecFieldMap` (`execution/field_map.py`) is a runtime-checkable Protocol that resolves execution-payload key names per broker; each method returns candidate keys in priority order and the first non-empty value wins:

- Default values = Shioaji field names (`ShioajiExecFieldMap`; zero regression for existing deployments)
- Fubon provides `FubonExecFieldMap` in the same file; `get_field_map(broker)` returns it for `"fubon"` and falls back to the Shioaji map otherwise

## Testing Patterns

- **Protocol conformance**: `assert isinstance(facade, BrokerClientProtocol)`
- **Mock SDK**: Use `unittest.mock.MagicMock()` for broker SDK objects
- **Import guard**: `pytest.importorskip("fubon_neo")` for Fubon-only tests
- **Factory test**: Register mock factory, verify `get_broker_factory()` returns it
- **Isolation**: Each broker's tests must pass without the other's SDK installed

## Adding a New Broker

1. Create `feed_adapter/{broker}/` package
2. Implement the sub-runtimes in separate files (as in `feed_adapter/fubon/`):
   - `session_runtime.py` — session lifecycle (no protocol)
   - `quote_runtime.py` — `QuoteRuntimeProtocol`
   - `subscription_manager.py` — `SubscriptionManagerProtocol`
   - `order_gateway.py` — order lifecycle (no protocol)
   - `order_codec.py` — `BrokerOrderCodec`
   - `account_gateway.py` — account queries (no protocol)
3. Create `{Broker}ClientFacade` in `facade.py` composing sub-runtimes and satisfying `BrokerClientProtocol`
4. Create `{Broker}BrokerFactory` in `factory.py` implementing `BrokerFactory`
5. Auto-register in `__init__.py` via `register_broker(name, factory_instance)`
6. Add a `{Broker}ExecFieldMap` to `execution/field_map.py` and return it from `get_field_map()`
7. Guard SDK import with `try/except ImportError`
8. Add optional dependency to `pyproject.toml`
9. Write unit tests with mocked SDK
10. Measure and record latency profile in `config/research/latency_profiles.yaml`
11. Update the Protocol Conformance table in this file and reference it from the `broker-integration` skill
12. Add config file at `config/base/brokers/{broker}.yaml`

## Invariants (from Architecture Governance Rule 9)

1. Platform Core must never import from `feed_adapter/{broker}/` directly. All access is via protocols.
2. All prices crossing the broker boundary must be scaled integers (x10000). Adapters own conversion.
3. Each broker adapter must have a latency profile before any alpha can be promoted on that broker.
4. `get_broker_factory()` raises immediately on unknown broker — no silent fallback.
5. Execution normalization is data-driven via `BrokerExecFieldMap`, not broker-specific code branches.
6. Broker SDK imports must be guarded with `try/except ImportError` in all adapter files.
7. `__init__.py` auto-registers the factory so bootstrap only needs to import the package.

## Red Flags (HFT Constitution Compliance)

- `float` used for price in adapter conversion → REJECT (use `Decimal(str)` or scaled int)
- Broker SDK imported at module top without `try/except ImportError` → REJECT
- Platform Core (strategy/risk/order) importing from `feed_adapter/shioaji/` directly → REJECT
- Alpha promoted without Fubon latency profile when running on Fubon → REJECT
- `print()` in adapter code instead of `structlog` → REJECT
- `datetime.now()` in adapter instead of `timebase.now_ns()` → REJECT
