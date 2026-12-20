# edgetrader-bot

## Status: Python rebuild in progress (Milestone M7)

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
| M3 | Baseline probability model + calibration report | Done on branch `rebuild/v2-python` |
| M4 | Decision engine, paper broker, decision journal | Done on branch `rebuild/v2-python` |
| M5 | Hard-coded risk controls + kill switch | Done on branch `rebuild/v2-python` |
| M6 | Replay backtest, CLV and edge report | Done on branch `rebuild/v2-python` |
| M7 | Kairos Telegram ops bot (Option 3 cards, paper-only) | Done on branch `rebuild/v2-python` |
| M8 | Gated live trading | Not started |

## Layout (rebuild)

```
src/edgetrader/
  config.py     # settings; TRADING_MODE=paper by default, venue=bayse
  cli.py        # `edgetrader` command (version, config; others arrive later)
  venue/        # VenueAdapter + read-only Bayse public adapter (M2)
  data/         # discovery, BTC feeds, recorder (M2)
  math/         # odds, normalization, EV, Kelly, fees, sample size (M1)
  model/        # baseline probability model + calibration (M3)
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

## Baseline model and calibration (M3)

The baseline estimates P(Up) from how far BTC is from the price to beat, how
much time is left, and how volatile BTC has been recently, adjusted for Bayse's
60-second TWAP settlement (ties resolve Up).

```bash
edgetrader calibrate --db data/recorder.db
edgetrader calibrate --db data/recorder.db --recalibrate platt --holdout-frac 0.3
```

The report shows a reliability table (5% bands), the Brier score (average
squared error of the probability; always saying 50% scores 0.25), log loss
(punishes confident wrong calls; always saying 50% scores about 0.693),
calibration slope/intercept, and the market's own prices for comparison. It
says plainly when there is too little data to judge. `calibrate` reads the
database read-only unless `--log-run` is passed.

## Paper trading (M4)

`edgetrader paper` runs the decision engine on live public Bayse data and
simulates orders. It never places a real order. Every decision, including every
PASS, is written to the `decisions` table with its reason codes.

```bash
edgetrader paper --db data/paper.db --interval 5 --bankroll 1000 --kelly-frac 0.25
```

The engine enters only when the model's edge beats the price plus Bayse's taker
fee by more than `k * sigma_p` plus a slippage buffer, and the market passes the
spread, depth, minimum-order, time-to-expiry and data-freshness checks. The paper
broker fills taker orders by walking the order book and fills resting orders only
if the price trades through the limit.

## Risk controls and kill switch (M5)

Hard limits are written in code and can only be tightened: at most 5% of
bankroll per market, 5% across the same and neighbouring windows, 20% total
open exposure, stop after a 5% daily loss or a 10% drawdown (both trip the kill
switch), and a cooldown after 3 losses in a row. Stale or disagreeing BTC
feeds, bursts of API errors, and a poorly scoring model also block new entries.
Stake size never grows after losses.

```bash
edgetrader kill on --db data/paper.db --reason "manual stop"
edgetrader kill status --db data/paper.db
edgetrader kill off --db data/paper.db
```

While the kill switch is on, open paper orders are cancelled and no new orders
are placed. Creating the file `edgetrader.kill` also trips it. On startup,
`edgetrader paper` preloads recent BTC ticks from its own database so the model
does not need a warm-up period.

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

## Kairos Telegram ops bot (M7, paper-only)

Set `TELEGRAM_BOT_TOKEN` (from @BotFather) and `TELEGRAM_ALLOWED_CHAT_IDS`
(comma-separated chat IDs) in the environment; never commit them. An empty
allowlist refuses to start and ignores every chat. Then run
`edgetrader telegram --db <paper-or-recorder db>`. Commands: `/status`,
`/positions`, `/last` (Option 3 card), `/report`, `/kill <reason>`,
`/unkill confirm`, `/help`. No command can place orders or enable live trading.
`edgetrader telegram --db <db> --preview` renders the messages offline,
read-only, without a token.

