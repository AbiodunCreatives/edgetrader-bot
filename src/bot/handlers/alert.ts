import type { Context } from "grammy";
import { InlineKeyboard } from "grammy";
import { createAlert, getUserAlerts, deleteAlert, getUserByTelegramId } from "../../db/queries.js";
import { getAlertState, saveAlertState, clearAlertState } from "../session.js";
import { escapeHtml } from "../../utils/format.js";
import { checkAlertQuota, buildAlertQuotaCta } from "../../utils/rateLimit.js";
import type { DbAlert } from "../../db/queries.js";
import { redis } from "../../utils/rateLimit.js";

const THRESHOLD_PRESETS = [10, 25, 50, 75, 90];

function thresholdKeyboard(condition: "above" | "below"): InlineKeyboard {
  const kb = new InlineKeyboard();
  THRESHOLD_PRESETS.forEach((pct, i) => {
    kb.text(`${pct}%`, `alt:${condition}:${pct}`);
    if (i === 2) kb.row();
  });
  return kb;
}

function formatAlert(alert: DbAlert, index: number): string {
  const cond = alert.condition === "above" ? "above" : "below";
  return `${index + 1}. ${cond} ${alert.threshold}% — <code>${escapeHtml(alert.market_id)}</code>`;
}

export async function handleAlert(ctx: Context): Promise<void> {
  if (!ctx.from) return;

  const args = (ctx.message?.text ?? "").trim().split(/\s+/).slice(1);
  const sub = args[0]?.toLowerCase();

  if (!sub || sub === "list") { await showAlerts(ctx); return; }

  if (sub === "delete" || sub === "del") {
    const alertId = args[1];
    if (!alertId) { await ctx.reply("Usage: <code>/alert delete &lt;id&gt;</code>", { parse_mode: "HTML" }); return; }
    const user = await getUserByTelegramId(ctx.from.id);
    if (!user) { await ctx.reply("Send /start first.", { parse_mode: "HTML" }); return; }
    await deleteAlert(user.id, alertId);
    await ctx.reply(`Alert <code>${escapeHtml(alertId)}</code> deleted.`, { parse_mode: "HTML" });
    return;
  }

  await ctx.reply("Usage: <code>/alert</code> or <code>/alert delete &lt;id&gt;</code>", { parse_mode: "HTML" });
}

async function showAlerts(ctx: Context): Promise<void> {
  const user = await getUserByTelegramId(ctx.from!.id);
  if (!user) { await ctx.reply("Send /start first.", { parse_mode: "HTML" }); return; }

  const alerts = await getUserAlerts(user.id);

  if (alerts.length === 0) {
    await ctx.reply(
      `<b>Alerts</b>\n\nNo active alerts.\n\nFind a market with /search and tap Set Alert.`,
      { parse_mode: "HTML" }
    );
    return;
  }

  const lines = alerts.map((a, i) => formatAlert(a, i)).join("\n");
  const kb = new InlineKeyboard();
  alerts.slice(0, 5).forEach((a) => kb.text(`Delete #${a.id.slice(0, 6)}`, `ald:${a.id}`).row());

  await ctx.reply(`<b>Alerts</b> (${alerts.length})\n\n${lines}`, { parse_mode: "HTML", reply_markup: kb });
}

export async function handleAlertSetCondition(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;

  const condition = (ctx.callbackQuery.data ?? "").slice(4) as "above" | "below";
  const state = await getAlertState(ctx.from.id);
  if (!state) { await ctx.answerCallbackQuery("Session expired — find a market and tap Set Alert again.").catch(() => null); return; }

  await saveAlertState(ctx.from.id, { ...state, condition });
  await ctx.answerCallbackQuery().catch(() => null);

  await ctx.editMessageText(
    `<b>Set Alert</b>\n\n<i>${escapeHtml(state.marketQuestion.slice(0, 60))}</i>\n\nNotify when probability goes <b>${condition}</b>…\n\nChoose threshold:`,
    { parse_mode: "HTML", reply_markup: thresholdKeyboard(condition) }
  ).catch(() => null);
}

export async function handleAlertSetThreshold(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;

  const parts = (ctx.callbackQuery.data ?? "").split(":");
  const condition = parts[1] as "above" | "below";
  const threshold = parseInt(parts[2] ?? "50", 10);

  const state = await getAlertState(ctx.from.id);
  if (!state) { await ctx.answerCallbackQuery("Session expired.").catch(() => null); return; }

  const user = await getUserByTelegramId(ctx.from.id);
  if (!user) { await ctx.answerCallbackQuery("User not found.").catch(() => null); return; }

  const quota = await checkAlertQuota(ctx.from.id);
  if (!quota.allowed) {
    await ctx.answerCallbackQuery("Alert limit reached").catch(() => null);
    await ctx.reply(buildAlertQuotaCta(quota.current, quota.max!), { parse_mode: "HTML" });
    return;
  }

  try {
    const alert = await createAlert({ user_id: user.id, market_id: state.marketId, condition, threshold });
    void redis.incr("stats:alerts_created").catch(() => null);
    await clearAlertState(ctx.from.id);
    await ctx.answerCallbackQuery("Alert created!").catch(() => null);
    await ctx.editMessageText(
      `Alert set.\n\nNotify when <i>${escapeHtml(state.marketQuestion.slice(0, 70))}</i> goes <b>${condition} ${threshold}%</b>\n\nID: <code>${alert.id}</code>`,
      { parse_mode: "HTML" }
    ).catch(() => null);
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Failed";
    await ctx.answerCallbackQuery(`Error: ${msg.slice(0, 60)}`).catch(() => null);
  }
}

export async function handleAlertDelete(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;

  const alertId = (ctx.callbackQuery.data ?? "").slice(4);
  const user = await getUserByTelegramId(ctx.from.id);
  if (!user) { await ctx.answerCallbackQuery("User not found.").catch(() => null); return; }

  try {
    await deleteAlert(user.id, alertId);
    await ctx.answerCallbackQuery("Deleted").catch(() => null);
    await showAlerts(ctx).catch(() => null);
  } catch {
    await ctx.answerCallbackQuery("Could not delete alert.").catch(() => null);
  }
}
