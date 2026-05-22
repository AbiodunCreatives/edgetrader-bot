/**
 * In-bot trade placement on Bayse.
 * Triggered by "Trade on Bayse" button from a signal or search result.
 *
 * Flow:
 *   trade:yes:<marketId>  or  trade:no:<marketId>
 *   → ask for amount
 *   → confirm → place order via Bayse API
 */
import type { Context } from "grammy";
import { InlineKeyboard } from "grammy";
import { getBayseApiKey } from "./connect.js";
import { escapeHtml } from "../../utils/format.js";
import { redis } from "../../utils/rateLimit.js";

const AMOUNT_PRESETS = [1, 5, 10, 25];

interface PendingTrade {
  marketId: string;
  side: "yes" | "no";
}

async function savePendingTrade(telegramId: number, trade: PendingTrade): Promise<void> {
  await redis.set(`trade:pending:${telegramId}`, JSON.stringify(trade), "EX", 300);
}

async function getPendingTrade(telegramId: number): Promise<PendingTrade | null> {
  const raw = await redis.get(`trade:pending:${telegramId}`);
  if (!raw) return null;
  try { return JSON.parse(raw) as PendingTrade; } catch { return null; }
}

async function clearPendingTrade(telegramId: number): Promise<void> {
  await redis.del(`trade:pending:${telegramId}`);
}

/** Called from search.ts "Trade on Bayse" button: trade:yes:<id> or trade:no:<id> */
export async function handleTradeInit(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;

  const parts = (ctx.callbackQuery.data ?? "").split(":");
  const side = parts[1] as "yes" | "no";
  const marketId = parts.slice(2).join(":");

  const apiKey = await getBayseApiKey(ctx.from.id);
  if (!apiKey) {
    await ctx.answerCallbackQuery("Connect your Bayse account first.").catch(() => null);
    await ctx.reply(
      `Connect your Bayse account to trade in-bot.\n\nSend <code>/connect</code> to get started.`,
      { parse_mode: "HTML" }
    );
    return;
  }

  await savePendingTrade(ctx.from.id, { marketId, side });
  await ctx.answerCallbackQuery().catch(() => null);

  const kb = new InlineKeyboard();
  AMOUNT_PRESETS.forEach((amt) => kb.text(`$${amt}`, `trade:amt:${amt}`));
  kb.row().text("Cancel", "trade:cancel");

  await ctx.reply(
    `<b>Trade ${side.toUpperCase()}</b>\n\nMarket: <code>${escapeHtml(marketId)}</code>\n\nChoose amount (USDC):`,
    { parse_mode: "HTML", reply_markup: kb }
  );
}

/** trade:amt:<amount> — user picked a preset amount */
export async function handleTradeAmount(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;

  const amount = parseFloat((ctx.callbackQuery.data ?? "").split(":")[2] ?? "0");
  const pending = await getPendingTrade(ctx.from.id);

  if (!pending) {
    await ctx.answerCallbackQuery("Session expired.").catch(() => null);
    return;
  }

  await ctx.answerCallbackQuery().catch(() => null);

  const kb = new InlineKeyboard()
    .text(`Confirm — ${pending.side.toUpperCase()} $${amount}`, `trade:confirm:${amount}`)
    .row()
    .text("Cancel", "trade:cancel");

  await ctx.editMessageText(
    `<b>Confirm Trade</b>\n\nSide:    <b>${pending.side.toUpperCase()}</b>\nAmount:  <b>$${amount} USDC</b>\nMarket:  <code>${escapeHtml(pending.marketId)}</code>`,
    { parse_mode: "HTML", reply_markup: kb }
  ).catch(() => null);
}

/** trade:confirm:<amount> — execute the trade */
export async function handleTradeConfirm(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;

  const amount = parseFloat((ctx.callbackQuery.data ?? "").split(":")[2] ?? "0");
  const pending = await getPendingTrade(ctx.from.id);

  if (!pending) {
    await ctx.answerCallbackQuery("Session expired.").catch(() => null);
    return;
  }

  const apiKey = await getBayseApiKey(ctx.from.id);
  if (!apiKey) {
    await ctx.answerCallbackQuery("Bayse account not connected.").catch(() => null);
    return;
  }

  await ctx.answerCallbackQuery("Placing order…").catch(() => null);
  await clearPendingTrade(ctx.from.id);

  try {
    const result = await placeBayseOrder({ apiKey, marketId: pending.marketId, side: pending.side, amount });
    await ctx.editMessageText(
      `Order placed.\n\nSide:    <b>${pending.side.toUpperCase()}</b>\nAmount:  <b>$${amount} USDC</b>\nOrder ID: <code>${escapeHtml(result.orderId)}</code>`,
      { parse_mode: "HTML" }
    ).catch(() => null);
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Order failed";
    await ctx.editMessageText(
      `Order failed: ${escapeHtml(msg)}\n\nCheck your Bayse account or try again.`,
      { parse_mode: "HTML" }
    ).catch(() => null);
  }
}

/** trade:cancel */
export async function handleTradeCancel(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;
  await clearPendingTrade(ctx.from.id);
  await ctx.answerCallbackQuery("Cancelled").catch(() => null);
  await ctx.editMessageText("Trade cancelled.", { parse_mode: "HTML" }).catch(() => null);
}

// ── Bayse order API ────────────────────────────────────────────────────────

interface BayseOrderResult {
  orderId: string;
}

async function placeBayseOrder(input: {
  apiKey: string;
  marketId: string;
  side: "yes" | "no";
  amount: number;
}): Promise<BayseOrderResult> {
  // Extract the raw Bayse market ID (strip "bayse_" prefix if present)
  const rawId = input.marketId.startsWith("bayse:bayse_")
    ? input.marketId.slice(12)
    : input.marketId.replace(/^bayse:/, "").replace(/^bayse_/, "");

  const res = await fetch(`https://relay.bayse.markets/v1/orders`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${input.apiKey}`,
      "Content-Type": "application/json",
      Accept: "application/json",
    },
    body: JSON.stringify({
      marketId: rawId,
      side: input.side.toUpperCase(),
      amount: input.amount,
    }),
  });

  if (!res.ok) {
    const body = await res.text().catch(() => res.statusText);
    throw new Error(`Bayse API ${res.status}: ${body}`);
  }

  const data = await res.json() as { id?: string; orderId?: string };
  return { orderId: data.id ?? data.orderId ?? "unknown" };
}
