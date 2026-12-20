// Public BTC candles for the dashboard candlestick chart.
// GET /api/candles?tf=1m|15m|1h
// Source order: Binance BTCUSDT klines, then Coinbase BTC-USD candles. No keys, read-only.
const TF = {
  "1m": { binance: "1m", coinbase: 60, limit: 60 },
  "15m": { binance: "15m", coinbase: 900, limit: 48 },
  "1h": { binance: "1h", coinbase: 3600, limit: 48 },
};

async function getJson(url, timeoutMs = 6000) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(url, { headers: { "User-Agent": "kairos-dashboard", Accept: "application/json" }, signal: ctl.signal, cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    return await r.json();
  } finally {
    clearTimeout(t);
  }
}

const n = (v) => { const x = Number(v); return Number.isFinite(x) ? x : null; };

async function binance(tf) {
  const rows = await getJson("https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=" + tf.binance + "&limit=" + tf.limit)
    .catch(() => getJson("https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=" + tf.binance + "&limit=" + tf.limit));
  if (!Array.isArray(rows)) throw new Error("bad binance");
  return rows.map((k) => ({ t: Number(k[0]), o: n(k[1]), h: n(k[2]), l: n(k[3]), c: n(k[4]) }));
}

async function coinbase(tf) {
  const rows = await getJson("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=" + tf.coinbase);
  if (!Array.isArray(rows)) throw new Error("bad coinbase");
  return rows.map((k) => ({ t: Number(k[0]) * 1000, o: n(k[3]), h: n(k[2]), l: n(k[1]), c: n(k[4]) }))
    .sort((a, b) => a.t - b.t).slice(-tf.limit);
}

export default async function handler(req, res) {
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  res.setHeader("Cache-Control", "public, s-maxage=5, stale-while-revalidate=10");
  const url = new URL(req.url, "http://x");
  const key = url.searchParams.get("tf") || "1m";
  const tf = TF[key];
  if (!tf) return res.status(400).json({ error: "tf must be 1m, 15m or 1h" });
  let source = "binance", candles = null;
  try { candles = await binance(tf); } catch (e) {
    try { source = "coinbase"; candles = await coinbase(tf); } catch (e2) { candles = null; }
  }
  if (!candles) {
    res.setHeader("Cache-Control", "no-store");
    return res.status(502).json({ error: "Candles unavailable", tf: key });
  }
  candles = candles.filter((c) => [c.t, c.o, c.h, c.l, c.c].every((v) => Number.isFinite(v)));
  return res.status(200).json({ tf: key, source, pair: source === "binance" ? "BTCUSDT" : "BTC-USD", candles, updatedAt: new Date().toISOString() });
}
