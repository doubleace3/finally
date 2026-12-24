# Market Simulator — Approach and Code Structure

*Design doc for the default market data source (`backend/app/market/simulator.py`, `seed_prices.py`). It implements the `MarketDataSource` contract in `MARKET_INTERFACE.md`. Written 2026-11-27.*

The simulator is what almost every user sees, because no API key is needed. It must look alive (constant small ticks, occasional drama), behave plausibly (no negative prices, realistic volatility, sectors moving together), and be cheap and deterministic in tests.

---

## 1. Requirements (from PLAN.md §6)

- Geometric Brownian motion (GBM) with per-ticker drift and volatility
- ~500 ms update cadence
- Correlated moves across tickers (tech moves together)
- Occasional random "events": sudden 2–5% moves
- Realistic seed prices (AAPL ~$190, GOOGL ~$175, …)
- In-process asyncio background task, no external dependencies (NumPy only)
- Supports adding and removing arbitrary tickers at runtime

## 2. Code structure

Two classes with a clean split: **pure math** vs **async plumbing**.

```
seed_prices.py
  SEED_PRICES          {ticker: float}           realistic starting prices
  TICKER_PARAMS        {ticker: {sigma, mu}}     annualized vol / drift
  DEFAULT_PARAMS       {sigma: 0.25, mu: 0.05}   for unknown tickers
  CORRELATION_GROUPS   {"tech": {...}, "finance": {...}}
  INTRA_TECH_CORR=0.6, INTRA_FINANCE_CORR=0.5, CROSS_GROUP_CORR=0.3, TSLA_CORR=0.3

simulator.py
  GBMSimulator          synchronous, no asyncio, no cache. Pure state machine.
    __init__(tickers, dt, event_probability, rng)
    step() -> dict[str, float]          advance one tick for every ticker
    add_ticker(t) / remove_ticker(t)    rebuilds the Cholesky factor
    get_price(t) / get_tickers()
    reference_price(t)                  NEW: first price of this ticker's life
    _rebuild_cholesky(), _pairwise_correlation(a, b)

  SimulatorDataSource(MarketDataSource) the async adapter
    __init__(price_cache, update_interval=0.5, event_probability=0.001, seed=None)
    start(tickers)      build GBMSimulator, seed cache, spawn _run_loop task
    stop()              cancel task (idempotent)
    add_ticker(t)       sim.add_ticker + immediate cache write (priced instantly)
    remove_ticker(t)    sim.remove_ticker + cache.remove
    _run_loop()         while True: step → cache.update(...) → sleep(interval)
```

Why the split: `GBMSimulator` can be unit-tested synchronously with a fixed seed (thousands of steps in milliseconds, no event loop), and `SimulatorDataSource` stays a thin, obviously correct loop.

## 3. The price model

### 3.1 GBM step

For each ticker *i*, each tick:

```
S_i(t+Δt) = S_i(t) · exp( (μ_i − σ_i²/2)·Δt + σ_i·√Δt · Z_i )
```

- `μ` = annualized drift, `σ` = annualized volatility, `Z` = correlated standard normal (§4)
- The exponential form guarantees **prices stay positive** and gives log-normal returns.
- The `−σ²/2` term (Itô correction) makes the *expected* price grow at exactly `μ`.

### 3.2 Time step

Volatility is annualized over **trading time**, so Δt is one tick as a fraction of a trading year:

```
TRADING_SECONDS_PER_YEAR = 252 days × 6.5 h × 3600 s = 5,896,800
Δt = 0.5 / 5,896,800 ≈ 8.48e-8           √Δt ≈ 2.91e-4
```

The simulator runs around the clock but treats every second as a trading second, so a ticker moves as much in one wall-clock hour as a real stock does in one trading hour.

### 3.3 What that looks like (1σ moves)

| Ticker | Seed | σ | per tick (500 ms) | per minute | per hour |
|---|---|---|---|---|---|
| AAPL | $190 | 0.22 | ±$0.012 | ±$0.13 | ±$1.03 (0.54%) |
| JPM | $195 | 0.18 | ±$0.010 | ±$0.11 | ±$0.87 (0.45%) |
| TSLA | $250 | 0.50 | ±$0.036 | ±$0.40 | ±$3.09 (1.24%) |
| NVDA | $800 | 0.40 | ±$0.093 | ±$1.02 | ±$7.91 (0.99%) |

Takeaways:
- Most ticks move a cent or more, so after rounding to 2 dp nearly every tick flashes green or red. Low-priced, low-vol tickers occasionally round to "flat", which is fine.
- Drift is irrelevant at demo timescales: μ = 5%/yr is about +0.003% per hour. It exists for model correctness, not for visible trend.
- Sparklines (≤200 points ≈ 100 s) show genuine wiggle. The main chart over 10–30 minutes shows a recognizable random walk.

### 3.4 Random events ("drama")

After the GBM step, each ticker independently has probability `p = 0.001` per tick of a shock:

```python
if rng.random() < p:
    S *= 1 + rng.uniform(0.02, 0.05) * rng.choice([-1, 1])
```

- With 10 tickers at 2 ticks/s, that's 0.02 events/s: **one somewhere about every 50 s**, and per ticker about every 8 minutes. That's frequent enough to notice in a demo but not chaotic.
- Shocks are idiosyncratic (single ticker, not correlated) and symmetric, so there's no systematic bias.
- They show up as an outsized flash, a visible step in the sparkline, and a heatmap color swing. They're also good fodder for the AI assistant ("NVDA just dropped 4%").
- They're logged at DEBUG.

## 4. Correlation

### 4.1 Correlation matrix by sector

| Pair | ρ |
|---|---|
| Both in `tech` (AAPL, GOOGL, MSFT, AMZN, META, NVDA, NFLX) | 0.6 |
| Both in `finance` (JPM, V) | 0.5 |
| Any pair involving TSLA ("does its own thing") | 0.3 |
| Cross-sector, or any unknown ticker | 0.3 |
| Self | 1.0 |

### 4.2 Generating correlated normals: Cholesky

Build the n×n matrix **C** from the table, factor it once as **C = L·Lᵀ** (`np.linalg.cholesky`), then each tick:

```python
z = rng.standard_normal(n)      # independent N(0,1)
z_corr = L @ z                   # Cov(z_corr) = L·I·Lᵀ = C
```

- Cost: O(n²) per tick for the mat-vec, and O(n³) per rebuild. Rebuilds happen only on add/remove. With n < 50 that's microseconds.
- With 0 or 1 tickers, skip the factor (`L = None`) and use `z` directly.
- **Positive-definiteness:** this block structure (constant cross-correlation, higher within-group correlation) is positive-definite for any group sizes. It's a one-factor model plus group factors. Still, guard the factorization so a future edit to the constants can't crash the loop:

```python
try:
    self._cholesky = np.linalg.cholesky(corr)
except np.linalg.LinAlgError:
    w, v = np.linalg.eigh(corr)                       # clip to nearest PSD
    corr = v @ np.diag(np.clip(w, 1e-6, None)) @ v.T
    d = np.sqrt(np.diag(corr)); corr = corr / np.outer(d, d)
    self._cholesky = np.linalg.cholesky(corr)
    logger.warning("Correlation matrix was not PD; clipped eigenvalues")
```

## 5. Seed prices, parameters and unknown tickers

Default watchlist (in `seed_prices.py`):

| Ticker | Seed | σ | μ | Notes |
|---|---|---|---|---|
| AAPL | 190 | 0.22 | 0.05 | |
| GOOGL | 175 | 0.25 | 0.05 | |
| MSFT | 420 | 0.20 | 0.05 | |
| AMZN | 185 | 0.28 | 0.05 | |
| TSLA | 250 | 0.50 | 0.03 | high vol, low correlation |
| NVDA | 800 | 0.40 | 0.08 | high vol, strong drift |
| META | 500 | 0.30 | 0.05 | |
| JPM | 195 | 0.18 | 0.04 | bank, low vol |
| V | 280 | 0.17 | 0.04 | payments, low vol |
| NFLX | 600 | 0.35 | 0.05 | |

**Unknown tickers** (e.g. the user adds `PYPL` or `ZZZZ`) get `DEFAULT_PARAMS` (σ 0.25, μ 0.05), cross-sector correlation 0.3, and a seed price that is **deterministic per symbol**:

```python
def synthetic_seed_price(ticker: str) -> float:
    h = int.from_bytes(hashlib.sha256(ticker.encode()).digest()[:4], "big")
    return round(20 + (h / 2**32) * 380, 2)          # $20–$400, stable across restarts
```

This replaces the current `random.uniform(50, 300)`. With the random version, removing and re-adding a ticker (or restarting) teleports its price, which breaks the P&L of any position held in it. Optionally, extend `SEED_PRICES` / `CORRELATION_GROUPS` with a few popular symbols (PYPL, AMD, INTC, BAC, GS, DIS, …) so the AI's common suggestions look realistic.

### 5.1 Continuity across restarts (optional)

The simulator has no memory: after a container restart, AAPL is back at $190 while the user's AAPL position has `avg_cost` near wherever it was bought. That's acceptable for a demo, but it makes P&L jump. A cheap fix: `start(tickers, initial_prices=...)`, where the app passes the **most recent trade price per ticker** from the `trades` table (or the last snapshot). The simulator uses those in preference to seeds. This is a few lines in `_add_ticker_internal`, and it's recommended if time permits.

## 6. Daily-change baseline

`GBMSimulator` records `reference_price[t]` = the ticker's price when it entered the simulation (seed or initial price). `SimulatorDataSource` passes it with every `cache.update(..., reference_price=...)`. "Daily change %" in the UI is therefore "change since the simulated session began". It's consistent across all clients and survives page reloads (but not backend restarts, unless §5.1 is done).

## 7. The async loop

```python
class SimulatorDataSource(MarketDataSource):
    name = "simulator"

    async def start(self, tickers: list[str]) -> None:
        self._sim = GBMSimulator(tickers, event_probability=self._event_prob,
                                 rng=np.random.default_rng(self._seed))
        for t in tickers:                                   # cache warm before first request
            self._write(t, self._sim.get_price(t))
        self._task = asyncio.create_task(self._run_loop(), name="simulator-loop")

    async def _run_loop(self) -> None:
        while True:
            try:
                for t, p in self._sim.step().items():
                    self._write(t, p)
            except Exception:
                logger.exception("Simulator step failed")  # never kill the loop
            await asyncio.sleep(self._interval)

    def _write(self, t: str, p: float) -> None:
        self._cache.update(t, p, reference_price=self._sim.reference_price(t))
```

- Runs on the event loop thread. `step()` for 10–50 tickers costs microseconds, so there's no need for a thread.
- `sleep(interval)` after the work gives a cadence of `interval + step_time`. The drift from wall-clock time doesn't matter.
- `add_ticker` writes the new ticker's price to the cache immediately, so the watchlist row and trade bar work at once (no "no price yet" state in simulator mode).
- `remove_ticker` removes it from the sim (rebuilds Cholesky) and from the cache.
- add/remove/step all run on the event loop thread, so the simulator's internal dicts need no lock.

## 8. Tunables

| Parameter | Where | Default | Effect |
|---|---|---|---|
| `update_interval` | `SimulatorDataSource` | 0.5 s | Tick cadence (PLAN: ~500 ms) |
| `event_probability` | `SimulatorDataSource` | 0.001 | Shock frequency per ticker per tick |
| `seed` | `SimulatorDataSource` | `None` (random) | Fixed seed gives reproducible price paths (tests) |
| `dt` | `GBMSimulator` | 0.5 / 5,896,800 | Raise it to "fast-forward" (e.g. ×10 for livelier demos) |
| σ, μ, seeds, groups, ρ | `seed_prices.py` | table above | Per-ticker character |

No new env vars are needed. If livelier demos are wanted later, a `SIM_SPEED` multiplier on `dt` is the single knob to add.

## 9. Testing

All tests use `GBMSimulator(..., rng=np.random.default_rng(42))` for determinism. Replace every `random.*` and `np.random.*` global call with the injected generator.

| Test | Assertion |
|---|---|
| Prices stay positive | 100k steps, all prices > 0 |
| Volatility calibration | Std of log-returns over 50k steps ≈ σ·√Δt (±5%), events disabled |
| Drift calibration | Mean log-return ≈ (μ − σ²/2)·Δt over many paths (loose tolerance) |
| Correlation | Empirical corr of log-returns: AAPL–MSFT ≈ 0.6, JPM–V ≈ 0.5, AAPL–JPM ≈ 0.3, TSLA–NVDA ≈ 0.3 (±0.05) |
| Events | `event_probability=1.0`: every tick moves ≥ 2% from the pure-GBM path; `=0.0`: never |
| Add/remove | Cholesky shape tracks n; remove then step works; adding an existing ticker is a no-op |
| Unknown ticker | Seed is in [$20, $400], identical across two simulator instances, and gets default params |
| Reference price | Equals the initial price and does not change across steps |
| Cholesky guard | A non-PD matrix injected via patched constants doesn't raise |
| Data source | `start()` populates the cache before returning; after `stop()` the cache version stops changing; `add_ticker` is priced immediately |

## 10. Change list (1–4 implemented 2026-12-24; optional 5–6 not done)

| # | Change | Why |
|---|---|---|
| 1 | Inject `rng: np.random.Generator` (and `seed` on the data source); drop the `random` module | Deterministic tests |
| 2 | Deterministic `synthetic_seed_price()` for unknown tickers | Prices stop teleporting on re-add/restart |
| 3 | Track `reference_price` per ticker and pass it to the cache | Daily change % (PLAN §13.1 #1) |
| 4 | Cholesky try/except with eigenvalue clipping | Robustness to future constant edits |
| 5 | *(optional)* `initial_prices` on `start()` | P&L continuity across restarts |
| 6 | *(optional)* extend seeds/groups with ~10 popular symbols | More realistic AI-suggested tickers |

The GBM math, correlation scheme, event model, defaults and async loop in the current code are sound and stay as they are.
