# Changelog

All notable changes to the Python rebuild are recorded here.

## [Unreleased] - rebuild/v2-python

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

### Open questions for M2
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
