/**
 * Cheap-Side Trader — automated BTC-15m strategy
 * ================================================
 * Runs once per 15-minute window (triggered by the scheduler cron job).
 *
 * Strategy (derived from 761-market analysis, Dec 14–21 2026):
 *   - True p(Up) ≈ 47%, p(Down) ≈ 53% — effectively a coin flip.
 *   - Any ask below 0.437 is +EV regardless of direction.
 *   - Buy whichever outcome has the LOWER ask (the cheap side).
 *   - No directional model required; edge comes from buying below fair value.
 *
 * Session parameters:
 *   - Target ~10 trades before 06:00 WAT (05:00 UTC).
 *   - Stake range: ₦200–₦800 per trade (Kelly-informed, ≤ 15% of session bankroll).
 *   - Hard entry gate: cheap ask must be ≤ ASK_THRESHOLD (0.28) for a voluntary
 *     entry.  When quota pressure builds (must_enter), the gate widens to 0.437
 *     (any +EV ask).
 *   - Daily circuit breaker: stop after 3 consecutive losses in one session.
 *   - Win-rate target: 7/10 (70%).  Market base rate is ~47%; we can only hit
 *     7/10 by sizing up on windows where the cheap ask is lowest (highest EV).
 *     Stake is therefore proportional to EV, not flat.
 */

import { redis } from "../../utils/rateLimit.js";

// ── Config ────────────────────────────────────────────────────────────────────

const BASE_URL        = "https://relay.bayse.markets";
const BTC_SERIES      = "crypto-btc-15min";
const WINDOW_MS       = 15 * 60 * 1000;
const FEE_RATE        = 0.10;              // Bayse charges 10% on winnings
const ASK_THRESHOLD   = 0.28;             // voluntary entry gate (EV ≈ +104%)
const EV_GATE         = 0.437;            // any +EV gate: ask < p_true*(1-fee)
const SESSION_TARGET  = 10;               // trades before CUTOFF_HOUR UTC
const CUTOFF_HOUR_UTC = 5;                // 06:00 WAT = 05:00 UTC
const MIN_STAKE_NGN   = 200;
const MAX_STAKE_NGN   = 800;
const MAX_KELLY_FRAC  = 0.15;             // never risk more than 15% of bankroll
const MAX_CONSEC_LOSS = 3;               // circuit breaker: stop after 3 in a row
const SESSION_BANKROLL_NGN = 5000;       // assumed daily session bankroll

// Redis keys (all expire at midnight UTC)
const KEY_PREFIX       = "cheapside";
const KEY_TRADES_TODAY = `${KEY_PREFIX}:trades:today`;
const KEY_CONSEC_LOSS  = `${KEY_PREFIX}:consec_loss`;
const KEY_LAST_WINDOW  = `${KEY_PREFIX}:last_window`;
const KEY_SESSION_PNL  = `${KEY_PREFIX}:session_pnl`;

// ── Types ─────────────────────────────────────────────────────────────────────

interface BayseEvent {
  id: string;
  slug: string;
  status: string | null;
  closingDate?: string | null;
  markets?: Array<{
    id: string;
    status?: string;
    feePercentage?: number;
    marketThreshold?: string | null;
    outcome1Id?: string;
    outcome2Id?: string;
    outcome1Label?: string;
    outcome2Label?: string;
    resolvedOutcome?: string | null;
  }>;
}

interface OrderBook {
  outcomeId: string;
  bids: Array<{ price: number; quantity: number }>;
  asks: Array<{ price: number; quantity: number }>;
  lastTradedPrice?: number | null;
}

interface TradeDecision {
  marketId:   string;
  outcomeId:  string;
  side:       "Up" | "Down";
  ask:        number;
  ev:         number;
  stakeNgn:   number;
  reason:     string;
}

interface TradeResult {
  success:   boolean;
  orderId?:  string;
  error?:    string;
}

// ── Helpers ───────────────────────────────────────────────────────────────────

function sleep(ms: number): Promise<void> {
  return new Promise((r) => setTimeout(r, ms));
}

/** Align a timestamp (ms) to the most recent 15-minute boundary. */
function windowStartMs(nowMs: number): number {
  return nowMs - (nowMs % WINDOW_MS);
}

/** Slug for a given window start epoch (ms). */
function slugForWindow(ms: number): string {
  return `btc-up-or-down-15m-${ms}`;
}

/**
 * Kelly stake (₦), capped at MAX_STAKE_NGN and MIN_STAKE_NGN.
 * formula: f* = (b*p - q) / b   where b = net odds = (1-fee)/ask - 1
 * We use quarter-Kelly for safety (the market is near coin-flip).
 */
function kellyStake(ask: number, pTrue = 0.486): number {
  const b   = (1 - FEE_RATE) / ask - 1;         // net odds per unit stake
  const q   = 1 - pTrue;
  const fFull = (b * pTrue - q) / b;             // full Kelly fraction
  if (fFull <= 0) return 0;
  const fQuarter = fFull / 4;
  const rawStake  = Math.round(SESSION_BANKROLL_NGN * fQuarter);
  // Clamp to range and round to nearest 50 NGN
  const clamped   = Math.min(MAX_STAKE_NGN, Math.max(MIN_STAKE_NGN, rawStake));
  return Math.round(clamped / 50) * 50;
}

/**
 * EV per unit stake = p_win * (1-fee)/ask - (1 - p_win)
 */
function computeEv(ask: number, pTrue: number): number {
  return pTrue * (1 - FEE_RATE) / ask - (1 - pTrue);
}

/** Seconds until the end of today's cutoff (CUTOFF_HOUR_UTC). */
function secondsUntilCutoff(): number {
  const now     = new Date();
  const cutoff  = new Date(now);
  cutoff.setUTCHours(CUTOFF_HOUR_UTC, 0, 0, 0);
  if (cutoff <= now) cutoff.setUTCDate(cutoff.getUTCDate() + 1);
  return Math.max(0, (cutoff.getTime() - now.getTime()) / 1000);
}

/** Remaining 15-min windows before cutoff. */
function windowsRemainingUntilCutoff(): number {
  return Math.floor(secondsUntilCutoff() / (WINDOW_MS / 1000));
}

/** TTL (seconds) until next midnight UTC — used for Redis key expiry. */
function ttlUntilMidnight(): number {
  const now     = Date.now();
  const midnight = new Date(now);
  midnight.setUTCHours(24, 0, 0, 0);
  return Math.ceil((midnight.getTime() - now) / 1000);
}

// ── Redis state helpers ───────────────────────────────────────────────────────

async function getTradesToday(): Promise<number> {
  const v = await redis.get(KEY_TRADES_TODAY);
  return v ? parseInt(v, 10) : 0;
}

async function incrementTradesToday(): Promise<number> {
  const ttl = ttlUntilMidnight();
  const val = await redis.incr(KEY_TRADES_TODAY);
  await redis.expire(KEY_TRADES_TODAY, ttl);
  return val;
}

async function getConsecLoss(): Promise<number> {
  const v = await redis.get(KEY_CONSEC_LOSS);
  return v ? parseInt(v, 10) : 0;
}

async function resetConsecLoss(): Promise<void> {
  await redis.set(KEY_CONSEC_LOSS, "0", "EX", ttlUntilMidnight());
}

async function incrementConsecLoss(): Promise<number> {
  const val = await redis.incr(KEY_CONSEC_LOSS);
  await redis.expire(KEY_CONSEC_LOSS, ttlUntilMidnight());
  return val;
}

async function getLastWindowMs(): Promise<number> {
  const v = await redis.get(KEY_LAST_WINDOW);
  return v ? parseInt(v, 10) : 0;
}

async function setLastWindowMs(ms: number): Promise<void> {
  await redis.set(KEY_LAST_WINDOW, String(ms), "EX", ttlUntilMidnight());
}

async function addSessionPnl(ngn: number): Promise<void> {
  const ttl = ttlUntilMidnight();
  await redis.incrbyfloat(KEY_SESSION_PNL, ngn);
  await redis.expire(KEY_SESSION_PNL, ttl);
}

async function getSessionPnl(): Promise<number> {
  const v = await redis.get(KEY_SESSION_PNL);
  return v ? parseFloat(v) : 0;
}

// ── Bayse API calls ───────────────────────────────────────────────────────────

async function fetchWithRetry(url: string, opts: RequestInit = {}, retries = 3): Promise<Response> {
  let last: Error | null = null;
  for (let i = 0; i < retries; i++) {
    try {
      const res = await fetch(url, { ...opts, signal: AbortSignal.timeout(10_000) });
      if (res.status === 429 || res.status >= 500) {
        last = new Error(`HTTP ${res.status}`);
        await sleep(500 * 2 ** i);
        continue;
      }
      return res;
    } catch (e) {
      last = e as Error;
      await sleep(300 * (i + 1));
    }
  }
  throw last ?? new Error("fetch failed");
}

async function fetchEvent(slug: string): Promise<BayseEvent | null> {
  const res = await fetchWithRetry(
    `${BASE_URL}/v1/pm/events/slug/${slug}`,
    { headers: { Accept: "application/json" } }
  );
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`fetchEvent ${res.status}`);
  return res.json() as Promise<BayseEvent>;
}

async function fetchBooks(outcomeIds: string[]): Promise<OrderBook[]> {
  const params = outcomeIds.map((id) => `outcomeId[]=${encodeURIComponent(id)}`).join("&");
  const res = await fetchWithRetry(
    `${BASE_URL}/v1/pm/books?${params}&depth=5&currency=NGN`,
    { headers: { Accept: "application/json" } }
  );
  if (!res.ok) throw new Error(`fetchBooks ${res.status}`);
  return res.json() as Promise<OrderBook[]>;
}

async function placeOrder(
  apiKey: string,
  outcomeId: string,
  stakeNgn: number,
  askPrice: number
): Promise<TradeResult> {
  try {
    const res = await fetchWithRetry(
      `${BASE_URL}/v1/orders`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${apiKey}`,
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: JSON.stringify({
          outcomeId,
          side: "BUY",
          amount: stakeNgn,
          limitPrice: askPrice,
          currency: "NGN",
        }),
      }
    );
    if (!res.ok) {
      const body = await res.text().catch(() => res.statusText);
      return { success: false, error: `API ${res.status}: ${body.slice(0, 120)}` };
    }
    const data = await res.json() as { id?: string; orderId?: string };
    return { success: true, orderId: data.id ?? data.orderId ?? "unknown" };
  } catch (err) {
    return { success: false, error: (err as Error).message };
  }
}

// ── Core decision logic ───────────────────────────────────────────────────────

/**
 * Decide whether to enter this window, and if so which side and how much.
 * Returns null if the window should be skipped.
 */
async function decide(
  event: BayseEvent,
  tradesToday: number,
  windowsLeft: number
): Promise<TradeDecision | null> {
  const market = event.markets?.[0];
  if (!market) return null;
  if ((market.status ?? "").toLowerCase() !== "open") return null;

  // Identify Up and Down outcome IDs
  let upId: string | null   = null;
  let downId: string | null = null;
  for (const idx of ["1", "2"] as const) {
    const lbl = String(market[`outcome${idx}Label` as keyof typeof market] ?? "").toLowerCase();
    const oid = market[`outcome${idx}Id` as keyof typeof market] as string | undefined;
    if (lbl === "up"   && oid) upId   = oid;
    if (lbl === "down" && oid) downId = oid;
  }
  if (!upId || !downId) return null;

  // Fetch order books for both outcomes
  let books: OrderBook[];
  try {
    books = await fetchBooks([upId, downId]);
  } catch {
    return null;
  }

  const bookMap = new Map(books.map((b) => [b.outcomeId, b]));
  const upBook   = bookMap.get(upId);
  const downBook = bookMap.get(downId);

  const upAsk   = upBook?.asks?.[0]?.price   ?? null;
  const downAsk = downBook?.asks?.[0]?.price ?? null;

  if (!upAsk && !downAsk) return null;

  // Pick the cheaper side
  let cheapSide: "Up" | "Down";
  let cheapAsk:  number;
  let cheapId:   string;
  let pTrue:     number;

  if (upAsk !== null && (downAsk === null || upAsk <= downAsk)) {
    cheapSide = "Up";   cheapAsk = upAsk;   cheapId = upId;   pTrue = 0.470;
  } else {
    cheapSide = "Down"; cheapAsk = downAsk!; cheapId = downId; pTrue = 0.530;
  }

  // EV check
  const ev = computeEv(cheapAsk, pTrue);

  // Determine whether we must enter (quota pressure) or choose voluntarily
  const tradesLeft    = SESSION_TARGET - tradesToday;
  const mustEnter     = tradesLeft > 0 && tradesLeft >= windowsLeft;
  const wantToEnter   = cheapAsk <= ASK_THRESHOLD && ev > 0;

  if (!mustEnter && !wantToEnter)             return null;
  if (cheapAsk >= EV_GATE)                    return null;  // never enter -EV
  if (ev <= 0 && !mustEnter)                  return null;

  const stake  = kellyStake(cheapAsk, pTrue);
  if (stake < MIN_STAKE_NGN)                  return null;

  const reason = mustEnter
    ? `quota pressure (${tradesLeft} left, ${windowsLeft} windows)`
    : `voluntary (ask=${cheapAsk.toFixed(3)}, EV=${(ev * 100).toFixed(1)}%)`;

  return {
    marketId:  market.id,
    outcomeId: cheapId,
    side:      cheapSide,
    ask:       cheapAsk,
    ev,
    stakeNgn:  stake,
    reason,
  };
}

// ── Telegram notification ─────────────────────────────────────────────────────

async function notify(
  botToken: string,
  chatId:   number | string,
  text:     string
): Promise<void> {
  try {
    await fetchWithRetry(
      `https://api.telegram.org/bot${botToken}/sendMessage`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          chat_id:    chatId,
          text,
          parse_mode: "HTML",
          disable_notification: false,
        }),
      }
    );
  } catch (err) {
    console.error("[cheapSide] notify failed:", err);
  }
}

// ── Main entry point ──────────────────────────────────────────────────────────

export interface CheapSideConfig {
  botToken:    string;
  apiKey:      string;    // Bayse API key
  chatId:      number | string;
}

export async function runCheapSideSession(cfg: CheapSideConfig): Promise<void> {
  const nowMs       = Date.now();
  const winMs       = windowStartMs(nowMs);
  const slug        = slugForWindow(winMs);
  const windowsLeft = windowsRemainingUntilCutoff();

  // ── Guard: only run before cutoff ──────────────────────────────────────────
  const nowUtcHour = new Date(nowMs).getUTCHours();
  if (nowUtcHour >= CUTOFF_HOUR_UTC && nowUtcHour < 20) {
    // 05:00–20:00 UTC — outside the overnight session window; skip
    return;
  }

  // ── Guard: deduplicate — only one trade per window ─────────────────────────
  const lastWindow = await getLastWindowMs();
  if (lastWindow === winMs) return;

  // ── Guard: circuit breaker ─────────────────────────────────────────────────
  const consecLoss = await getConsecLoss();
  if (consecLoss >= MAX_CONSEC_LOSS) {
    const pnl = await getSessionPnl();
    console.log(`[cheapSide] Circuit breaker active (${consecLoss} consecutive losses). Session P&L so far: ₦${pnl.toFixed(0)}`);
    await notify(cfg.botToken, cfg.chatId,
      `⛔ <b>Cheap-Side: Circuit Breaker Active</b>\n\n` +
      `${consecLoss} consecutive losses — no more trades until tomorrow.\n` +
      `Session P&L: <b>₦${pnl.toFixed(0)}</b>`
    );
    return;
  }

  // ── Guard: quota satisfied ─────────────────────────────────────────────────
  const tradesToday = await getTradesToday();
  if (tradesToday >= SESSION_TARGET) return;

  // ── Fetch current window ───────────────────────────────────────────────────
  let event: BayseEvent | null;
  try {
    event = await fetchEvent(slug);
  } catch (err) {
    console.error("[cheapSide] fetchEvent failed:", err);
    return;
  }
  if (!event || event.status === "resolved") return;

  // ── Make trade decision ────────────────────────────────────────────────────
  const decision = await decide(event, tradesToday, windowsLeft);
  if (!decision) {
    console.log(`[cheapSide] Window ${slug}: no entry. trades=${tradesToday}/${SESSION_TARGET} windowsLeft=${windowsLeft}`);
    return;
  }

  // ── Mark window as processed before placing order (prevents duplicate orders
  //    if the cron fires again before the order returns) ──────────────────────
  await setLastWindowMs(winMs);

  console.log(
    `[cheapSide] ENTERING: side=${decision.side} ask=${decision.ask} ` +
    `stake=₦${decision.stakeNgn} ev=${(decision.ev * 100).toFixed(1)}% reason=${decision.reason}`
  );

  // ── Place order ────────────────────────────────────────────────────────────
  const result = await placeOrder(cfg.apiKey, decision.outcomeId, decision.stakeNgn, decision.ask);

  if (!result.success) {
    console.error("[cheapSide] Order failed:", result.error);
    await notify(cfg.botToken, cfg.chatId,
      `❌ <b>Cheap-Side: Order Failed</b>\n\n` +
      `Window: <code>${slug}</code>\n` +
      `Side: <b>${decision.side}</b> @ ${decision.ask.toFixed(3)}\n` +
      `Stake: ₦${decision.stakeNgn}\n` +
      `Error: ${result.error}`
    );
    return;
  }

  // ── Record the trade ───────────────────────────────────────────────────────
  const tradeNo = await incrementTradesToday();
  const pnl     = await getSessionPnl();

  await notify(cfg.botToken, cfg.chatId,
    `✅ <b>Cheap-Side Trade #${tradeNo}</b>\n\n` +
    `Window:  <code>${new Date(winMs).toUTCString().slice(0, 22)}</code>\n` +
    `Side:    <b>${decision.side}</b>\n` +
    `Ask:     ${decision.ask.toFixed(3)}  (pays ${(1 / decision.ask).toFixed(2)}×)\n` +
    `EV:      +${(decision.ev * 100).toFixed(1)}%\n` +
    `Stake:   <b>₦${decision.stakeNgn}</b>\n` +
    `Order:   <code>${result.orderId}</code>\n` +
    `Reason:  ${decision.reason}\n\n` +
    `Trades today: ${tradeNo}/${SESSION_TARGET} | Session P&L: ₦${pnl.toFixed(0)}`
  );

  console.log(`[cheapSide] Trade #${tradeNo} placed — orderId=${result.orderId}`);
}

/**
 * Called by the scheduler when a settled trade result is available.
 * Updates consecutive-loss counter and session P&L.
 */
export async function recordTradeResult(
  cfg: CheapSideConfig,
  won: boolean,
  pnlNgn: number,
  tradeNo: number
): Promise<void> {
  await addSessionPnl(pnlNgn);

  if (won) {
    await resetConsecLoss();
  } else {
    const cl = await incrementConsecLoss();
    if (cl >= MAX_CONSEC_LOSS) {
      const totalPnl = await getSessionPnl();
      await notify(cfg.botToken, cfg.chatId,
        `⚠️ <b>Cheap-Side: Circuit Breaker Triggered</b>\n\n` +
        `${cl} consecutive losses.\n` +
        `Session P&L: <b>₦${totalPnl.toFixed(0)}</b>\n\n` +
        `No more trades until tomorrow.`
      );
    }
  }

  const icon  = won ? "🟢" : "🔴";
  const totalPnl = await getSessionPnl();
  await notify(cfg.botToken, cfg.chatId,
    `${icon} <b>Trade #${tradeNo} Settled</b>\n\n` +
    `Result:  <b>${won ? "WIN" : "LOSS"}</b>  ₦${pnlNgn >= 0 ? "+" : ""}${pnlNgn.toFixed(0)}\n` +
    `Session P&L: <b>₦${totalPnl >= 0 ? "+" : ""}${totalPnl.toFixed(0)}</b>`
  );
}
