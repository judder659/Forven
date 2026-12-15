# Forven Strategy Template Reference

Use the `file_location` from `forven-agent context` or `forven_get_context()`.
It points to the running backend's `forven/strategies/custom/` directory.
Check data readiness for the exact symbol, timeframe and required streams
before writing a strategy. See the complete, runnable example below.

---

## Required Module Exports

Every strategy file MUST export these at module level:

```python
STRATEGY_CLASS = YourStrategyClass   # The class itself (not an instance)
TYPE_NAME = "your_strategy_family"   # Any descriptive snake_case name
```

Optional (for pre-registering specific instances):

```python
STRATEGIES = [
    ("STRATEGY-ID", YourStrategyClass, {"_asset": "BTC", "param1": value}),
]
```

---

## File Naming Convention

```
{asset}_{family}_s{XXXXX}.py
```

Examples: `btc_rsi_momentum_s00700.py`, `eth_mean_reversion_s00701.py`, `sol_volatility_breakout_s00702.py`

- All lowercase, underscore-separated
- Asset prefix: btc, eth, sol, xrp, dot, avax, link, etc.
- Family: any descriptive snake_case name for your strategy approach
- Choose an unused filename and family. Registration returns the database ID.

---

## Strategy Families

Choose a unique, descriptive snake_case `TYPE_NAME`. Check the registered strategies
and the `prebuilt_families` section of the agent context to avoid collisions.

Examples of TYPE_NAMEs you could create:
```
mean_reversion       volatility_breakout    order_flow_imbalance
pairs_spread         fractal_momentum       entropy_regime
microstructure       volume_profile         hurst_channel
adaptive_momentum    wavelet_decomposition  sentiment_crossover
```

Examples of built-in families with canonical parameters include
```
bb_fade          bb_squeeze       bollinger        donchian
ema_cross        funding          inside_bar       keltner
macd             orb              parabolic_sar    rsi_momentum
stochastic       supertrend       vwap_pullback    regime_filtered
williams_r
```

Use the built-in parameter names as a reference when naming indicators in a custom family.

---

## BaseStrategy Interface

```python
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import pandas as pd


@dataclass
class Signal:
    entry_signal: bool = False
    exit_signal: bool = False
    price: float = 0.0
    direction: str = "long"          # "long" or "short"
    confidence: float = 0.0          # 0.0 to 1.0
    indicators: dict = field(default_factory=dict)
    regime_tag: str | None = None


class BaseStrategy(ABC):
    def __init__(self, strategy_id: str, params: dict | None = None):
        self.strategy_id = strategy_id
        self.params = {**self.default_params, **(params or {})}

    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def asset(self) -> str: ...

    @property
    @abstractmethod
    def strategy_type(self) -> str: ...

    @property
    @abstractmethod
    def default_params(self) -> dict: ...

    @abstractmethod
    def generate_signal(self, df: pd.DataFrame) -> Signal: ...

    # Optional overrides:
    # def generate_signals(self, df) -> tuple[pd.Series, pd.Series] | None
    # def calculate_position_size(self, signal, account_equity) -> float
    # def get_stop_loss(self, signal) -> float | None
    # def parameter_space(self) -> dict
    # def data_requirements(self) -> list[dict]
    # @property
    # def compatible_regimes(self) -> set[str]
    # def describe(self) -> str
```

---

## Allowed Imports

```python
import pandas as pd
import numpy as np
from forven.strategies.base import BaseStrategy, Signal
```

Do NOT import from other strategy files. Keep each strategy self-contained.

`forven.strategies.base` is the ONLY import path for `BaseStrategy` and `Signal` —
there is no `forven.strategies.signal` module, and guessing one costs a rejected
registration (AST allowlist). `Signal` is a **dataclass, not an enum**: there is no
`Signal.NEUTRAL` / `Signal.BUY` / `Signal.SELL`. Its fields are
`entry_signal: bool`, `exit_signal: bool`, `price: float`,
`direction: "long" | "short"`, `confidence: float`, `indicators: dict`.
"No trade" is simply `Signal(entry_signal=False)`.

### BANNED IMPORTS — do not use under any circumstances

The following libraries are **forbidden** in strategy files. Ruff enforces this
at `lint` time (rule `TID251`), and `tests/test_no_ta_imports.py` will fail CI
if any file imports them. There is no scenario where these are acceptable.

- `ta` (all submodules: `ta.trend`, `ta.momentum`, `ta.volatility`, `ta.volume`)
  - **Why banned:** unmaintained upstream, was never installed in this project,
    and ~150 files that imported it were silently dead code for months, producing
    fake "successful" backtests with zero trades. All of them have been deleted.
- Do not import `ta` lazily inside a function body either. The AST scanner in
  `tests/test_no_ta_imports.py` catches both top-level and nested imports.

### How to compute indicators

Use **native pandas and numpy**. Every indicator you would import from `ta`
can be expressed in 1-5 lines of pandas. Examples:

```python
# RSI
delta = close.diff()
gain = delta.where(delta > 0, 0.0).rolling(period).mean()
loss = (-delta.where(delta < 0, 0.0)).rolling(period).mean()
rsi = 100 - (100 / (1 + gain / loss.replace(0, np.nan)))

# EMA
ema = close.ewm(span=period, adjust=False).mean()

# Bollinger Bands
mid = close.rolling(period).mean()
sd = close.rolling(period).std()
upper = mid + num_std * sd
lower = mid - num_std * sd

# ATR (Wilder's smoothing)
prev_close = close.shift(1)
tr = pd.concat([(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
atr = tr.ewm(alpha=1.0 / period, adjust=False).mean()
```

For more complex indicators, look at existing implementations in
`forven/strategies/builtin/` — those are the reference implementations and
match the numerical conventions used by `_vectorized_signals` in
`forven/strategies/backtest.py`.

---

## DataFrame Columns

The `df` parameter in `generate_signal()` has standard OHLCV columns:

```
open, high, low, close, volume
```

Index is a DatetimeIndex. Always check `len(df)` before accessing data.

### Enrichment columns (join automatically when collected — guard for absence)

When historical data has been collected, the backtest/scanner frame also carries
these crypto-native derivative columns (joined backward, no lookahead). They are
**optional** — always guard with `if "<col>" in df.columns` and handle the fill:

| Column | Meaning |
|--------|---------|
| `funding_rate` | Per-hour funding rate. Positive rates mean longs pay shorts. Settlement intervals can vary by market. |
| `open_interest` | Aggregated open interest (base ccy). Rising OI + rising price = trend confirmation. |
| `taker_buy_sell_ratio` | **Order flow.** Aggressive taker buy ÷ sell volume. >1 = net buying pressure. |
| `ls_ratio` | **Crowding.** Global long/short *account* ratio. >1 = crowded long (contrarian-bearish). |
| `long_liq_usd`, `short_liq_usd`, `liq_imbalance` | **Liquidations.** USD long/short liquidations + imbalance in [−1,1] (>0 = shorts squeezed, often local tops). |

Missing data fills with `0.0`. For the **ratios** (`taker_buy_sell_ratio`, `ls_ratio`)
treat `0.0` as "no data" (a real ratio is never exactly 0) — e.g.
`df["taker_buy_sell_ratio"].replace(0, np.nan)`. Use `forven-agent readiness` to check stored coverage before attributing a missing signal to the strategy.

---

## Vectorized Signals (REQUIRED for perf)

The backtest engine calls `generate_signal(window)` **once per bar** if
`generate_signals` is not implemented. That means any `.rolling(...)`,
`.ewm(...)`, or `.diff()` call inside `generate_signal` is re-run on the full
window every bar — O(N²) work — and a 1-year 5m backtest (~105k bars) will
trip the 60s `_BACKTEST_TIMEOUT` kill-switch, which surfaces as
`"Backtest execution timed out (possible infinite loop in AI code)"`.

You MUST implement a vectorized `generate_signals(df)` alongside
`generate_signal(df)`. Compute indicators once across the whole frame and
return aligned boolean Series for entry/exit:

```python
def generate_signals(self, df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    empty = pd.Series(False, index=df.index, dtype=bool)
    if len(df) < self.min_bars:
        return empty, empty

    # Compute indicators ONCE across the full frame
    close = df["close"]
    mid = close.rolling(self.params["bb_period"]).mean()
    sd = close.rolling(self.params["bb_period"]).std()
    lower = mid - self.params["bb_std"] * sd
    # ... RSI, ATR, etc.

    entry = (close <= lower) & (rsi.between(oversold, moderate))
    exit_ = (close >= mid) | (rsi >= overbought)
    return entry.fillna(False).astype(bool), exit_.fillna(False).astype(bool)
```

Keep `generate_signal` stateless — do NOT track `self._position` or
`self._entry_price`. The backtest engine handles position state from your
entry/exit signal streams; strategies that self-track position diverge from
the vectorized path and break parity tests.

**Reading engine-owned state is a hard error, not just a style nit.** The
engine never injects a current position into your strategy, so reading
`self.position` / `self.entry_price` / `self.position_size` /
`self.position_manager` (or any per-trade state) raises
`AttributeError: object has no attribute 'position'` on the first bar and
kills the whole backtest. Registration runs an execution smoke probe that
rejects this at intake. Write exits as pure functions of the indicators
(e.g. exit long when the z-score reverts back above `-z_exit`); the engine
only acts on your exit signal when a trade is actually open, so a position
guard is both redundant and fatal.

Parity test: see `tests/test_custom_strategy_vectorization.py` for the
pattern that enforces `generate_signals(df).iloc[-1] ==
generate_signal(df).{entry,exit}_signal`. Add your strategy to it.

---

## Design Philosophy

You are encouraged to be creative and inventive. The best strategies often come from:
- Combining multiple indicators in novel ways
- Using unconventional lookback periods or thresholds
- Implementing adaptive parameters that respond to market conditions
- Applying concepts from other domains (information theory, physics, signal processing)
- Building regime-aware logic that behaves differently in trends vs ranges

Intake checks imports, signal execution and lookahead. Test both signal paths on the same closed bars.

---

## Complete Working Example

This example demonstrates the interface. A successful registration or backtest
does not establish profitability. Choose an available market and check the
current gate criteria before interpreting any result.

```python
"""Long-only EMA crossover for closed candles."""

import pandas as pd
from forven.strategies.base import BaseStrategy, Signal

TYPE_NAME = "closed_bar_ema_example"


class ClosedBarEMACross(BaseStrategy):
    @property
    def name(self) -> str:
        return "Closed bar EMA example"

    @property
    def asset(self) -> str:
        return self.params.get("_asset", "BTC")

    @property
    def strategy_type(self) -> str:
        return TYPE_NAME

    @property
    def default_params(self) -> dict:
        return {
            "_timeframe": "1h",
            "trade_mode": "long_only",
            "ema_fast": 14,
            "ema_slow": 55,
            "leverage": 1.0,
        }

    @property
    def compatible_regimes(self) -> set[str]:
        return {"trending", "volatile", "range_bound"}

    def parameter_space(self) -> dict:
        return {
            "ema_fast": {"values": [12, 14, 16]},
            "ema_slow": {"values": [48, 55, 62]},
        }

    def describe(self) -> str:
        return "Enter when the fast EMA crosses above the slow EMA. Exit on the reverse cross."

    def generate_signals(self, df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
        close = df["close"]
        fast = close.ewm(span=self.params["ema_fast"], adjust=False).mean()
        slow = close.ewm(span=self.params["ema_slow"], adjust=False).mean()
        gap = fast - slow
        previous = gap.shift(1)
        return gap.gt(0) & previous.le(0), gap.lt(0) & previous.ge(0)

    def generate_signal(self, df: pd.DataFrame) -> Signal:
        if len(df) < 2:
            return Signal()
        entries, exits = self.generate_signals(df)
        return Signal(
            entry_signal=bool(entries.iloc[-1]),
            exit_signal=bool(exits.iloc[-1]),
            price=float(df["close"].iloc[-1]),
            direction="long",
            confidence=1.0,
        )


STRATEGY_CLASS = ClosedBarEMACross
```

## After Generating a Strategy File

1. Save the module under the backend's `file_location`. Use a unique filename and `TYPE_NAME`.
2. Run `forven-agent enqueue --file /absolute/path/to/strategy.py --dataset BTC/USDT-1h`.
   For REST, register one file with `POST /api/strategies/intake/register-file`,
   then send `dataset_id` to `POST /api/lifecycle/strategies/{id}/enqueue` for a
   certified Quick Screen candidate. The bulk scan defaults to a dry run.
3. Save the returned strategy ID. Read `forven-agent gate-report ID` for current
   measurements, thresholds, queued work and the next action. Leave scheduled
   validation to the workflow. A missing feed or pending test is a hold.
   An `untestable:<code>` archive explains why the candidate could not be fairly tested.
4. The configured gates control progress through Quick Screen, Gauntlet and
   paper trading. Live probation and graduation require the authorized controls.
   Keep held-back data out of parameter selection.

---

## Parameter Guidelines

- Leave `risk_pct`, `risk_per_trade`, `stop_loss_pct` and `take_profit_pct` out of `default_params`. The engine owns risk controls.
- Include `leverage` (default: 1.0–3.0) if the strategy uses leveraged sizing
- Use `_asset` param for the trading asset (accessed via `self.params.get("_asset", "BTC")`)
- Use `_timeframe` param to declare the strategy's intended timeframe (e.g. `"4h"`). Intake stores it as the strategy's timeframe, so the gauntlet — including the initial `quick_screen`, which runs BEFORE the timeframe sweep — evaluates on the right TF. Supported: `1m/5m/15m/1h/4h/1d`; defaults to `"1h"` if omitted or unsupported. (Underscore-prefixed convention key, like `_asset`; distinct from any backtest-window `timeframe` param.)
- Keep parameters in `default_params` — the system canonicalizes them during registration
- Indicator periods should have sensible defaults (RSI: 14, EMA: 20/50/200, BB: 20)
- You can define any parameters your strategy needs — the system stores them as-is for novel families

### Declare a small search grid (`parameter_space`)

The optimizer tunes your strategy over the grid `parameter_space()` returns, and the
Deflated Sharpe gate then discounts the result by how many combinations were tried.
Declare a SMALL grid of the values you actually believe in, as explicit choices:

```python
    def parameter_space(self) -> dict:
        return {
            "lookback": {"values": [14, 20, 28]},
            "entry_z": {"values": [1.5, 2.0, 2.5]},
        }
```

Keep the grid small. Three values each for two parameters create nine combinations. A bigger grid costs
you twice: it takes longer and the deflation bar rises with every combination.
If you declare nothing, the optimizer tries x0.8, x1.0 and x1.2 of your first three
numeric `default_params` (underscore keys, `leverage` and risk fields are skipped)
and charges you those combinations. So put the params that matter first in
`default_params`, or declare the grid yourself.

### Trading short or both sides (REQUIRED declarations)

The engine defaults every strategy to `long_only`. If your strategy shorts, declare BOTH:

```python
class MyDualSideStrategy(BaseStrategy):
    # The subset of sides your signal logic actually implements:
    supported_trade_modes = {"long_only", "short_only", "both"}

    @property
    def default_params(self) -> dict:
        return {"trade_mode": "both", ...}   # the mode this strategy runs by default
```

An explicit `trade_mode` in YOUR `default_params` is honored even if you forget the
`supported_trade_modes` attribute — but a `trade_mode` passed only as a backtest request
override on an undeclared class is rejected with `does not support trade_mode='both'`,
and every gauntlet test fails with it. Declare both, always.

### Parameter Naming — Best Practices

You have **full creative freedom** with parameter names. The system accepts any parameters
your strategy needs — there are no restrictions on combining indicators from different
families. A Stochastic strategy with RSI filters and EMA trend confirmation is perfectly valid.

For pre-built families, using canonical parameter names (listed below) enables automatic
alias resolution and chart indicator overlays. But extra params beyond this list are
accepted and passed through to your strategy code.

**Common params** (available to ALL strategies):
```
risk_pct, leverage, direction, timeframe, stop_loss_pct, take_profit_pct,
atr_period, atr_stop_mult, atr_tp_mult, adx_period, adx_min, adx_max,
cooldown_bars, max_bars_in_trade, max_drawdown_pct, volume_filter,
volume_sma_period, regime_filter, min_confidence, fee_bps, slippage_bps
```

**Pre-built family canonical params** (for alias resolution / chart overlays):

| Family | Canonical Parameters |
|---|---|
| `bb_fade` | `bb_period`, `bb_std` |
| `bb_squeeze` | `bb_period`, `bb_std`, `kc_period`, `kc_mult` |
| `bollinger` | `bb_period`, `bb_std`, `rsi_period`, `rsi_entry_long`, `rsi_entry_short` |
| `donchian` | `donchian_period`, `exit_period`, `ema_period` |
| `ema_cross` | `ema_fast`, `ema_slow`, `fast_ema_period`, `slow_ema_period` |
| `funding` | `entry_threshold`, `exit_threshold`, `direction_threshold`, `extreme_threshold` |
| `inside_bar` | `breakout_mult` |
| `keltner` | `kc_period`, `kc_mult` |
| `macd` | `fast`, `slow`, `signal`, `ema_regime` |
| `orb` | `range_bars` |
| `parabolic_sar` | `step`, `max_step` |
| `regime_filtered` | `ema_fast`, `ema_slow`, `bb_length`, `bb_std`, `atr_period`, `atr_sma_period`, `regime_threshold` |
| `rsi_momentum` | `rsi_period`, `rsi_entry`, `rsi_exit`, `ema_fast`, `ema_slow`, `sma_period` |
| `stochastic` | `k_period`, `d_period`, `k_oversold`, `k_overbought`, `k_exit_oversold`, `k_exit_overbought` |
| `supertrend` | `period`, `multiplier` |
| `vwap` | `vwap_period`, `distance_pct`, `reversion_threshold` |
| `vwap_pullback` | `vwap_period`, `distance_pct`, `reversion_threshold`, `rsi_period`, `rsi_entry`, `rsi_exit`, `slope_bars`, `ema_regime` |
| `williams_r` | `williams_r_period`, `williams_r_oversold`, `williams_r_overbought`, `ema_period`, `exit_on_cross` |

**Composite strategies are encouraged.** For example, a `stochastic` strategy that also uses
RSI and EMA filters can include `rsi_period`, `ema_fast`, `ema_slow` alongside the stochastic
params — all will be passed through to your strategy code.

**Only two things will block execution:**
1. Rule-blob params (`entry_conditions`, `exit_conditions`, `filters`, `indicators`) — these can't execute directly
2. Invalid value ranges (e.g., stochastic oversold > overbought, Williams %R outside -100..0)

---

## API Reference for Strategy Lifecycle

```
POST /api/strategies/intake/scan         — Scan custom/ and register new strategies
GET  /api/strategies/intake/recent       — Recently ingested strategies
GET  /api/strategies                     — List all strategies (filter: ?status=active)
GET  /api/strategies/{id}/container      — Full strategy container with results
POST /api/backtesting/run                — Submit a backtest run
POST /api/backtests                      — Submit single backtest
POST /api/optimizations                  — Submit parameter optimization
GET  /api/results?strategy={id}          — Get backtest results for a strategy
GET  /api/ai-dropzone/context            — Machine-readable drop zone context (for IDE agents)
```
