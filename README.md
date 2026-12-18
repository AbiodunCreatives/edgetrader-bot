# edgetrader-bot

## Status: Python rebuild in progress (Milestone M1)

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
| M2 | Market discovery + data recorder | Not started |
| M3–M8 | Model, paper engine, risk, reports, backtest, gated live | Not started |

## Layout (rebuild)

```
src/edgetrader/
  config.py     # settings; TRADING_MODE=paper by default, venue=bayse
  cli.py        # `edgetrader` command (version, config; others arrive later)
  venue/        # venue adapter interface + paper broker (later)
  data/         # price feeds, order book, market discovery (M2)
  math/         # odds, normalization, EV, Kelly, fees, sample size (M1)
  model/        # probability estimators + calibration (M3)
  strategy/     # decision engine (M4)
  risk/         # limits, sizing, kill switch (M5)
  exec/         # order placement, fill tracking (M4/M8)
  store/        # SQLite journal (M4)
  report/       # CLV, calibration, sample-size reports (M6)
tests/
```

## Setup and tests

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # paper mode by default; no keys needed for M1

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

Money values use `Decimal`. The fee rate is always passed in by the caller;
Bayse Market's actual fee formula and rate still need to be verified from
Bayse's official documentation (M2).

## Honest expectations

- Short-window BTC markets are contested by fast, well-funded participants;
  fees (roughly 2.5% of stake near 50 cents for takers, at the rate quoted in
  the spec, which is not yet verified for Bayse) can erase small edges.
- A run of wins proves little; thin edges need thousands of trades to confirm.
- This project is a research tool. It is not financial advice. Only risk money
  that can be lost entirely.
- No performance claims are made. None will be made unless produced by a
  reproducible, out-of-sample test committed to this repo.

## Legacy TypeScript bot

The previous README described a Telegram prediction-market copilot (grammY,
Express, Supabase, Redis, Anthropic). That code remains unchanged in the repo.
