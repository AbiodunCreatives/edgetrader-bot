import { Api, InlineKeyboard } from "grammy";
import { config } from "../../config.js";
import { saveSearchResults } from "../../bot/session.js";
import { escapeHtml, formatVolume } from "../../utils/format.js";
import type { MarketData } from "../markets/types.js";
import type { DbAlertWithUser } from "../../db/queries.js";
import { redis } from "../../utils/rateLimit.js";

const tgApi = new Api(config.BOT_TOKEN);

export async function sendAlert(alert: DbAlertWithUser, market: MarketData): Promise<void> {
  const { telegram_id, condition, threshold } = alert;
  const currentPct = ((market.probability ?? 0) * 100).toFixed(1);

  const condLine =
    condition === "above" ? `above ${threshold}%` :
    condition === "below" ? `below ${threshold}%` :
    "volume spike";

  const text =
    `<b>Alert triggered</b>\n\n` +
    `<b>${escapeHtml(market.question)}</b>\n\n` +
    `Condition  ${condLine}\n` +
    `Current    ${currentPct}%\n` +
    `Volume     ${formatVolume(market.volume)}`;

  await saveSearchResults(telegram_id, [market]);

  const kb = new InlineKeyboard()
    .url("View Market", market.url)
    .text("Set New Alert", "ms:0")
    .row()
    .text("Trade YES", `trade:yes:${market.source}:${market.id}`)
    .text("Trade NO", `trade:no:${market.source}:${market.id}`);

  await tgApi.sendMessage(telegram_id, text, { parse_mode: "HTML", reply_markup: kb });
  void redis.incr("stats:alerts_triggered").catch(() => null);
}

export async function sendDailyPicks(telegramId: number, picks: string): Promise<void> {
  const date = new Date().toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric", timeZone: "UTC" });
  await tgApi.sendMessage(
    telegramId,
    `<b>Daily Picks — ${escapeHtml(date)}</b>\n\n${escapeHtml(picks)}`,
    { parse_mode: "HTML" }
  );
}

/** Fire a proactive edge signal to a user (called by the scheduler when a misprice is detected). */
export async function sendEdgeSignal(
  telegramId: number,
  market: MarketData,
  analysis: string
): Promise<void> {
  const pct = ((market.probability ?? 0) * 100).toFixed(1);

  const text =
    `<b>Edge signal</b>\n\n` +
    `<b>${escapeHtml(market.question)}</b>\n\n` +
    `YES  ${pct}%   Vol  ${formatVolume(market.volume)}\n\n` +
    `─────────────────────\n` +
    `${escapeHtml(analysis)}`;

  await saveSearchResults(telegramId, [market]);

  const kb = new InlineKeyboard()
    .url("View Market", market.url)
    .row()
    .text("Trade YES", `trade:yes:${market.source}:${market.id}`)
    .text("Trade NO", `trade:no:${market.source}:${market.id}`);

  await tgApi.sendMessage(telegramId, text, {
    parse_mode: "HTML",
    link_preview_options: { is_disabled: true },
    reply_markup: kb,
  });
}
