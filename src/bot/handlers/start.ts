import type { Context } from "grammy";
import { InlineKeyboard } from "grammy";

export async function handleStart(ctx: Context): Promise<void> {
  if (!ctx.from) return;

  const name = ctx.from.first_name?.trim() || "there";

  const kb = new InlineKeyboard()
    .text("Search Markets", "nav:search")
    .text("My Alerts", "nav:alerts")
    .row()
    .text("Connect Bayse", "nav:connect");

  await ctx.reply(
    `<b>Edge Trader</b>\n\n` +
      `Welcome, ${name}.\n\n` +
      `I scan Bayse markets in real-time, detect mispriced edges using AI, and fire signals when it's right to trade.\n\n` +
      `/search &lt;topic&gt; — find and analyse a market\n` +
      `/alert — manage price alerts\n` +
      `/connect — link your Bayse account to trade in-bot`,
    { parse_mode: "HTML", reply_markup: kb }
  );
}

export async function handleNavCallback(ctx: Context): Promise<void> {
  const action = (ctx.callbackQuery?.data ?? "").slice(4);
  await ctx.answerCallbackQuery().catch(() => null);

  const map: Record<string, string> = {
    search: `<b>Search Markets</b>\n\nSend: <code>/search &lt;topic&gt;</code>\n\nExample: <code>/search bitcoin halving</code>`,
    alerts: `<b>Alerts</b>\n\nSend <code>/alert</code> to see your active alerts.\n\nTo set one, find a market with <code>/search</code> and tap Set Alert.`,
    connect: `<b>Connect Bayse</b>\n\nSend <code>/connect</code> to link your Bayse account and place trades directly in the bot.`,
  };

  const text = map[action] ?? "Use the commands above to get started.";
  await ctx.editMessageText(text, { parse_mode: "HTML" }).catch(() =>
    ctx.reply(text, { parse_mode: "HTML" })
  );
}
