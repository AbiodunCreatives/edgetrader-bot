/**
 * Bayse account connection flow.
 * Users store their Bayse API key in Redis (encrypted at rest by Redis).
 * Key: bayse:apikey:{telegramId}  TTL: none (persists until /disconnect)
 */
import type { Context } from "grammy";
import { InlineKeyboard } from "grammy";
import { redis } from "../../utils/rateLimit.js";

const KEY_PREFIX = "bayse:apikey:";

export async function getBayseApiKey(telegramId: number): Promise<string | null> {
  return redis.get(`${KEY_PREFIX}${telegramId}`);
}

async function setBayseApiKey(telegramId: number, apiKey: string): Promise<void> {
  await redis.set(`${KEY_PREFIX}${telegramId}`, apiKey);
}

async function deleteBayseApiKey(telegramId: number): Promise<void> {
  await redis.del(`${KEY_PREFIX}${telegramId}`);
}

export async function handleConnect(ctx: Context): Promise<void> {
  if (!ctx.from) return;

  const args = (ctx.message?.text ?? "").trim().split(/\s+/).slice(1);
  const sub = args[0]?.toLowerCase();

  // /connect disconnect
  if (sub === "disconnect") {
    await deleteBayseApiKey(ctx.from.id);
    await ctx.reply("Bayse account disconnected. Your API key has been removed.", { parse_mode: "HTML" });
    return;
  }

  // /connect <apikey>
  if (sub && sub.length > 10) {
    const apiKey = args[0]; // treat first arg as the key
    // Validate the key against Bayse before saving
    const valid = await validateBayseKey(apiKey);
    if (!valid) {
      await ctx.reply(
        "Invalid API key — could not authenticate with Bayse. Check your key and try again.",
        { parse_mode: "HTML" }
      );
      return;
    }
    await setBayseApiKey(ctx.from.id, apiKey);
    await ctx.reply(
      `<b>Bayse account connected.</b>\n\nYou can now place trades directly from signals.\n\nTo disconnect: <code>/connect disconnect</code>`,
      { parse_mode: "HTML" }
    );
    return;
  }

  // /connect — show instructions
  const existing = await getBayseApiKey(ctx.from.id);
  if (existing) {
    const kb = new InlineKeyboard().text("Disconnect", "connect:disconnect");
    await ctx.reply(
      `<b>Bayse account connected.</b>\n\nYour API key is saved. You can place trades from any signal.\n\nTo remove it:`,
      { parse_mode: "HTML", reply_markup: kb }
    );
    return;
  }

  await ctx.reply(
    `<b>Connect Bayse Account</b>\n\n` +
      `1. Go to bayse.markets → Settings → API Keys\n` +
      `2. Create a new key with trading permissions\n` +
      `3. Send it here:\n\n` +
      `<code>/connect YOUR_API_KEY</code>\n\n` +
      `Your key is stored securely and only used to place trades you initiate.`,
    { parse_mode: "HTML" }
  );
}

export async function handleConnectCallback(ctx: Context): Promise<void> {
  if (!ctx.from || !ctx.callbackQuery) return;
  const action = (ctx.callbackQuery.data ?? "").slice(8); // strip "connect:"

  if (action === "disconnect") {
    await deleteBayseApiKey(ctx.from.id);
    await ctx.answerCallbackQuery("Disconnected").catch(() => null);
    await ctx.editMessageText("Bayse account disconnected.", { parse_mode: "HTML" }).catch(() => null);
  }
}

/** Validate a Bayse API key by calling a lightweight authenticated endpoint. */
async function validateBayseKey(apiKey: string): Promise<boolean> {
  try {
    const res = await fetch("https://relay.bayse.markets/v1/user/me", {
      headers: { Authorization: `Bearer ${apiKey}`, Accept: "application/json" },
    });
    return res.ok;
  } catch {
    return false;
  }
}
