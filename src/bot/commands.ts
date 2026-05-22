import { Bot } from "grammy";
import type { Context } from "grammy";
import { upsertUser } from "../db/queries.js";
import { checkRateLimit, buildUpgradeCta, type RateLimitedAction } from "../utils/rateLimit.js";
import { config } from "../config.js";

import { handleStart, handleNavCallback } from "./handlers/start.js";
import { handleSearch, handleMarketSelect, handleMarketAction } from "./handlers/search.js";
import { handleAlert, handleAlertSetCondition, handleAlertSetThreshold, handleAlertDelete } from "./handlers/alert.js";
import { handleConnect, handleConnectCallback } from "./handlers/connect.js";
import { handleTradeInit, handleTradeAmount, handleTradeConfirm, handleTradeCancel } from "./handlers/trade.js";

export function registerCommands(bot: Bot): void {
  // ── Middleware: upsert user on every interaction ──────────────────────────
  bot.use(async (ctx: Context, next) => {
    if (ctx.from && !ctx.from.is_bot) {
      upsertUser(ctx.from.id, ctx.from.username).catch((err) =>
        console.error("[bot:middleware] upsertUser failed:", err)
      );
    }
    await next();
  });

  // ── Commands ──────────────────────────────────────────────────────────────
  bot.command("start",   wrap(handleStart));
  bot.command("search",  withRateLimit("search", handleSearch));
  bot.command("alert",   wrap(handleAlert));
  bot.command("connect", wrap(handleConnect));

  // ── Callback queries ──────────────────────────────────────────────────────
  bot.callbackQuery(/^nav:/,        wrap(handleNavCallback));
  bot.callbackQuery(/^ms:\d+$/,     wrap(handleMarketSelect));
  bot.callbackQuery(/^ma:/,         wrap(handleMarketAction));
  bot.callbackQuery(/^als:/,        wrap(handleAlertSetCondition));
  bot.callbackQuery(/^alt:/,        wrap(handleAlertSetThreshold));
  bot.callbackQuery(/^ald:/,        wrap(handleAlertDelete));
  bot.callbackQuery(/^connect:/,    wrap(handleConnectCallback));
  bot.callbackQuery(/^trade:yes:/,  wrap(handleTradeInit));
  bot.callbackQuery(/^trade:no:/,   wrap(handleTradeInit));
  bot.callbackQuery(/^trade:amt:/,  wrap(handleTradeAmount));
  bot.callbackQuery(/^trade:confirm:/, wrap(handleTradeConfirm));
  bot.callbackQuery("trade:cancel", wrap(handleTradeCancel));

  // ── Global error handler ──────────────────────────────────────────────────
  bot.catch((err) => {
    console.error(`[bot] Unhandled error for update ${err.ctx.update.update_id}:`, err.error);
    err.ctx.reply("Something went wrong. Please try again.").catch(() => null);
  });
}

function wrap(handler: (ctx: Context) => Promise<void>): (ctx: Context) => Promise<void> {
  return async (ctx: Context) => {
    if (ctx.callbackQuery) await ctx.answerCallbackQuery().catch(() => null);
    const id = ctx.update.update_id;
    const name = handler.name || "(anonymous)";
    console.log(`[bot] update=${id} handler=${name}`);
    try {
      await handler(ctx);
      console.log(`[bot] update=${id} handler=${name} - done`);
    } catch (err) {
      console.error(`[bot] update=${id} handler=${name} - error:`, err);
      await ctx.reply("Something went wrong, please try again.").catch(() => null);
    }
  };
}

function withRateLimit(
  action: RateLimitedAction,
  handler: (ctx: Context) => Promise<void>
): (ctx: Context) => Promise<void> {
  return wrap(async (ctx: Context) => {
    if (!ctx.from) return;
    if (config.ADMIN_TELEGRAM_ID && ctx.from.id === config.ADMIN_TELEGRAM_ID) {
      await handler(ctx); return;
    }
    const result = await checkRateLimit(ctx.from.id, action);
    if (!result.allowed) {
      await ctx.reply(buildUpgradeCta(action, result.tier), { parse_mode: "HTML" });
      return;
    }
    await handler(ctx);
  });
}
