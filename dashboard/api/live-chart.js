// Live 15-minute BTC chart data for the Kairos Telegram Mini App (/chart).
// Reads public sources only (Bayse public REST, Coinbase, Kraken, public Kairos snapshot Gist),
// so it keeps working on Vercel even when the recording machine is asleep.
// Never fabricates values: anything unavailable is returned as null.

const WINDOW_MS = 900_000;
const BAYSE = "https://relay.bayse.markets/v1/pm";
const GIST_RAW = "https://gist.githubusercontent.com/AbiodunCreatives/627168659590f86c1a735348680b996b/raw/kairos-snapshot.json";
const UA = { "User-Agent": "kairos-chart", Accept: "application/json" };

async function getJson(url, timeoutMs = 6000) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(url, { headers: UA, signal: ctl.signal, cache: "no-store" });
    if (!r.ok) throw new Error(url + " " + r.status);
    return await r.json();
  } finally {
    clearTimeout(t);
  }
}

const num = (v) => {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};
const round = (v, d = 2) => (v === null ? null : Math.round(v * 10 ** d) / 10 ** d);

function bookTop(book) {
  if (!book) return { ask: null, bid: null };
  // Bayse returns asks worst-first and bids best-first; sort explicitly anyway.
  const asks = (book.asks || []).map((l) => num(l.price)).filter((p) => p !== null).sort((a, b) => a - b);
  const bids = (book.bids || []).map((l) => num(l.price)).filter((p) => p !== null).sort((a, b) => b - a);
  return { ask: asks.length ? asks[0] : null, bid: bids.length ? bids[0] : null };
}

async function bayseMarket(windowStartMs) {
  const slug = "btc-up-or-down-15m-" + windowStartMs;
  const ev = await getJson(BAYSE + "/events/slug/" + slug);
  const m = (ev.markets || [])[0] || {};
  let upId = null, downId = null;
  for (const [id, label] of [[m.outcome1Id, m.outcome1Label], [m.outcome2Id, m.outcome2Label]]) {
    if (String(label || "").toLowerCase() === "up") upId = id;
    if (String(label || "").toLowerCase() === "down") downId = id;
  }
  const out = {
    slug,
    marketId: m.id || null,
    status: m.status || ev.status || null,
    priceToBeat: num(m.marketThreshold) ?? num(ev.eventThreshold),
    closingDate: ev.closingDate || null,
    feePercentage: num(m.feePercentage),
    upId, downId,
    up: { ask: null, bid: null },
    down: { ask: null, bid: null },
  };
  if (upId && downId) {
    try {
      const books = await getJson(BAYSE + "/books?outcomeId[]=" + upId + "&outcomeId[]=" + downId + "&currency=USD");
      const list = Array.isArray(books) ? books : [];
      out.up = bookTop(list.find((b) => b.outcomeId === upId));
      out.down = bookTop(list.find((b) => b.outcomeId === downId));
    } catch (e) { /* books unavailable: leave nulls */ }
  }
  return out;
}

async function coinbaseSeries(windowStartMs, windowEndMs) {
  const start = new Date(windowStartMs).toISOString();
  const end = new Date(windowEndMs).toISOString();
  const rows = await getJson("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60&start=" + start + "&end=" + end);
  if (!Array.isArray(rows)) return [];
  // [time, low, high, open, close, volume]; time is candle open in seconds.
  return rows
    .map((c) => ({ t: Number(c[0]) * 1000, open: num(c[3]), close: num(c[4]) }))
    .filter((c) => Number.isFinite(c.t) && c.t >= windowStartMs && c.t < windowEndMs)
    .sort((a, b) => a.t - b.t);
}

async function coinbaseSpot() {
  const t = await getJson("https://api.exchange.coinbase.com/products/BTC-USD/ticker");
  return num(t.price);
}

async function kairosSnapshot(nowMs) {
  // The raw Gist URL is CDN-cached for about a minute; the Gist API is fresh.
  try {
    const gist = await getJson("https://api.github.com/gists/627168659590f86c1a735348680b996b");
    const f = gist.files && gist.files["kairos-snapshot.json"];
    if (f) {
      let text = f.content;
      if (f.truncated && f.raw_url) {
        const r = await fetch(f.raw_url, { headers: UA, cache: "no-store" });
        if (r.ok) text = await r.text();
      }
      return JSON.parse(text);
    }
  } catch (e) { /* fall back to raw URL */ }
  return getJson(GIST_RAW + "?t=" + Math.floor(nowMs / 15000));
}

async function krakenSpot() {
  const k = await getJson("https://api.kraken.com/0/public/Ticker?pair=XBTUSD");
  const r = k && k.result ? Object.values(k.result)[0] : null;
  return r ? num(r.c && r.c[0]) : null;
}

function kairosOverlay(snap, slug, nowMs) {
  const empty = { available: false, updatedAt: null, ageSeconds: null, decisionAt: null, forCurrentWindow: false, action: null, side: null, modelUp: null, modelDown: null, netEdge: null, verdict: null, recentCalls: [] };
  if (!snap || typeof snap !== "object") return empty;
  const paper = snap.paper || {};
  const d = paper.latest_decision || null;
  const ageMs = snap.updated_at_epoch_ms ? nowMs - Number(snap.updated_at_epoch_ms) : null;
  const calls = ((snap.performance || {}).calls || []).slice(0, 5).map((c) => ({
    window: c.window || null, side: c.side || null, entryPrice: num(c.entry_price), status: c.status || null,
    pnlUsd: num(c.realized_pnl_usd) ?? num(c.unrealized_pnl_usd),
  }));
  const out = { ...empty, available: true, updatedAt: snap.updated_at_wat || null, ageSeconds: ageMs === null ? null : Math.round(ageMs / 1000), recentCalls: calls };
  if (!d) return out;
  out.decisionAt = d.timestamp_wat || null;
  out.forCurrentWindow = d.market === slug;
  out.action = d.action || null;
  out.side = d.side || null;
  const mp = num(d.model_prob);
  if (mp !== null && d.side) {
    const up = String(d.side).toLowerCase() === "up" ? mp : 1 - mp;
    out.modelUp = round(up, 4);
    out.modelDown = round(1 - up, 4);
  }
  out.netEdge = num(d.net_edge);
  const fresh = out.forCurrentWindow && (ageMs === null || ageMs < 5 * 60_000);
  out.verdict = !fresh ? null : String(d.action).toUpperCase() === "ENTER" ? String(d.side || "").toUpperCase() : "NO TRADE";
  if (!out.forCurrentWindow) { out.modelUp = null; out.modelDown = null; out.netEdge = null; }
  return out;
}

export default async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store, max-age=0");
  res.setHeader("CDN-Cache-Control", "no-store");
  res.setHeader("Vercel-CDN-Cache-Control", "no-store");
  res.setHeader("Content-Type", "application/json; charset=utf-8");

  const nowMs = Date.now();
  const windowStartMs = Math.floor(nowMs / WINDOW_MS) * WINDOW_MS;
  const windowEndMs = windowStartMs + WINDOW_MS;
  const slug = "btc-up-or-down-15m-" + windowStartMs;

  const [bayseR, seriesR, cbR, krR, snapR] = await Promise.allSettled([
    bayseMarket(windowStartMs),
    coinbaseSeries(windowStartMs, windowEndMs),
    coinbaseSpot(),
    krakenSpot(),
    kairosSnapshot(nowMs),
  ]);

  const bayse = bayseR.status === "fulfilled" ? bayseR.value : null;
  const candles = seriesR.status === "fulfilled" ? seriesR.value : [];
  const cb = cbR.status === "fulfilled" ? cbR.value : null;
  const kr = krR.status === "fulfilled" ? krR.value : null;
  const snap = snapR.status === "fulfilled" ? snapR.value : null;

  const spot = cb ?? kr;
  const spotSource = cb !== null ? "coinbase" : kr !== null ? "kraken" : null;

  const series = [];
  if (candles.length) {
    series.push({ ts: windowStartMs, price: candles[0].open });
    for (const c of candles) {
      const t = Math.min(c.t + 60_000, nowMs);
      if (c.close !== null && t > series[series.length - 1].ts) series.push({ ts: t, price: c.close });
    }
  }
  if (spot !== null) {
    if (series.length && nowMs - series[series.length - 1].ts < 1000) series[series.length - 1] = { ts: nowMs, price: spot };
    else series.push({ ts: nowMs, price: spot });
  }

  const priceToBeat = bayse ? bayse.priceToBeat : null;
  const deltaUsd = spot !== null && priceToBeat !== null ? spot - priceToBeat : null;
  const deltaPct = deltaUsd !== null && priceToBeat ? (deltaUsd / priceToBeat) * 100 : null;
  const spread = (b) => (b && b.ask !== null && b.bid !== null ? round(b.ask - b.bid, 4) : null);

  const body = {
    windowStartIso: new Date(windowStartMs).toISOString(),
    windowEndIso: new Date(windowEndMs).toISOString(),
    windowStartMs, windowEndMs,
    secondsLeft: Math.max(0, Math.round((windowEndMs - nowMs) / 1000)),
    marketSlug: slug,
    priceToBeat,
    spot: round(spot),
    spotSource,
    coinbaseSpot: round(cb),
    krakenSpot: round(kr),
    deltaUsd: round(deltaUsd),
    deltaPct: round(deltaPct, 3),
    series,
    bayse: {
      status: bayse ? bayse.status : null,
      feePercentage: bayse ? bayse.feePercentage : null,
      upAsk: bayse ? bayse.up.ask : null,
      upBid: bayse ? bayse.up.bid : null,
      downAsk: bayse ? bayse.down.ask : null,
      downBid: bayse ? bayse.down.bid : null,
      spreadUp: spread(bayse && bayse.up),
      spreadDown: spread(bayse && bayse.down),
    },
    kairos: kairosOverlay(snap, slug, nowMs),
    sources: {
      bayse: bayseR.status === "fulfilled",
      coinbaseCandles: seriesR.status === "fulfilled",
      coinbaseTicker: cbR.status === "fulfilled",
      krakenTicker: krR.status === "fulfilled",
      kairosSnapshot: snapR.status === "fulfilled",
    },
    updatedAt: new Date(nowMs).toISOString(),
  };
  return res.status(200).send(JSON.stringify(body));
}

