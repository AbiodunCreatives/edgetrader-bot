# edgetrader-bot

## Status: Python rebuild in progress (Milestone M2)

Following the Phase 0 audit (`AUDIT.md`), the project is being **rebuilt on a clean
Python 3.11+ skeleton** targeting **Bayse Market**, for **BTC Up/Down 15-minute**
binary markets. The goal is a disciplined, **paper-first** decision engine that
only trades when its estimated probability is clearly better than the price it
pays after fees and slippage. Otherwise it passes, and passing is normal.

The old TypeScript Telegram bot (Bayse/Polymarket search, Claude analysis,
in-bot Bayse orders) is still in the repo under `src/bot`, `src/services`, etc.
for reference. It is **legacy** and not part of the rebuild. No files have been
deleted.

| Milestone | Deliverable | Status |
|---|---|---|
| M0 | Audit + plan | Done, confirmed |
| M1 | Python skeleton, `math/` + tests, CI | Done on branch `rebuild/v2-python` |
| M2 | Market discovery + data recorder | Done on branch `rebuild/v2-python` |
| M3–M8 | Model, paper engine, risk, reports, backtest, gated live | Not started |

## Layout (rebuild)

```
src/edgetrader/
  config.py     # settings; TRADING_MODE=paper by default, venue=bayse
  cli.py        # `edgetrader` command (version, config; others arrive later)
  venue/        # VenueAdapter + read-only Bayse public adapter (M2)
  data/         # discovery, BTC feeds, recorder (M2)
  math/         # odds, normalization, EV, Kelly, fees, sample size (M1)
  model/        # probability estimators + calibration (M3)
  strategy/     # decision engine (M4)
  risk/         # limits, sizing, kill switch (M5)
  exec/         # order placement, fill tracking (M4/M8)
  store/        # SQLite schema + recorder storage (M2)
  report/       # CLV, calibration, sample-size reports (M6)
tests/
```

## Setup and tests

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # paper mode by default; no keys needed for public data

pytest                      # unit tests
ruff check src tests        # lint
mypy src tests              # type check

edgetrader version
edgetrader config
```

CI (`.github/workflows/ci.yml`) runs the same three checks on Python 3.11.

## Math module (M1)

`edgetrader.math` holds pure, typed functions from BUILD_SPEC section 3:
odds conversion, break-even probability, overround, proportional / power / Shin
normalization, EV, Kelly and fractional Kelly, cross-venue lock, combo margin,
entry-vs-close price shift, required sample size, taker fee, and fee-aware
taker/maker EV. Unit tests reproduce every worked example in the spec.

Money values use `Decimal`. The fee rate is always passed in by the caller from
market metadata. Bayse's verified fee formula is in `docs/BAYSE_RULES.md`.

## Data recorder (M2)

`edgetrader record` finds the active and next Bayse BTC 15-minute Up/Down
markets and saves order book snapshots, Coinbase and Kraken BTC prices, market
metadata and final outcomes to SQLite. It is read-only and never places orders.

```bash
edgetrader record --db data/recorder.db --interval 2            # runs until stopped
edgetrader record --db data/smoke.db --interval 2 --duration 20 # short smoke test
```

Verified Bayse rules (market IDs and slugs, the Chainlink 60-second TWAP
resolution rule where a tie resolves Up, fees, minimum order, currencies, and
what is still unknown) are in [`docs/BAYSE_RULES.md`](docs/BAYSE_RULES.md).
Bayse's taker fee is `feeRate x shares x price x max(1 - price, 0.5)`, which is
not the Polymarket formula in the build spec. The observed BTC 15-minute fee
rate is 0.10, and makers pay no fee.

## Honest expectations

- Short-window BTC markets are contested by fast, well-funded participants;
  fees (with Bayse's verified formula and the observed 0.10 rate, a taker
  buying at 50 cents pays about 5% of the cost in fees) can erase small edges.
- A run of wins proves little; thin edges need thousands of trades to confirm.
- This project is a research tool. It is not financial advice. Only risk money
  that can be lost entirely.
- No performance claims are made. None will be made unless produced by a
  reproducible, out-of-sample test committed to this repo.

## Legacy TypeScript bot

The previous README described a Telegram prediction-market copilot (grammY,
Express, Supabase, Redis, Anthropic). That code remains unchanged in the repo.
