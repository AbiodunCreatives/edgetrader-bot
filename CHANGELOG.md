# Changelog

All notable changes to the Python rebuild are recorded here.

## [Unreleased] - rebuild/v2-python

### M7 polish: mobile-tight Telegram cards and paper push alerts (2026-12-18)

Changed:
- Option 3 ENTER/PASS cards compacted for phones (about 36 columns): edge and
  cost on separate lines, Beat and Spot/spread on separate lines, `Risk` and
  `Feeds  CB/KR` footer. Same fixed structure for ENTER and PASS.
- `/help`, `/status`, `/positions`, `/report` and kill-switch alerts tightened;
  long verdict sentences wrap at word boundaries.

Added:
- `settlement_card(...)` for settled paper positions (win/loss, payout, cost,
  P&L, bankroll, day P&L).
- `telegram/alerts.py` `AlertWatcher`: read-only watcher that pushes new paper
  ENTER cards and newly settled positions to allowed chats. Startup records
  high-water marks so restarts never replay old alerts; empty allowlist sends
  nothing; missing or older databases are skipped safely.

### M7: Kairos Telegram ops bot, Option 3 cards (2026-12-18)

Added:
- `telegram/cards.py`: locked-in Option 3 (Signal-First Minimalist, blue
  accent) card. ENTER and PASS share the same fixed lines; missing values
  render as `n/a` and are never invented. Kill-switch alert text.
- `telegram/views.py`: read-only (`mode=ro`) status, positions and latest
  decision views; tolerates recorder databases from before schema v2.
- `telegram/bot.py`: minimal httpx Bot API client with long polling, env-only
  `TELEGRAM_BOT_TOKEN` / `TELEGRAM_ALLOWED_CHAT_IDS`, strict chat allowlist
  (fail closed when empty), token redaction in errors and logs, commands
  `/start`, `/help`, `/status`, `/positions`, `/last`, `/report`,
  `/kill <reason>`, `/unkill confirm`. Paper-only: no order or live-mode
  commands; the only writes are the M5 kill switch.
- `edgetrader telegram --db ... [--preview|--dry-run]`.
- `tests/test_telegram.py`.

### M6: Replay backtest, closing-line value and edge report (2026-12-18)

Added:
- `backtest/replay.py`: chronological replay of recorded markets, book
  snapshots, BTC ticks and outcomes through the real M3 baseline model, M4
  decision engine, M4 paper broker (Bayse taker fees, depth walk, latency,
  spread/cancel rules) and M5 risk manager. Only data with
  `received_ts_utc <= t` is visible at a decision time; outcomes are used only
  for settlement after the close. No network access. Lookahead violations are
  counted and reported.
- `report/metrics.py`: net-of-fees P&L, gross vs fees, hit rate, average edge
  vs realized net return, max drawdown, bankroll curve, closing-line value
  (closing mid of the bought side near the window close minus entry VWAP),
  seeded bootstrap 95% confidence intervals for mean net return and mean CLV,
  and honest verdicts: "insufficient sample / no performance claim" below the
  minimum (100 trades by default; 30 for CLV).
- Read-only `edgetrader backtest --db ...` and `edgetrader report --db ...`
  (`--bankroll`, `--min-trades`, `--json`), opening SQLite with `mode=ro`,
  including a calibration summary (model Brier, log loss, market Brier).
- `tests/test_backtest.py`.

### M5: Hard-coded risk controls, kill switch, startup tick preload (2026-12-18)

Added:
- `risk/limits.py`: hard ceilings in code (stake 5% of bankroll per market,
  correlated exposure 5%, total open exposure 20%, daily loss 5%, rolling 7-day
  drawdown 10%, 3 consecutive losses). Settings can only tighten them.
- `risk/kill_switch.py`: kill switch from a flag file and/or persisted SQLite
  state (`kill_switch` table) with reason and timestamp; survives restarts;
  cleared only explicitly.
- `risk/manager.py`: blocks entries on kill switch, feed halt, API error burst,
  daily loss, drawdown, consecutive-loss cooldown, model error rate (recent
  Brier above 0.35 with at least 20 settled forecasts), stake and exposure caps.
  Daily loss and drawdown auto-trip the kill switch. `stake_after_losses` makes
  the no-martingale rule explicit.
- `edgetrader kill on|off|status [--db] [--reason]`.
- Engine accepts `risk_block_reasons` (forces PASS, journaled) and
  `risk_max_stake` (can only shrink the stake).
- Paper broker refuses new orders while the kill switch is tripped and can
  cancel all resting orders.
- Paper runner: risk checks each cycle, kill-switch enforcement (cancels open
  paper orders), API errors counted, settled paper results feed loss limits.
- Startup BTC-tick preload: `edgetrader paper` loads recent ticks from its own
  database (within the volatility lookback, only if the newest is fresh).

Smoke tests (separate DBs under /workspace/edgetrader-smoke): fresh 40 s run had
5 MODEL_UNAVAILABLE warm-up decisions; restarting on the same DB preloaded 16
points and the first decision had a model estimate; with the kill switch on,
all 3 decisions included KILL_SWITCH_TRIPPED. All decisions were PASS.

### M4: Decision engine, paper broker, decision journal (2026-12-18)

Added:
- `strategy/engine.py`: BUILD_SPEC section 6 decision engine. Break-even prices
  with the Bayse fee, overround and normalization, baseline model estimate,
  fee-aware taker EV for Up and Down using the market's own `fee_rate`, maker EV
  with a fill-probability haircut, edge gate
  (`p - (ask + fee_per_share) > k*sigma_p + slippage`, k default 1.0, never below
  1.0 in live mode), spread/depth/minimum-order/time/stale/disagreeing-feed gates,
  fractional Kelly sizing (default 0.25, max 0.5) capped by per-market cap,
  correlated cap (same and previous window) and risk budget, no averaging down.
  Returns a typed `Decision` with reason codes. A large model-vs-market gap is
  recorded as a warning and never increases size.
- `venue/paper.py`: `PaperBroker` implementing `VenueAdapter` over a read-only
  provider. Limit orders only; GTC/IOC/GTD; simulated latency; taker fills walk
  the book (depth-limited, VWAP) with the Bayse taker fee deducted from shares;
  maker fills only when the ask trades strictly through the limit, 0 maker fee;
  auto-cancel before window end; settlement at $1/$0 per share; restore helpers
  for restart.
- `exec/runner.py` and `edgetrader paper` (`--db`, `--interval`, `--duration`,
  `--bankroll`, `--kelly-frac`, `--k-sigma`, `--slippage-bps`). Simulated orders
  only. Journals every decision (ENTER and PASS), persists orders, fills and
  positions, reconciles open orders and positions from SQLite on startup.
- `store/db.py`: schema version 2 adds `cost`, `settled`, `payout`,
  `window_start_utc` to `positions`; helpers for decisions, orders, fills,
  positions.
- `tests/test_strategy.py`, `tests/test_paper_broker.py`.

Live paper smoke test (25 s, 19:05 WAT): 5 decisions, all PASS with
`MODEL_UNAVAILABLE`, because volatility needs at least 5 returns and the runner
starts with no price history. A longer 75 s run: 14 decisions, all PASS
(5 MODEL_UNAVAILABLE, then NEGATIVE_EV / EDGE_BELOW_HURDLE / ZERO_STAKE,
some SPREAD_TOO_WIDE, one INSUFFICIENT_DEPTH). No paper orders.

### M3: Baseline probability model + calibration report (2026-12-18)

Added:
- `model/baseline.py`: baseline `p_up = Phi(ln(S_t/S0) / (sigma*sqrt(tau_eff)))`
  with zero drift. `S_t` is the Coinbase/Kraken spot consensus, a stand-in for the
  Chainlink 60-second TWAP. EWMA realized volatility per square-root second from
  irregular ticks. Bayse TWAP adjustment: before the final 60 s,
  `tau_eff = tau - 40`; inside the final 60 s, the already-averaged part is fixed
  from observed ticks and the remaining variance is reduced (approximation
  documented in the module docstring). Ties resolve Up. Handles ended windows,
  zero/tiny sigma, and missing inputs; clips probabilities to [1e-6, 1 - 1e-6].
  `ModelEstimate` carries `p_hat`, `sigma_p` (default 0.10 until calibrated) and a
  feature snapshot. Market-as-reference helper normalizes Up/Down prices
  (proportional, power or Shin) and flags large model-vs-market gaps as a warning
  to recheck the model.
- `model/calibration.py`: 5% reliability table, Brier score, log loss, logistic
  calibration slope/intercept, naive 50% comparison (Brier 0.25, log loss ln 2),
  empirical `sigma_p` (sqrt of holdout Brier), Platt and isotonic recalibration
  (pure numpy) fitted on the earlier chronological split and scored on the later
  holdout, and a plain-language verdict that says when the sample is too small.
- `model/dataset.py`: builds one forecast per resolved market at a fixed offset
  before window end (default 300 s), using only ticks and books received at or
  before the decision time.
- `edgetrader calibrate --db ... [--min-samples] [--recalibrate none|platt|isotonic]
  [--holdout-frac] [--decision-offset] [--log-run]`. Opens the database read-only;
  `--log-run` appends a `model_runs` row. With too little data it reports how many
  resolved markets are usable and prints no scores.
- `store/db.py`: `insert_model_run`, `count_model_runs`.
- `tests/test_model.py`, `tests/test_calibration.py`.

### M2: Bayse discovery, BTC feeds, SQLite recorder (2026-12-18)

Verified Bayse rules are in `docs/BAYSE_RULES.md`.

Added:
- `docs/BAYSE_RULES.md`: verified Bayse BTC 15-minute market discovery, price-to-beat,
  Chainlink 60-second TWAP resolution (ties resolve Up), fee formula, minimum order,
  currencies, order book access, and the missing geoblock endpoint.
- `venue/base.py`: `VenueAdapter` interface (`get_markets`, `get_book`, `place_order`,
  `cancel`, `get_open_orders`, `get_positions`, `get_fee_rate`, `check_availability`)
  plus `MarketInfo`, `OrderBook` and `Availability`.
- `venue/bayse.py`: read-only public REST adapter. Market discovery, order books,
  fee rate from `feePercentage`, and a startup availability check. Trading methods
  raise `NotImplementedError` (live trading is M8, behind hard gates).
- `data/discovery.py`: active and next BTC 15-minute Up/Down markets.
- `data/btc_feeds.py`: Coinbase and Kraken public BTC spot feeds, with UTC receive
  timestamps and venue timestamps where the feed provides one (Kraken does not).
  Cross-feed disagreement is flagged above a configurable bps threshold.
- `data/recorder.py` and `edgetrader record`: polls books, BTC ticks, metadata and
  final outcomes into SQLite. Options: `--db`, `--interval`, `--duration`,
  `--discovery-interval`, `--outcomes-interval`, `--disagreement-bps`, `--depth`.
  Structured JSON logs.
- `store/db.py`: SQLite schema version 1 (`markets`, `book_snapshots`, `btc_ticks`,
  `feed_checks`, `decisions`, `orders`, `fills`, `positions`, `outcomes`,
  `model_runs`), idempotent upserts, timezone-aware UTC ISO timestamps.
- `math/fees.py`: `bayse_taker_fee` using Bayse's published formula, which differs
  from the spec's Polymarket-style formula.
- `timeutil.py`, `logging_setup.py`.
- Tests from real captured Bayse payloads in `tests/fixtures/`.

Changed:
- `BAYSE_API_URL` default is now the verified base `https://relay.bayse.markets`.
- `.gitignore`: `data/` became `/data/` so the `src/edgetrader/data/` package is tracked.

Live read-only smoke test (`edgetrader record --interval 2 --duration 25`,
17:49 UTC / 18:49 WAT): 21 markets, 48 book snapshots, 24 BTC ticks (12 Coinbase,
12 Kraken), 12 feed checks, 0 disagreements, 19 outcomes, 0 errors.

Verification: `pytest` (95 passed), `ruff check src tests`, `mypy src tests` clean
on Python 3.11 and 3.13.

Open for later milestones:
- Tick size is not published; confirm before placing orders.
- YES/NO -> Up/Down mapping is inferred.
- No geoblock endpoint was found; the availability check only proves reachability.

### M1: Python skeleton, core math, tests, CI (2026-12-18)

Decisions confirmed after Phase 0: rebuild on a clean skeleton and port the good
parts; target Bayse Market; use Python 3.11+.

Added:
- `AUDIT.md` (Phase 0 audit).
- `pyproject.toml`: Python >= 3.11, bounded dependencies (`httpx`, `websockets`,
  `pydantic`, `pydantic-settings`, `numpy`, `pandas`; dev: `pytest`, `ruff`,
  `mypy`), `edgetrader` CLI entry point.
  - `numpy` is bounded `<2.3` because newer numpy type stubs use syntax that
    mypy rejects when targeting Python 3.11.
- `src/edgetrader/` layout: `config.py`, `cli.py`, and packages `venue/`,
  `data/`, `math/`, `model/`, `strategy/`, `risk/`, `exec/`, `store/`,
  `report/` (non-math packages are placeholders for later milestones).
- `config.py`: `TRADING_MODE=paper` by default, `venue=bayse`, BTC and
  15-minute windows enforced, Kelly fraction capped at 0.5. `BAYSE_API_URL` is
  left blank on purpose until verified in M2.
- `cli.py`: `edgetrader version` and `edgetrader config`. `record`, `paper`,
  `backtest`, `report`, `calibrate`, `kill`, `live` report "not implemented"
  and exit with code 2. `live` never trades.
- `src/edgetrader/math/`: `odds.py`, `normalize.py`, `ev.py`, `kelly.py`,
  `fees.py`, `stats.py`, with input validation. Implements every function in
  BUILD_SPEC section 3, including `ev_taker` and `ev_maker`.
  - `kelly()` returns the raw value (can be negative); `kelly_stake_fraction()`
    and `fractional_kelly()` clamp negative results to 0.
  - `ev_maker = fill_prob * (p_model / bid - 1)` (makers assumed fee-free).
- `tests/test_math.py`, `tests/test_config.py`: 59 tests, reproducing every
  worked example in BUILD_SPEC section 3 plus invalid-input and edge cases.
- `.github/workflows/ci.yml`: ruff, mypy, pytest on Python 3.11.
- `.env.example`: new Python section with `TRADING_MODE=paper` and placeholders
  only; legacy Telegram-bot variables kept in a separate section.
- `.gitignore`: Python caches, virtualenvs, local databases/data.
- `README.md`: rebuild status, layout, how to run tests, honest expectations.

Not changed: all legacy TypeScript files are kept untouched.

Verification: `pytest` (59 passed), `ruff check src tests`, `mypy src tests`
all clean on Python 3.11 and 3.13.

### Open questions for M2 (answered in M2; see docs/BAYSE_RULES.md)
- Bayse Market: does it list BTC Up/Down 15-minute markets, and at which
  official API endpoints? Verify from Bayse's official docs; do not reuse the
  legacy bot's endpoints without checking.
- Bayse fee schedule: exact taker/maker fee formula and rate.
- Bayse resolution rules for short-window crypto markets: oracle/price source,
  any averaging window, tie handling, tick size, minimum order size.
- Bayse order book access (REST/WebSocket), sequence handling, authentication.
- Which two independent BTC price sources to record.
- Bayse availability/geoblocking rules and the official endpoint to check them.
- Whether to keep or retire the legacy Telegram bot and its live-order flow
  (deletion needs explicit approval).
