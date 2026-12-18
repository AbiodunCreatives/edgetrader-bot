# AUDIT.md — edgetrader-bot (Phase 0)

Repo: https://github.com/AbiodunCreatives/edgetrader-bot
Audited commit: \`7c18dd5\` ("refactor: strip to core edge signal bot, add Bayse connect + in-bot trade placement"), 22 May 2026, 13:39 WAT
Audit date: 18 Dec 2026
Scope: read-only inspection of the working tree and full git history. No code changed, nothing committed or pushed, nothing run against a venue.

> Quick definitions used below.
> **Edge**: your estimated probability minus the probability the market is charging you (price + fees + slippage). Positive edge is the only reason to trade.
> **EV (expected value)**: the average profit or loss per $1 if you repeated the bet many times.
> **Kelly sizing**: a formula that turns edge and odds into a stake as a fraction of bankroll. *Fractional* Kelly uses a slice of that (e.g. 25%) to be safer.
> **Calibration**: whether outcomes the model calls "70%" really happen about 70% of the time.
> **CLOB**: central limit order book, where buyers and sellers post orders at prices (Polymarket's model).
> **Paper trading**: simulated trading with no real money.

---

## 1. Inventory

| Item | Finding |
|---|---|
| Language | TypeScript (strict mode), ESM, run directly with \`tsx\`. One standalone Python script (\`test_price.py\`). |
| Runtime | \`Dockerfile\` uses \`node:22-alpine\`; package manager pinned to \`pnpm@10.30.3\`. Local box has Node v24.24.0. |
| Dependencies | \`package.json\` uses caret ranges (\`^\`) for everything, so versions are **not pinned** there: \`@anthropic-ai/sdk ^0.78.0\`, \`@supabase/supabase-js ^2.98.0\`, \`dotenv ^17.3.1\`, \`express ^5.2.1\`, \`grammy ^1.41.0\`, \`ioredis ^5.10.0\`, \`node-cron ^4.2.1\`, \`tsx ^4.21.0\`, \`zod ^4.3.6\`; dev: \`@types/express\`, \`@types/node\`, \`typescript\`. \`pnpm-lock.yaml\` is committed and the Dockerfile installs with \`--frozen-lockfile\`, so builds are reproducible from the lockfile. |
| Entry points | \`src/index.ts\` (Telegram bot via grammY + Express \`/health\` and \`/webhook/:secret\`). \`src/scripts/setWebhook.ts\` (one-off webhook registration). \`test_price.py\` (manual network probe). \`deploy.sh railway|fly\`. |
| Tests | **No.** No test framework, no test script, no \`tests/\`. \`test_price.py\` is a manual live-network probe, not an automated test. |
| CI | **No.** No \`.github/\` directory, no other CI config. \`pnpm typecheck\` exists but nothing runs it automatically. |
| Lint / type-check | \`tsc --noEmit\` via \`pnpm typecheck\`. No linter config. Not run during this audit (would require installing dependencies). |
| Branches / tags | Only \`main\`. No tags. |
| Commits | 11 commits, 3 Mar 2026 to 22 May 2026, all by \`bioduncrypt\`. |
| Last commit | 22 May 2026, 13:39 WAT (\`7c18dd5\`). |
| Deploy config | \`Dockerfile\`, \`railway.toml\`, \`fly.toml\`, \`deploy.sh\`. Static \`landing/index.html\`. |
| Size | 24 TypeScript files under \`src/\`, roughly 3,300 lines. |

Folder tree (tracked files):

\`\`\`
.
├── .claude/settings.local.json   # local Claude Code permission allowlist (should not be committed)
├── .dockerignore
├── .env.example                  # placeholders only
├── .gitignore                    # ignores .env and .env.*
├── Dockerfile
├── LICENSE                       # MIT
├── README.md                     # stale: lists removed commands (/compare, /picks, /game, /portfolio, /stats, /upgrade)
├── deploy.sh
├── fly.toml
├── railway.toml
├── package.json
├── pnpm-lock.yaml
├── tsconfig.json
├── test_price.py                 # manual BTC price probe
├── landing/index.html
└── src/
    ├── index.ts                  # entry: bot, express, webhook, scheduler start
    ├── config.ts                 # zod env validation
    ├── bot/
    │   ├── commands.ts           # /start, /search, /alert, /connect + callbacks
    │   ├── session.ts
    │   └── handlers/{start,search,alert,connect,trade}.ts
    ├── db/{client.ts,queries.ts,schema.sql}   # Supabase Postgres
    ├── scripts/setWebhook.ts
    ├── services/
    │   ├── ai/{analyzer.ts,prompts.ts}        # Claude calls
    │   ├── alerts/{scheduler.ts,notifier.ts}  # cron: alerts every 5 min, daily picks 07:00 UTC
    │   ├── markets/{aggregator,bayse,polymarket,types}.ts
    │   └── price/crypto.ts                    # CoinGecko + Binance spot
    └── utils/{cache,format,rateLimit}.ts      # Redis helpers, tier limits
\`\`\`

---

## 2. What it does today

**In one line:** it is a **Telegram assistant for prediction markets**, not an automated trading bot. A human searches markets, reads a Claude-written analysis, and taps buttons to place a trade on Bayse with their own Bayse API key.

### Venues and data sources (verified from code, not the GitHub description)

| Source | Where in code | What is used |
|---|---|---|
| **Bayse** (\`https://relay.bayse.markets/v1\`) | \`services/markets/bayse.ts\`, \`bot/handlers/trade.ts\`, \`bot/handlers/connect.ts\` | \`GET /pm/events?page&size=50\` (up to 6 pages, cached 5 min in memory) for market lists; \`GET /user/me\` to validate a user's API key; \`POST /orders\` to place a real order. |
| **Polymarket** (\`clob.polymarket.com\`, plus \`gamma-api\` URL in config) | \`services/markets/polymarket.ts\` | Market listing/search only. No Polymarket order placement anywhere. |
| **CoinGecko** then **Binance** spot | \`services/price/crypto.ts\` | One-off spot price for BTC/ETH/SOL, injected into Claude prompts. CoinGecko first, Binance only as a fallback. |
| **Google News RSS** | \`services/ai/analyzer.ts\` | Up to 3 headlines added to generic analysis prompts. |
| **Anthropic Claude** (\`claude-sonnet-4-6\`) | \`services/ai/analyzer.ts\` | Produces the "analysis" text. |
| Telegram, Supabase, Redis | bot, DB, cache/sessions | Infrastructure. |

**Mismatch with the GitHub description** ("monitor BTC, ETH, and SOL 15-minute price markets 24/7 on Bayse market… When edge is detected, you receive the signal instantly"):
- The code fetches **all open Bayse events** (any category) and filters by text search. There is **no filter for 15-minute windows** and no "Up/Down" market logic anywhere (grep for \`15m\`, \`15-min\`, \`up or down\`, \`up/down\` finds nothing relevant).
- There is **no automatic edge-detection job**. \`sendEdgeSignal()\` is defined in \`alerts/notifier.ts\` but **never called**. The scheduler only checks user-set probability/volume alerts every 5 minutes and sends daily picks at 07:00 UTC.
- There is **no Solana code**: no wallet, no Solana RPC, no USDC transfer. "Fund with USDC on Solana" is a Bayse platform feature outside this repo.
- So the description overstates what the code does.

### Strategy logic
- No quantitative model. The "edge" comes from **Claude's free-text opinion** (\`prompts.ts\` asks the model to output "Fair Value", "EV", "BUY YES / BUY NO / PASS"). That output is prose shown to the user; it is **not parsed, not checked, not calibrated, and not reproducible**.
- For crypto markets with a dollar target in the question, the live spot price and the required % move are added to the prompt. The probability estimate is still the LLM's.
- Daily picks: Claude picks 3 markets from the top 15 by volume with probability between 10% and 90%.

### Order execution
- **Manual, user-initiated, real money.** Flow in \`trade.ts\`: tap "Trade YES/NO" → pick amount ($1, $5, $10, $25 presets) → tap Confirm → \`POST /orders\` with \`{marketId, side, amount}\` using the user's Bayse API key as a Bearer token.
- No price, limit, tick size, or order type is sent; the order is effectively "spend $X on this side". The fill price is never read back.
- No check that the order filled, no order tracking, no reconciliation.
- The order request/response schema was **not verified** against Bayse's official docs in this audit; the code assumes \`id\`/\`orderId\` in the response.
- Issues found:
  - The amount is read from the callback data (\`trade:confirm:<amount>\`) and **not validated** against the preset list.
  - The "Trade on Bayse" buttons are offered for **Polymarket search results too** (\`search.ts\` builds \`polymarket:<id>\` keys), so a Polymarket ID could be sent to Bayse's order endpoint.
  - Callback \`trade:confirm\` is not protected against double taps beyond clearing the pending trade, which is fine, but there is no idempotency key.

### Risk controls
- **None for money.** No per-trade cap beyond the $25 preset (which can be bypassed by crafted callback data), no daily loss limit, no exposure cap, no kill switch, no paper mode, no \`TRADING_MODE\` flag.
- Existing "limits" are about API cost and abuse: per-user Telegram rate limits by tier (\`utils/rateLimit.ts\`) and a daily Claude token budget (\`ANTHROPIC_DAILY_TOKEN_BUDGET\`).

### Config
- \`src/config.ts\`: zod-validated env. Required: \`BOT_TOKEN\`, \`ANTHROPIC_API_KEY\`, \`SUPABASE_URL\`, \`SUPABASE_SERVICE_ROLE_KEY\`, \`REDIS_URL\`. Production requires \`WEBHOOK_SECRET\`, a non-default \`WEBHOOK_PATH_SECRET\`, and \`HEALTH_CHECK_TOKEN\`.
- No trading, sizing, or risk configuration exists.

### Secrets handling
- Secrets are read from env / \`.env\`; \`.gitignore\` excludes \`.env\` and \`.env.*\` except \`.env.example\`. \`.env.example\` contains placeholders only.
- **Users' Bayse API keys** are stored in Redis in **plaintext**, with no TTL, under \`bayse:apikey:{telegramId}\`. The code comment says "encrypted at rest by Redis", which is not something the application guarantees.
- The user's key is typed into a Telegram chat as \`/connect YOUR_API_KEY\`, and the bot does **not delete that message**, so the key stays in the chat history.

### Storage
- Supabase schema (\`schema.sql\`): \`users\`, \`markets_cache\`, \`alerts\`, \`portfolio\`, \`game_sessions\`, \`votes\`. \`portfolio\` exists but the portfolio feature was removed in \`7c18dd5\`. No tables for decisions, orders, fills, ticks, or outcomes.

---

## 3. Gap table vs BUILD_SPEC.md

Quality scale: 1 = missing or unusable, 3 = partial/usable base, 5 = meets spec.

| Capability | Exists? | Quality (1-5) | Keep / Refactor / Rewrite / Delete |
|---|---|---|---|
| Venue connection | Partial. Read-only REST clients for Bayse events and Polymarket CLOB listing; user-key Bayse order POST. No adapter interface, no auth for Polymarket, no open orders/positions/cancel. | 2 | Rewrite (behind a \`VenueAdapter\` interface). Keep as reference for endpoint URLs only, after verifying against official docs. |
| Market discovery | Partial. Text search across all Bayse/Polymarket markets. No BTC 15-min Up/Down discovery, no current/next window, token IDs, tick size, min size, fee rate, or resolution rules. | 1 | Rewrite |
| Order book feed | No. Only a single YES price per market (\`yesBuyPrice\`); no book, no WebSocket. | 1 | Rewrite (new) |
| BTC price feed | Partial. CoinGecko + Binance spot, one-shot, fallback only (not two sources compared), no tick recording, no staleness/disagreement checks, no timestamps per source. | 2 | Refactor (keep the two source fetchers, add dual-source comparison, ticks, timestamps) |
| Odds→probability math | No. Market price 0–1 is treated directly as probability. No odds conversion, no break-even. | 1 | Rewrite (new \`math/\`) |
| Margin normalization | No. Overround never computed. | 1 | Rewrite (new) |
| Probability model | No quantitative model. Claude prose estimate only; uncalibrated, non-deterministic. | 1 | Delete from decision path (LLM output is not a probability model); build baseline model from spec §5 |
| EV calc | No code. EV appears only as text the LLM is asked to write. | 1 | Rewrite (new) |
| Fee model | No. | 1 | Rewrite (new) |
| Kelly sizing | No. Fixed user-chosen presets ($1/$5/$10/$25). | 1 | Rewrite (new) |
| Risk limits | No money limits, no kill switch, no paper default. | 1 | Rewrite (new, hard-coded + tests) |
| Paper broker | No. Only live, user-confirmed orders. | 1 | Rewrite (new) |
| Journaling | No decision/order journal. Console logs only; Supabase holds users/alerts. | 1 | Rewrite (new SQLite journal) |
| Backtest | No. | 1 | Rewrite (new) |
| Reporting | No PnL, calibration, CLV, or sample-size reporting. | 1 | Rewrite (new) |
| Tests | No automated tests; no CI. | 1 | Rewrite (new test suite + CI) |

Reusable pieces (small): the CoinGecko/Binance price fetchers, retry-with-backoff pattern in \`bayse.ts\`, zod env validation pattern in \`config.ts\`, Dockerfile/pnpm setup, graceful-shutdown handling. Everything else is Telegram/LLM product code outside BUILD_SPEC §2 scope ("any UI beyond a CLI + simple report" is out of scope).

---

## 4. Security review

**Secrets in working tree and git history: none found.**
- Checked: all 11 commits on the only branch (\`main\`); remote has only \`main\`, no tags.
- Only env file ever committed: \`.env.example\`, whose non-empty values are non-secret defaults (URLs, ports, numeric limits).
- Pattern scan across every commit for Telegram bot tokens, Anthropic \`sk-ant-\` keys, JWTs (Supabase keys), Redis URLs with passwords, private-key blocks, Slack/Discord webhooks, 64-hex private keys, AWS/GitHub/Google keys: **0 matches**.
- Generic "key/secret/token = long value" scan only matched code that reads from \`process.env\` / \`config\`.

Other findings:

| # | Severity | Finding | Location |
|---|---|---|---|
| 1 | **High** | **Real-money orders with no risk limits and no paper mode.** Any Telegram user who connects a Bayse key can place live orders through the bot. No caps, loss limits, or kill switch. | \`src/bot/handlers/trade.ts\` |
| 2 | **High** | **Users' Bayse trading API keys stored in plaintext in Redis**, no TTL; comment claims encryption at rest. The \`/connect <key>\` message is never deleted from Telegram chat. | \`src/bot/handlers/connect.ts\` |
| 3 | Medium | Amount taken from callback data is not validated against the allowed presets; a crafted callback could submit an arbitrary amount. | \`trade.ts\` \`handleTradeAmount\` / \`handleTradeConfirm\` |
| 4 | Medium | Trade buttons are shown for Polymarket results too, but orders always go to Bayse; a Polymarket market ID could be sent to Bayse's order API. | \`src/bot/handlers/search.ts\`, \`alerts/notifier.ts\` |
| 5 | Medium | \`/health\` was made public (commit \`8e3044e\`) although production config still requires \`HEALTH_CHECK_TOKEN\`, which is now unused. It exposes uptime and counts of cached markets, active alerts, and Redis keys. Low sensitivity, but the guard was removed. | \`src/index.ts\` |
| 6 | Low | The webhook URL, which contains \`WEBHOOK_PATH_SECRET\`, is printed to logs at startup and by \`setWebhook.ts\`. Anyone with log access can learn the path secret (header secret still required in prod). | \`src/index.ts\`, \`src/scripts/setWebhook.ts\` |
| 7 | Low | \`setWebhook.ts\` deliberately skips \`config.ts\`, so production secret guards do not apply to it. | \`src/scripts/setWebhook.ts\` |
| 8 | Low | In development, startup runs Redis \`FLUSHDB\`, wiping the whole DB, including stored Bayse API keys if a shared Redis is used. | \`src/index.ts\` |
| 9 | Low | \`.claude/settings.local.json\` is committed. It holds local tool permissions and a local Windows path, no secrets, but is machine-specific. | repo root |
| 10 | Info | Dependencies use \`^\` ranges; mitigated by committed lockfile + \`--frozen-lockfile\` in Docker. No dependency vulnerability scan was run. | \`package.json\` |
| 11 | Info | Unsafe \`eval\`/\`exec\`: **none**. The two \`pipeline.exec()\` hits are Redis pipeline calls. | — |

**Third parties that receive data or funds:**
- Telegram (all user messages), Anthropic (market questions, news headlines), Google News (search terms), Bayse (market reads; **orders and user API keys**), Polymarket (reads), CoinGecko and Binance (reads), Supabase and Redis (storage).
- **Funds:** only through the user-confirmed Bayse order call. No wallet keys or Solana transactions in the repo.
- No geoblock/availability check exists for any venue.

---

## 5. Verdict

**Rebuild on a clean skeleton, port the good parts.**

Why:
- The architecture is a Telegram + LLM assistant, not a decision engine. None of the 16 spec capabilities exists in usable form, and there are no tests and no CI.
- There is no money math at all, so there is nothing to untangle, but also nothing to keep.
- It can place **live real-money orders with no risk limits and no paper mode**, which BUILD_SPEC/AGENTS rules forbid.
- Some small parts are worth porting (listed in §3).

**Venue/scope mismatch (explicit):**
| | Existing repo | BUILD_SPEC target |
|---|---|---|
| Venue | **Bayse** for trading (orders via user API keys); Polymarket read-only for search | **Polymarket-style CLOB**, limit orders, order book feed |
| Markets | Any Bayse/Polymarket market, all categories; BTC/ETH/SOL price-target questions | **BTC Up/Down 15-minute** binary markets only |
| Assets | BTC, ETH, SOL | BTC only |
| Mode | Telegram chat, human decides, real money | Paper-first CLI engine; live only behind hard gates |
| Signal | Claude prose | Calibrated quantitative probability vs fee-aware cost |

Decision needed from the user: **which venue will the rebuild target?** If Bayse 15-minute BTC markets are the real goal, the spec's Polymarket fee formula, order-book endpoints, and resolution rules must be re-verified against Bayse's official docs before M1/M2. If Polymarket is the target, Bayse-specific code is not needed.

Per BUILD_SPEC §1 and AGENTS.md §3, **stop here and wait for user confirmation** before any rebuild.

---

## 6. Migration plan (proposed commits/slices)

Ground rules for every slice: work on a feature branch, tests first, paper mode only, update \`CHANGELOG.md\`, stop and report after each milestone.

0. **Branch + archive decision.** Create \`rebuild/skeleton\`. Keep the current Telegram bot untouched on \`main\` (or tag it \`legacy-telegram-bot\`) so nothing is lost. Confirm venue (Bayse vs Polymarket) and language (keep TypeScript, which is sound, or move to Python 3.11+ as the spec's default). Add \`.env.example\` for the new config; keep secrets out of git.
1. **M1 — \`math/\` + tests + CI.** Pure functions for odds conversion, break-even, overround, proportional/power/Shin normalization, EV, Kelly, fractional Kelly, price shift, required sample; \`taker_fee(shares, price, rate)\` with rate from market metadata. Tests reproduce every worked example in spec §3 exactly. Add CI (typecheck/lint/tests). README gets the "honest expectations" section (spec §13).
2. **M2 — Market discovery + data recorder.** Discover current and next BTC 15-min Up/Down market; record token IDs, window times, tick/min size, fee rate. Read and document the official resolution rules. Order book feed (WebSocket + resync) and two BTC price sources with timestamps and disagreement flags. SQLite tables \`markets\`, \`book_snapshots\`, \`btc_ticks\`, \`outcomes\`. Exit: ≥ 48 h recorded.
3. **M3 — Baseline model + calibration.** \`p_up ≈ Φ(ln(S_t/S0)/(σ√τ))\` adjusted to the verified settlement rule; reliability table, Brier, log loss. Report honestly against a naive 50% baseline.
4. **M4 — Decision engine + paper broker + journal.** \`VenueAdapter\` interface, \`PaperBroker\` (book-walking taker fills, conservative maker fills, fees, latency), decision engine with edge and execution-cost gates, \`Decision\` object, journal every decision including PASS. Exit: 7-day paper run.
5. **M5 — Risk controls + kill switch.** Per-market cap 1%, exposure 3%, daily loss 3%, weekly drawdown 8%, trades/hour, stale-data kill (>3 s), model-health halt, manual \`kill\`. Unit tests that try to violate each limit. No martingale or averaging down.
6. **M6 — Reports + sample-size tracker.** \`edgetrader report\`: PnL after fees, calibration, CLV/entry-vs-close, sample-size tracker with plain-language verdict, variant log, fee drag.
7. **M7 — Backtester.** Event-by-event replay of recorded data, no lookahead, same fees/fills/latency, walk-forward with a holdout touched once; confidence intervals and trade counts required.
8. **M8 — Gated live broker (last).** Only if M6 shows a positive, statistically meaningful entry-vs-close shift net of fees, and only with explicit user approval. Requires \`TRADING_MODE=live\` **and** \`--i-understand-real-money\`, startup availability/geoblock check, startup reconciliation, limit orders only, tiny size.

Housekeeping to carry into the rebuild (not blocking): retire or isolate the legacy Telegram trade flow so it cannot place live orders by accident; if it stays deployed, fix findings #1–#4 in §4 (plaintext Bayse keys, unvalidated amounts, Polymarket IDs sent to Bayse).
