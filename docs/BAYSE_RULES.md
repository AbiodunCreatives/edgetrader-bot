# Bayse Market rules for BTC 15-minute Up/Down markets

Verified on 2026-12-18 from Bayse's official docs and from live public,
read-only responses. Raw responses used by the tests are saved in
`tests/fixtures/` (captured about 17:37 UTC, 18:37 WAT). Nothing here is
guessed; where a rule could not be confirmed, this file says so.

## Endpoints used (public, no key)

| Purpose | Endpoint | Docs |
|---|---|---|
| Health | `GET https://relay.bayse.markets/health` -> `{"status":"ok"}` | https://docs.bayse.markets/api-reference/system/health |
| Series list | `GET /v1/pm/events/series` | https://docs.bayse.markets/api-reference/pm/list-series |
| Events in a series | `GET /v1/pm/events/series/{slug}/lean-events` | https://docs.bayse.markets/api-reference/pm/get-series-events |
| Event by slug | `GET /v1/pm/events/slug/{slug}` | https://docs.bayse.markets/api-reference/pm/get-event-by-slug |
| Order books | `GET /v1/pm/books?outcomeId[]=...&depth=...&currency=USD` | https://docs.bayse.markets/api-reference/pm/order-book |

Base URL: https://docs.bayse.markets/api-reference/introduction

**MCP:** Bayse launched an MCP server. The public endpoint
`https://relay.bayse.markets/mcp/public` works over Streamable HTTP JSON-RPC and
lists the tools `find_markets`, `get_market`, `get_order_book` (top 5 levels,
at most 10 outcome IDs, CLOB markets only), `get_price_history` and
`list_sports_games` (https://docs.bayse.markets/mcp-developers). The recorder
uses REST instead, because the event-by-slug response has richer fields
(`eventThreshold`, `feePercentage`, `resolvedOutcome`, `resolvedAt`). The same
docs say trading bots should use the REST API with API keys. The signed-in MCP
endpoint was not used.

## Markets

- The series slug is **`crypto-btc-15min`**. `crypto-btc-15m` returns an empty list.
- Event slugs follow `btc-up-or-down-15m-<window start epoch ms>`, and windows
  line up with :00, :15, :30 and :45 UTC. Discovery builds the slug from the
  clock and checks it against the event.
- Each event has one market (`type: SINGLE_MARKET`, `engine: CLOB`) with
  `outcome1Label = "Up"` and `outcome2Label = "Down"`, each with its own outcome ID.
- Upcoming windows exist before they start. In them, `eventThreshold` /
  `marketThreshold` are null and the outcome prices are 0. Future windows were
  created about 45 minutes ahead (for example, the 18:00 UTC window was created
  at 17:15 UTC).
- `closingDate` is the end of the window minus 1 ms (for example
  `17:44:59.999Z` for the 17:30 window).
- Example, current window at capture: slug `btc-up-or-down-15m-1797615000000`
  (17:30 UTC start), market `f404bd39-914b-4f03-b08e-1a2dee29949d`, Up
  `7481f3b5-f55f-4ad0-b592-a1f8005e0e6a`, Down
  `656024bb-1106-4b4e-939d-336a41e76043`, price to beat 45293.03.

## Price to beat

`eventThreshold` and `markets[0].marketThreshold` hold the opening value. The
rules text calls it "Opening 60-second TWAP (price to beat)".

## Resolution rule

From the rules text on each market:

- **Up** if the Chainlink 60-second TWAP for BTC/USD at the window end is
  **higher than or equal to** the same TWAP at the window start.
- **Down** if it is lower.
- **A tie resolves Up.**
- Resolution source: https://data.chain.link/streams/btc-usd-twap-60s-streams
  (field `assetSymbolPair = "BTCUSDT_CHAINLINK_TWAP_60"`).
- Resolution comes about 1 to 2 minutes after close: `resolutionDate` is about
  1 minute after the window ends, and `resolvedAt` is slightly later.
- Resolved markets report `resolvedOutcome` as `YES` or `NO`. **Mapping
  YES -> Up and NO -> Down is inferred** from outcome1 being Up and outcome2
  being Down; no doc states it directly. The recorder stores both the raw value
  and the mapped label.

The recorded Coinbase and Kraken spot prices are **not** the Chainlink TWAP, so
they are only a proxy for modelling. They must never be treated as the
settlement price.

## Fees

Source: https://docs.bayse.markets/concepts/fees

- `fee = feeRate x C x P x max(1 - P, 0.5)`, capped at $1,000 per trade (C =
  shares, P = price). This is **different** from the Polymarket-style formula
  in BUILD_SPEC (`shares x rate x p x (1 - p)`). `math/fees.py` has a separate
  `bayse_taker_fee`. Later decision logic must use the Bayse formula.
- On CLOB markets, takers pay and makers pay no fee.
- On buys, the fee comes out of the shares received. On sells, it comes out of
  the proceeds.
- Observed on BTC 15m markets: `feePercentage = 10`, so feeRate = 0.10.
- Open markets showed a maker rebate config with `rebatePercentage = 0.5`.
- Implemented in M2 as `bayse_taker_fee`. Wiring it into EV is left for M3/M4.

## Tick size, minimum order, currency

- **Tick size: not confirmed.** No tick-size field was found in the event
  payload or in the docs checked. The REST place-order docs say a limit price
  must be 0.01 to 0.99; the MCP docs say `limitPrice` 0.001 to 0.999, up to 3
  decimals. Observed book levels sat on a 0.01 grid. The adapter leaves tick
  size unknown.
- Minimum order: `minimumOrderAmount = 1` (USD). NGN minimum order is 100.
- Currencies: `supportedCurrencies = ["USD", "NGN"]`. Prices are 0 to 1. A
  winning share pays $1 or NGN 100.
- Books requested in NGN came back with larger quantities (totals scaled by
  currency), so the recorder always requests `currency=USD`.
- Book payload: `{marketId, outcomeId, timestamp, asks[], bids[],
  lastTradedPrice, lastTradedSide}`; levels are `{price, quantity, total}`.
  Asks come back worst-first (0.99 first) and bids best-first, so the adapter
  sorts both sides itself.
- Books for a future window can be empty.

## Order book access

- REST: public `GET /v1/pm/books` (used by M2, polling).
- WebSocket: docs describe `wss://socket.bayse.markets/ws/v1/markets`, channel
  `orderbook`. The FAQ mentions an older `wss://relay.bayse.markets/v1/ws`.
  Neither was tested in M2.

## Availability / geoblock

- `GET /health` only reports that the service is up.
- **No geoblock or region-availability endpoint was found.** `countryCodes` and
  `regions` on the BTC 15m events were null.
- The startup check therefore confirms reachability and that the series
  returns events, and records `geoblock_known = False`. It does not prove the
  location is allowed to trade. No geoblock-evasion code exists or will be added
  (AGENTS.md section 2.7).
