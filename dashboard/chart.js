// Kairos BTC 15M live chart. Every number comes from /api/live-chart; missing values show "—".
(function () {
  "use strict";

  var POLL_MS = 5000;
  var UP = "#0A7B3E", DOWN = "#C81E1E", INK = "#0A0A0A", MUTED = "#525252", GRID = "#E5E5E5";
  var NS = "http://www.w3.org/2000/svg";

  var state = { data: null, windowStart: null, ticks: [], serverOffset: 0, lastFetchOk: null, inflight: false };
  var $ = function (id) { return document.getElementById(id); };

  // Telegram Mini App hooks, safe outside Telegram.
  function tgInit() {
    try {
      var tg = window.Telegram && window.Telegram.WebApp;
      if (tg) {
        if (tg.ready) tg.ready();
        if (tg.expand) tg.expand();
        if (tg.setHeaderColor) tg.setHeaderColor("#FFFFFF");
        if (tg.setBackgroundColor) tg.setBackgroundColor("#FFFFFF");
      }
    } catch (e) { /* not in Telegram */ }
  }
  if (document.readyState === "complete") tgInit();
  else window.addEventListener("load", tgInit);

  function isNum(v) { return typeof v === "number" && isFinite(v); }
  function usd(v) { return isNum(v) ? "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—"; }
  function cents(v) { return isNum(v) ? (Math.round(v * 1000) / 10).toLocaleString("en-US", { maximumFractionDigits: 1 }) + "¢" : "—"; }
  function pct(v, d) { return isNum(v) ? (v * 100).toFixed(d === undefined ? 1 : d) + "%" : "—"; }
  function signedPct(v) { return isNum(v) ? (v > 0 ? "+" : v < 0 ? "-" : "") + Math.abs(v * 100).toFixed(1) + "%" : "—"; }

  // WAT is UTC+1 all year.
  function watHM(ms, withSeconds) {
    var d = new Date(ms + 3600_000);
    var s = String(d.getUTCHours()).padStart(2, "0") + ":" + String(d.getUTCMinutes()).padStart(2, "0");
    return withSeconds ? s + ":" + String(d.getUTCSeconds()).padStart(2, "0") : s;
  }

  function setText(id, text, cls) {
    var el = $(id);
    el.textContent = text;
    if (cls !== undefined) el.className = cls;
  }

  function renderCountdown() {
    var d = state.data;
    if (!d || !isNum(d.windowEndMs)) { setText("countdown", "--:--"); return; }
    var left = Math.max(0, Math.round((d.windowEndMs - (Date.now() + state.serverOffset)) / 1000));
    var m = Math.floor(left / 60), s = left % 60;
    setText("countdown", String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0"));
  }

  function renderPrices(d) {
    setText("spot", usd(d.spot));
    setText("beat", usd(d.priceToBeat));
    var el = $("delta");
    el.textContent = "";
    el.className = "value";
    if (!isNum(d.deltaUsd)) { el.textContent = "—"; return; }
    var above = d.deltaUsd >= 0;
    var main = document.createElement("span");
    main.textContent = (above ? "+$" : "-$") + Math.abs(d.deltaUsd).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    var sub = document.createElement("span");
    sub.className = "delta-sub";
    sub.textContent = (above ? "Above" : "Below") + (isNum(d.deltaPct) ? ", " + (d.deltaPct > 0 ? "+" : "") + d.deltaPct.toFixed(2) + "%" : "");
    el.appendChild(main);
    el.appendChild(sub);
    el.classList.add(above ? "up" : "down");
  }

  function points() {
    var d = state.data;
    var pts = (d && Array.isArray(d.series) ? d.series : []).filter(function (p) { return isNum(p.ts) && isNum(p.price); });
    var lastTs = pts.length ? pts[pts.length - 1].ts : -Infinity;
    state.ticks.forEach(function (t) { if (t.ts > lastTs) pts.push(t); });
    return pts;
  }

  function el(name, attrs, text) {
    var n = document.createElementNS(NS, name);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function niceStep(range) {
    var raw = range / 4;
    var pow = Math.pow(10, Math.floor(Math.log10(raw)));
    var f = raw / pow;
    var m = f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10;
    return m * pow;
  }

  var hover = null;

  function drawChart() {
    var svg = $("chart");
    var d = state.data;
    var box = $("chart-box");
    var W = box.clientWidth - 8, H = svg.clientHeight || 260;
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    var pts = points();
    var empty = $("chart-empty");
    if (!d || pts.length === 0) { empty.hidden = false; return; }
    empty.hidden = true;

    var narrow = W < 420;
    var padL = narrow ? 58 : 68, padR = 12, padT = 14, padB = 28;
    var x0 = padL, x1 = W - padR, y0 = padT, y1 = H - padB;
    var ws = d.windowStartMs, we = d.windowEndMs;
    var beat = isNum(d.priceToBeat) ? d.priceToBeat : null;

    var lo = Infinity, hi = -Infinity;
    pts.forEach(function (p) { lo = Math.min(lo, p.price); hi = Math.max(hi, p.price); });
    if (beat !== null) { lo = Math.min(lo, beat); hi = Math.max(hi, beat); }
    var span = Math.max(hi - lo, 20);
    lo -= span * 0.12; hi += span * 0.12;
    var step = niceStep(hi - lo);

    var X = function (t) { return x0 + ((t - ws) / (we - ws)) * (x1 - x0); };
    var Y = function (p) { return y1 - ((p - lo) / (hi - lo)) * (y1 - y0); };

    // Horizontal gridlines and price ticks
    for (var v = Math.ceil(lo / step) * step; v <= hi; v += step) {
      var y = Y(v);
      svg.appendChild(el("line", { x1: x0, x2: x1, y1: y, y2: y, stroke: GRID, "stroke-width": 1 }));
      svg.appendChild(el("text", { x: x0 - 6, y: y + 4, "text-anchor": "end", fill: MUTED, "font-size": narrow ? 10 : 11, "font-family": "Poppins, sans-serif" }, "$" + Math.round(v).toLocaleString("en-US")));
    }
    // Vertical gridlines and WAT time ticks every 5 minutes (plus the window end)
    for (var t = ws; t <= we; t += 300_000) {
      var x = X(t);
      svg.appendChild(el("line", { x1: x, x2: x, y1: y0, y2: y1, stroke: GRID, "stroke-width": 1 }));
      var anchor = t === ws ? "start" : t === we ? "end" : "middle";
      svg.appendChild(el("text", { x: x, y: H - 8, "text-anchor": anchor, fill: MUTED, "font-size": narrow ? 10 : 11, "font-family": "Poppins, sans-serif" }, watHM(t)));
    }
    svg.appendChild(el("line", { x1: x0, x2: x1, y1: y1, y2: y1, stroke: INK, "stroke-width": 2 }));

    // Price to Beat dashed target line
    if (beat !== null) {
      var yb = Y(beat);
      svg.appendChild(el("line", { x1: x0, x2: x1, y1: yb, y2: yb, stroke: INK, "stroke-width": 2, "stroke-dasharray": "6 5" }));
      var lbl = "Price to beat " + usd(beat);
      var ly = yb - 6;
      if (ly < y0 + 10) ly = yb + 14;
      // Label sits at the right end on a white backing so the price path never crosses the text.
      var fs = narrow ? 10 : 11;
      var lw = lbl.length * fs * 0.62 + 8;
      svg.appendChild(el("rect", { x: x1 - lw, y: ly - fs, width: lw, height: fs + 5, fill: "#FFFFFF" }));
      svg.appendChild(el("text", { x: x1 - 4, y: ly, "text-anchor": "end", fill: INK, "font-size": fs, "font-weight": 600, "font-family": "Poppins, sans-serif" }, lbl));
    }

    // Path, coloured by side of the price to beat. Segments split exactly at crossings.
    var last = pts[pts.length - 1];
    var curColor = beat === null ? INK : last.price >= beat ? UP : DOWN;
    function seg(a, b, color) {
      svg.appendChild(el("line", { x1: X(a.ts), y1: Y(a.price), x2: X(b.ts), y2: Y(b.price), stroke: color, "stroke-width": 3, "stroke-linecap": "square", "stroke-linejoin": "miter" }));
    }
    for (var i = 1; i < pts.length; i++) {
      var a = pts[i - 1], b = pts[i];
      if (beat === null) { seg(a, b, INK); continue; }
      var aUp = a.price >= beat, bUp = b.price >= beat;
      if (aUp === bUp || a.price === b.price) { seg(a, b, bUp ? UP : DOWN); continue; }
      var f = (beat - a.price) / (b.price - a.price);
      var c = { ts: a.ts + f * (b.ts - a.ts), price: beat };
      seg(a, c, aUp ? UP : DOWN);
      seg(c, b, bUp ? UP : DOWN);
    }
    if (pts.length === 1) svg.appendChild(el("rect", { x: X(last.ts) - 2, y: Y(last.price) - 2, width: 4, height: 4, fill: curColor }));

    // Live spot marker: a square, no pulsing
    var lx = X(Math.min(last.ts, we)), lyv = Y(last.price);
    svg.appendChild(el("rect", { x: lx - 5, y: lyv - 5, width: 10, height: 10, fill: curColor, stroke: "#FFFFFF", "stroke-width": 2 }));

    // Hover / touch readout
    if (hover !== null) {
      var best = pts[0];
      pts.forEach(function (p) { if (Math.abs(X(p.ts) - hover) < Math.abs(X(best.ts) - hover)) best = p; });
      var hx = X(best.ts);
      svg.appendChild(el("line", { x1: hx, x2: hx, y1: y0, y2: y1, stroke: INK, "stroke-width": 1 }));
      svg.appendChild(el("rect", { x: hx - 4, y: Y(best.price) - 4, width: 8, height: 8, fill: "#FFFFFF", stroke: INK, "stroke-width": 2 }));
      var txt = watHM(best.ts, true) + " WAT  " + usd(best.price);
      var tw = txt.length * 6.4 + 12;
      var bx = Math.min(Math.max(hx - tw / 2, x0), x1 - tw);
      svg.appendChild(el("rect", { x: bx, y: y0, width: tw, height: 20, fill: INK }));
      svg.appendChild(el("text", { x: bx + 6, y: y0 + 14, fill: "#FFFFFF", "font-size": 11, "font-family": "Poppins, sans-serif" }, txt));
    }
  }

  function renderOdds(d) {
    var b = d.bayse || {}, k = d.kairos || {};
    setText("up-ask", cents(b.upAsk));
    setText("down-ask", cents(b.downAsk));
    setText("up-model", pct(k.modelUp));
    setText("down-model", pct(k.modelDown));
  }

  function renderSignal(d) {
    var k = d.kairos || {};
    var v = k.verdict;
    setText("verdict", !k.available ? "—" : v ? (v === "UP" ? "Up" : v === "DOWN" ? "Down" : "No trade") : "—");
    setText("edge", signedPct(k.netEdge));
    var dec = "—";
    if (k.decisionAt) {
      var t = String(k.decisionAt).replace(/^\d{4}-\d{2}-\d{2}\s/, "");
      dec = (k.action || "") + (k.side ? " " + k.side : "") + ", " + t;
      if (!k.forCurrentWindow) dec += " (previous window)";
    }
    setText("decision", dec);
  }

  function renderFoot(d, ok) {
    var parts = [];
    if (d && d.updatedAt) parts.push("Updated " + watHM(Date.parse(d.updatedAt), true) + " WAT");
    if (d && d.spotSource) parts.push("BTC from " + (d.spotSource === "coinbase" ? "Coinbase" : "Kraken"));
    if (d && d.kairos && d.kairos.updatedAt) parts.push("Kairos sync " + String(d.kairos.updatedAt).replace(/^\d{4}-\d{2}-\d{2}\s/, ""));
    if (!ok) parts.push("Latest refresh failed, showing last data");
    setText("foot", parts.join(". ") || "—");
  }

  function renderAll() {
    var d = state.data;
    if (!d) return;
    setText("window-line", "Window " + watHM(d.windowStartMs) + " to " + watHM(d.windowEndMs) + " WAT");
    renderCountdown();
    renderPrices(d);
    renderOdds(d);
    renderSignal(d);
    drawChart();
    if (typeof renderTradeCard === "function") renderTradeCard();
    renderFoot(d, state.lastFetchOk !== false);
  }

  function load(manual) {
    if (state.inflight) return Promise.resolve();
    state.inflight = true;
    var btn = $("refresh");
    if (manual) btn.disabled = true;
    return fetch("/api/live-chart", { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) {
        var recv = Date.now();
        if (d.updatedAt) state.serverOffset = Date.parse(d.updatedAt) - recv;
        if (state.windowStart !== d.windowStartMs) { state.ticks = []; state.windowStart = d.windowStartMs; hover = null; }
        if (isNum(d.spot)) {
          var ts = d.updatedAt ? Date.parse(d.updatedAt) : recv;
          var lastTick = state.ticks.length ? state.ticks[state.ticks.length - 1].ts : 0;
          if (ts > lastTick) state.ticks.push({ ts: ts, price: d.spot });
        }
        state.data = d;
        state.lastFetchOk = true;
        renderAll();
      })
      .catch(function () {
        state.lastFetchOk = false;
        if (state.data) renderFoot(state.data, false);
        else setText("foot", "Live data unavailable. Retrying…");
      })
      .then(function () { state.inflight = false; btn.disabled = false; });
  }

  $("refresh").addEventListener("click", function () { load(true); });

  var svg = $("chart");
  function hoverAt(clientX) {
    var r = svg.getBoundingClientRect();
    hover = clientX - r.left;
    drawChart();
  }
  svg.addEventListener("pointermove", function (e) { hoverAt(e.clientX); });
  svg.addEventListener("pointerdown", function (e) { hoverAt(e.clientX); });
  svg.addEventListener("pointerleave", function () { hover = null; drawChart(); });
  window.addEventListener("resize", drawChart);

  load(false);
  setInterval(function () { if (!document.hidden) load(false); }, POLL_MS);
  setInterval(renderCountdown, 1000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) load(false); });

  // --- Kairos Mini App Buy & Sell Card (Fly.io authenticated API) ---
  var TRADE_API = "https://kairos-btc15m.fly.dev";
  var trade = {
    action: "buy",      // "buy" | "sell"
    side: "Up",         // "Up" | "Down"
    limitMode: false,
    balanceNgn: null,
    positions: { UP: 0, DOWN: 0 },
    market: null,
    busy: false,
  };

  function getInitData() {
    try {
      return (window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData) || "";
    } catch (e) { return ""; }
  }

  function haptic(kind, style) {
    try {
      var hf = window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.HapticFeedback;
      if (!hf) return;
      if (kind === "impact" && hf.impactOccurred) hf.impactOccurred(style || "light");
      if (kind === "notify" && hf.notificationOccurred) hf.notificationOccurred(style || "success");
    } catch (e) { /* ignore */ }
  }

  function fmtNgn(v) {
    if (!isNum(v)) return "—";
    return "₦" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtPriceNgn(prob) {
    if (!isNum(prob)) return "—";
    var n = Math.round(prob * 1000) / 10;
    return "₦" + n.toLocaleString("en-US", { maximumFractionDigits: 1 });
  }

  function activeProb() {
    if (trade.limitMode) {
      var lp = parseFloat($("limit-price-input").value);
      if (isNum(lp) && lp >= 1 && lp <= 99) return lp / 100;
    }
    var sideKey = trade.side === "Up" ? "up" : "down";
    var mSide = trade.market && trade.market[sideKey];
    var chartSide = state.data && state.data.bayse && state.data.bayse[sideKey];
    var src = mSide || chartSide;
    if (!src) return null;
    return trade.action === "buy" ? src.ask : src.bid;
  }

  function heldSharesForSide() {
    var key = trade.side === "Up" ? "UP" : "DOWN";
    var v = trade.positions && trade.positions[key];
    return isNum(v) ? v : 0;
  }

  function setTradeStatus(msg, kind) {
    var el = $("trade-status");
    if (!msg) { el.hidden = true; el.textContent = ""; el.className = "trade-status"; return; }
    el.hidden = false;
    el.textContent = msg;
    el.className = "trade-status" + (kind ? " " + kind : "");
  }

  function renderTradeCard() {
    var isBuy = trade.action === "buy";
    var isUp = trade.side === "Up";

    $("tab-buy").classList.toggle("active", isBuy);
    $("tab-buy").setAttribute("aria-selected", String(isBuy));
    $("tab-sell").classList.toggle("active", !isBuy);
    $("tab-sell").setAttribute("aria-selected", String(!isBuy));

    $("buy-panel").hidden = !isBuy;
    $("sell-panel").hidden = isBuy;
    $("limit-row").hidden = !trade.limitMode;
    $("toggle-limit").setAttribute("aria-pressed", String(trade.limitMode));

    var flip = $("flip-side");
    flip.className = "flip-pill " + (isUp ? "up" : "down");
    $("flip-label").textContent = (isBuy ? "Buy " : "Sell ") + trade.side + " ↻";
    var prob = activeProb();
    $("flip-price").textContent = fmtPriceNgn(prob);

    $("balance-pill").textContent = "Your Balance: " + (isNum(trade.balanceNgn) ? fmtNgn(trade.balanceNgn) : "—");
    var held = heldSharesForSide();
    $("shares-pill").textContent = "You have: " + held.toLocaleString("en-US", { maximumFractionDigits: 2 }) + " Shares";

    var buyAmt = parseFloat($("buy-amount").value) || 0;
    var estBuyShares = (isNum(prob) && prob > 0 && buyAmt > 0) ? (buyAmt / (prob * 100)) : 0;
    $("buy-est").textContent = "Est. " + estBuyShares.toFixed(2) + " shares | Avg Price: " + fmtPriceNgn(prob);

    var sellSh = parseFloat($("sell-shares").value) || 0;
    var estRecv = (isNum(prob) && prob > 0 && sellSh > 0) ? (sellSh * prob * 100) : 0;
    $("sell-est").textContent = "You'll Receive " + fmtNgn(estRecv) + " | Avg Price: " + fmtPriceNgn(prob);

    var buyBtn = $("confirm-buy");
    buyBtn.className = "cta-btn cta-buy" + (isUp ? "" : " down-side");
    buyBtn.textContent = trade.busy ? "Placing Buy…" : ("Confirm Buy " + trade.side);
    buyBtn.disabled = trade.busy;

    var sellBtn = $("confirm-sell");
    sellBtn.textContent = trade.busy ? "Placing Sell…" : ("Confirm Sell " + trade.side);
    sellBtn.disabled = trade.busy;
  }

  function loadTradeState() {
    var headers = {};
    var initData = getInitData();
    if (initData) headers["X-Telegram-Init-Data"] = initData;
    return fetch(TRADE_API + "/api/state", { headers: headers, cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.ok) return;
        trade.market = d;
        if (isNum(d.balance_ngn)) trade.balanceNgn = d.balance_ngn;
        if (d.positions) trade.positions = d.positions;
        renderTradeCard();
      })
      .catch(function () { /* keep chart prices */ });
  }

  function submitTrade() {
    if (trade.busy) return;
    var initData = getInitData();
    if (!initData) {
      setTradeStatus("Open this Mini App inside Telegram to place live trades.", "err");
      haptic("notify", "error");
      return;
    }

    var body = { action: trade.action, side: trade.side };
    if (trade.limitMode) {
      var lp = parseFloat($("limit-price-input").value);
      if (!isNum(lp) || lp < 1 || lp > 99) {
        setTradeStatus("Enter a valid limit price between ₦1 and ₦99.", "err");
        haptic("notify", "error");
        return;
      }
      body.limit_price = Math.round(lp) / 100;
    }

    if (trade.action === "buy") {
      var amt = parseFloat($("buy-amount").value);
      if (!isNum(amt) || amt < 100) {
        setTradeStatus("Enter at least ₦100 to buy.", "err");
        haptic("notify", "error");
        return;
      }
      body.stake_ngn = amt;
    } else {
      var sh = parseFloat($("sell-shares").value);
      if (!isNum(sh) || sh <= 0) {
        setTradeStatus("Enter shares to sell (or tap 25%, 50%, 70%, Max).", "err");
        haptic("notify", "error");
        return;
      }
      body.shares = sh;
    }

    trade.busy = true;
    setTradeStatus("Submitting " + trade.action.toUpperCase() + " " + trade.side + " order to Bayse…", "");
    renderTradeCard();

    fetch(TRADE_API + "/api/trade", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Init-Data": initData,
      },
      body: JSON.stringify(body),
    })
      .then(function (r) {
        return r.json().then(function (j) { return { ok: r.ok, body: j }; });
      })
      .then(function (res) {
        if (!res.ok || !res.body.ok) {
          throw new Error((res.body && res.body.error) || "Order failed");
        }
        var b = res.body;
        var verb = b.action === "sell" ? "Sold" : "Bought";
        var idShort = b.order_id ? String(b.order_id).slice(0, 8) : "pending";
        setTradeStatus(
          verb + " " + b.side + " · " + fmtNgn(b.stake_ngn) + " @ " + fmtPriceNgn(b.limit_price) +
          " (Order " + idShort + "). Receipt sent to Telegram.",
          "ok"
        );
        haptic("notify", "success");
        loadTradeState();
      })
      .catch(function (err) {
        setTradeStatus(err.message || "Could not place order.", "err");
        haptic("notify", "error");
      })
      .then(function () {
        trade.busy = false;
        renderTradeCard();
      });
  }

  $("tab-buy").addEventListener("click", function () {
    trade.action = "buy";
    setTradeStatus("");
    haptic("impact", "light");
    renderTradeCard();
  });
  $("tab-sell").addEventListener("click", function () {
    trade.action = "sell";
    setTradeStatus("");
    haptic("impact", "light");
    renderTradeCard();
  });
  $("toggle-limit").addEventListener("click", function () {
    trade.limitMode = !trade.limitMode;
    if (trade.limitMode && !$("limit-price-input").value) {
      var p = activeProb();
      if (isNum(p)) $("limit-price-input").value = String(Math.round(p * 100));
    }
    haptic("impact", "light");
    renderTradeCard();
  });
  $("flip-side").addEventListener("click", function () {
    trade.side = trade.side === "Up" ? "Down" : "Up";
    setTradeStatus("");
    haptic("impact", "light");
    renderTradeCard();
  });
  $("buy-amount").addEventListener("input", renderTradeCard);
  $("sell-shares").addEventListener("input", renderTradeCard);
  $("limit-price-input").addEventListener("input", renderTradeCard);

  $("buy-chips").addEventListener("click", function (e) {
    var btn = e.target.closest("button");
    if (!btn) return;
    var cur = parseFloat($("buy-amount").value) || 0;
    if (btn.dataset.clear) {
      $("buy-amount").value = "0";
    } else if (btn.dataset.set) {
      $("buy-amount").value = btn.dataset.set;
    } else if (btn.dataset.add) {
      $("buy-amount").value = String(cur + parseFloat(btn.dataset.add));
    }
    haptic("impact", "light");
    renderTradeCard();
  });

  $("sell-chips").addEventListener("click", function (e) {
    var btn = e.target.closest("button");
    if (!btn || !btn.dataset.pct) return;
    var held = heldSharesForSide();
    var pctVal = parseFloat(btn.dataset.pct) / 100;
    var val = Math.floor(held * pctVal * 100) / 100;
    $("sell-shares").value = String(val);
    haptic("impact", "light");
    renderTradeCard();
  });

  $("confirm-buy").addEventListener("click", submitTrade);
  $("confirm-sell").addEventListener("click", submitTrade);

  renderTradeCard();
  loadTradeState();
  setInterval(function () { if (!document.hidden) loadTradeState(); }, 10000);

})();
