import type { Context } from "grammy";
import { InlineKeyboard } from "grammy";
import { searchAllMarkets } from "../../services/markets/aggregator.js";
import { analyzeMarket } from "../../services/ai/analyzer.js";
import { cacheGet, cacheSet } from "../../utils/cache.js";
import { formatVolume, formatRelativeTime, escapeHtml } from "../../utils/format.js";
import { saveSearchResults, getSearchResults, saveActiveMarket, saveAlertState } from "../session.js";
import type { MarketData } from "../../services/markets/types.js";
import { redis } from "../../utils/rateLimit.js";

const MAX_LABEL_LEN = 42;

function truncate(text: string, max: number): string {
  return text.length <= max ? text : text.slice(0, max - 1) + "…";
}

function marketListKeyboard(markets: MarketData[]): InlineKeyboard {
  const kb = new InlineKeyboard();
  markets.slice(0, 5).forEach((m, i) => {
    const pct = ((m.probability ?? 0) * 100).toFixed(0);
    kb.text(`${truncate(m.question, MAX_LABEL_LEN)} — ${pct}%`, `ms:${i}`).row();
  });
  return kb;
}

function analysisKeyboard(idx: number): InlineKeyboard {
  return new InlineKeyboard()
    .text("Set Alert", `ma:alert:${idx}`)
    .text("Trade on Bayse", `ma:trade:${idx}`)
    .row()
    .text("Refresh", `ma:refresh:${idx}`)
    .text("Back", `ma:back:${idx}`);
}

export function formatMarketCard(m: MarketData): string {
  const pct = ((m.probability ?? 0) * 100).toFixed(1);
  const vol = formatVolume(m.volume);
  const closes = m.endDate ? `Closes ${formatRelativeTime(m.endDate)}` : "No end date";
  return (
    `<b>${escapeHtml(m.question)}</b>\n\n` +
    `YES  ${pct}%\n` +
    `Vol  ${vol}   ${closes}\n` +
    `<a href="${m.url}">View on Bayse</a>`
  );
}

export async function handleSearch(ctx: Context): Promise<void> {
  if (!ctx.from) return;

  const query = (ctx.message?.text ?? "").split(" ").slice(1).join(" ").trim();
  if (!query) {
    await ctx.reply(`Usage: <code>/search &lt;topic&gt;</code>\n\nExample: <code>/search bitcoin halving</code>`, {
      parse_mode: "HTML",
    });
    return;
  }

  await ctx.api.sendChatAction(ctx.chat!.id, "typing").catch(() => null);
  const loading = await ctx.reply(`Searching for <b>${escapeHtml(query)}</b>…`, { parse_mode: "HTML" });

  try {
    const cacheKey = `search:${query.toLowerCase().trim()}`;
    let markets = await cacheGet<MarketData[]>(cacheKey);

    if (!markets) {
      markets = await searchAllMarkets(query, 10);
      if (markets.length > 0) void cacheSet(cacheKey, markets, 3 * 60).catch(() => null);
    }

    if (markets.length === 0) {
      await ctx.api.editMessageText(ctx.chat!.id, loading.message_id,
        `No markets found for "<b>${escapeHtml(query)}</b>". Try broader terms.`,
        { parse_mode: "HTML" }
      );
      return;
    }

    await saveSearchResults(ctx.from.id, markets);
    void redis.incr("stats:searches").catch(() => null);
    void analyzeMarket(markets[0]).catch(() => null); // pre-warm

    await ctx.api.editMessageText(ctx.chat!.id, loading.message_id,
      `Found <b>${markets.length}</b> market${markets.length !== 1 ? "s" : ""} for "<b>${escapeHtml(query)}</b>". Tap one to analyse:`,
      { parse_mode: "HTML", reply_markup: marketListKeyboard(markets) }
    );
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Search failed";
    await ctx.api.editMessageText(ctx.chat!.id, loading.message_id, `Error: ${escapeHtml(msg)}`, { parse_mode: "HTML" }).catch(() => null);
  }
}

export async function handleMarketSelect(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;
  await ctx.answerCallbackQuery("Analysing…").catch(() => null);

  const idx = parseInt((ctx.callbackQuery.data ?? "").slice(3), 10);
  const markets = await getSearchResults(ctx.from.id);
  if (!markets?.[idx]) {
    await ctx.editMessageText("Results expired. Run /search again.", { parse_mode: "HTML" }).catch(() => null);
    return;
  }

  const market = markets[idx];
  await saveActiveMarket(ctx.from.id, market);

  await ctx.editMessageText(
    `${formatMarketCard(market)}\n\n<i>Generating analysis…</i>`,
    { parse_mode: "HTML", link_preview_options: { is_disabled: true } }
  ).catch(() => null);

  try {
    const analysis = await analyzeMarket(market);
    await ctx.editMessageText(
      `${formatMarketCard(market)}\n\n─────────────────────\n${escapeHtml(analysis)}`,
      { parse_mode: "HTML", link_preview_options: { is_disabled: true }, reply_markup: analysisKeyboard(idx) }
    ).catch(() => null);
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Analysis failed";
    await ctx.editMessageText(
      `${formatMarketCard(market)}\n\nAnalysis unavailable: ${escapeHtml(msg)}`,
      { parse_mode: "HTML", link_preview_options: { is_disabled: true }, reply_markup: analysisKeyboard(idx) }
    ).catch(() => null);
  }
}

export async function handleMarketAction(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;

  const parts = (ctx.callbackQuery.data ?? "").split(":");
  const action = parts[1];
  const idx = parseInt(parts[2] ?? "0", 10);

  const markets = await getSearchResults(ctx.from.id);
  const market = markets?.[idx];

  if (!market) {
    await ctx.answerCallbackQuery("Session expired — run /search again.").catch(() => null);
    return;
  }

  switch (action) {
    case "alert": {
      await ctx.answerCallbackQuery().catch(() => null);
      await saveAlertState(ctx.from.id, {
        marketId: `${market.source}:${market.id}`,
        marketQuestion: market.question,
      });
      const kb = new InlineKeyboard()
        .text("Goes ABOVE", "als:above")
        .text("Goes BELOW", "als:below");
      await ctx.reply(
        `<b>Set Alert</b>\n\n<i>${escapeHtml(truncate(market.question, 60))}</i>\n\nNotify me when the probability:`,
        { parse_mode: "HTML", reply_markup: kb }
      );
      break;
    }

    case "trade": {
      await ctx.answerCallbackQuery().catch(() => null);
      const compositeId = `${market.source}:${market.id}`;
      const pct = ((market.probability ?? 0) * 100).toFixed(1);
      const kb = new InlineKeyboard()
        .text(`Trade YES — ${pct}%`, `trade:yes:${compositeId}`)
        .text(`Trade NO — ${(100 - parseFloat(pct)).toFixed(1)}%`, `trade:no:${compositeId}`);
      await ctx.reply(
        `<b>Trade on Bayse</b>\n\n<i>${escapeHtml(truncate(market.question, 60))}</i>\n\nChoose your side:`,
        { parse_mode: "HTML", reply_markup: kb }
      );
      break;
    }

    case "refresh": {
      await ctx.answerCallbackQuery("Refreshing…").catch(() => null);
      try {
        const analysis = await analyzeMarket(market);
        await ctx.editMessageText(
          `${formatMarketCard(market)}\n\n─────────────────────\n${escapeHtml(analysis)}`,
          { parse_mode: "HTML", link_preview_options: { is_disabled: true }, reply_markup: analysisKeyboard(idx) }
        ).catch(() => null);
      } catch {
        await ctx.answerCallbackQuery("Analysis failed — try again later.").catch(() => null);
      }
      break;
    }

    case "back": {
      await ctx.answerCallbackQuery().catch(() => null);
      await ctx.editMessageText(
        `Showing <b>${markets?.length ?? 0}</b> results. Tap a market to analyse:`,
        { parse_mode: "HTML", reply_markup: marketListKeyboard(markets ?? []) }
      ).catch(() => null);
      break;
    }

    default:
      await ctx.answerCallbackQuery().catch(() => null);
  }
}
