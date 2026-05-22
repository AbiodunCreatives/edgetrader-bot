/**
 * One-off script: register the Telegram webhook.
 *
 * Usage:
 *   pnpm tsx src/scripts/setWebhook.ts
 *
 * Reads BOT_TOKEN, WEBHOOK_URL, and WEBHOOK_PATH_SECRET from .env (or the
 * environment). Does NOT import config.ts so production guards don't block it.
 */

import dotenv from "dotenv";
dotenv.config();

const BOT_TOKEN          = process.env.BOT_TOKEN;
const WEBHOOK_URL        = process.env.WEBHOOK_URL;
const WEBHOOK_PATH_SECRET = process.env.WEBHOOK_PATH_SECRET;

if (!BOT_TOKEN) {
  console.error("ERROR: BOT_TOKEN is not set.");
  process.exit(1);
}
if (!WEBHOOK_URL) {
  console.error("ERROR: WEBHOOK_URL is not set.");
  process.exit(1);
}
if (!WEBHOOK_PATH_SECRET) {
  console.error("ERROR: WEBHOOK_PATH_SECRET is not set.");
  process.exit(1);
}

const webhookTarget = `${WEBHOOK_URL}/webhook/${WEBHOOK_PATH_SECRET}`;
const apiUrl = `https://api.telegram.org/bot${BOT_TOKEN}/setWebhook`;

console.log(`Registering webhook → ${webhookTarget}`);

async function run(): Promise<void> {
  const res = await fetch(apiUrl, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url: webhookTarget }),
  });

  const json = await res.json() as { ok: boolean; description?: string };

  if (json.ok) {
    console.log("✅ Webhook registered successfully.");
  } else {
    console.error("❌ Telegram rejected the webhook:", json.description);
    process.exit(1);
  }
}

run().catch((err) => {
  console.error("❌ Unexpected error:", err);
  process.exit(1);
});
