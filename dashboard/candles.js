// Kairos BTC candlestick section. Header values come from /api/live-chart (Bayse target and book,
// Coinbase spot); candles come from /api/candles (Binance BTCUSDT, Coinbase fallback). If both
// candle sources fail, candles are built from the dashboard snapshot's recorded BTC ticks.
(function () {
  "use strict";
  var UP = "#15803D", DOWN = "#DC2626", INK = "#0A0A0A", MUTED = "#6B6B6B", GRID = "#E5E5E5";
  var NS = "http://www.w3.org/2000/svg";
  var TF_MS = { "1m": 60000, "15m": 900000, "1h": 3600000 };
  var st = { tf: "1m", mode: "candle", candles: [], source: null, live: null, offset: 0, hover: null, snapSeries: null, loading: false };

  function $(id) { return document.getElementById(id); }
  function isNum(v) { return typeof v === "number" && isFinite(v); }
  function usd(v, d) { return isNum(v) ? "$" + v.toLocaleString("en-US", { minimumFractionDigits: d === undefined ? 2 : d, maximumFractionDigits: d === undefined ? 2 : d }) : "—"; }
  function watHM(ms) { var d = new Date(ms + 3600000); return String(d.getUTCHours()).padStart(2, "0") + ":" + String(d.getUTCMinutes()).padStart(2, "0"); }
  function watDay(ms) { var d = new Date(ms + 3600000); return d.getUTCDate() + " " + ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][d.getUTCMonth()]; }
  function el(name, attrs, text) { var n = document.createElementNS(NS, name); for (var k in attrs) n.setAttribute(k, attrs[k]); if (text !== undefined) n.textContent = text; return n; }

  function renderHeader() {
    var d = st.live;
    var tgt = $("kc-target"), cur = $("kc-current"), ch = $("kc-chance");
    if (!d) return;
    tgt.textContent = usd(d.priceToBeat);
    cur.textContent = usd(d.spot);
    cur.className = "kc-value" + (isNum(d.deltaUsd) ? (d.deltaUsd >= 0 ? " kc-above" : " kc-below") : "");
    var b = d.bayse || {};
    var up = null;
    if (isNum(b.upBid) && isNum(b.upAsk)) up = (b.upBid + b.upAsk) / 2;
    else if (isNum(b.upAsk)) up = b.upAsk;
    else if (isNum(b.upBid)) up = b.upBid;
    ch.textContent = up === null ? "—" : Math.round(up * 100) + "%";
  }

  function renderCountdown() {
    var d = st.live;
    if (!d || !isNum(d.windowEndMs)) { $("kc-countdown").textContent = "--:--"; return; }
    var left = Math.max(0, Math.round((d.windowEndMs - (Date.now() + st.offset)) / 1000));
    $("kc-countdown").textContent = String(Math.floor(left / 60)).padStart(2, "0") + ":" + String(left % 60).padStart(2, "0");
  }

  function niceStep(range, n) {
    var raw = range / n;
    var pow = Math.pow(10, Math.floor(Math.log10(raw)));
    var f = raw / pow;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * pow;
  }

  function draw() {
    var svg = $("kc-svg"), plot = $("kc-plot");
    var W = plot.clientWidth, H = svg.clientHeight || 300;
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    var cs = st.candles;
    var empty = $("kc-empty");
    if (!cs.length) { empty.hidden = false; $("kc-tip").hidden = true; return; }
    empty.hidden = true;

    var narrow = W < 440;
    var padL = 4, padR = 4, padT = 14, padB = 30;
    var x0 = padL, x1 = W - padR, y0 = padT, y1 = H - padB;
    var target = st.live && isNum(st.live.priceToBeat) ? st.live.priceToBeat : null;
    var lo = Infinity, hi = -Infinity;
    cs.forEach(function (c) { lo = Math.min(lo, c.l); hi = Math.max(hi, c.h); });
    if (target !== null) { lo = Math.min(lo, target); hi = Math.max(hi, target); }
    var span = Math.max(hi - lo, 10);
    lo -= span * 0.08; hi += span * 0.08;
    var Y = function (p) { return y1 - ((p - lo) / (hi - lo)) * (y1 - y0); };
    var step = (x1 - x0) / cs.length;
    var X = function (i) { return x0 + step * (i + 0.5); };
    var bw = Math.max(2, Math.min(narrow ? 12 : 16, step * 0.62));

    // Light horizontal price guides with small right-side... kept minimal: no labels, thin lines.
    var gs = niceStep(hi - lo, 4);
    for (var v = Math.ceil(lo / gs) * gs; v <= hi; v += gs) {
      var gy = Y(v);
      svg.appendChild(el("line", { x1: x0, x2: x1, y1: gy, y2: gy, stroke: GRID, "stroke-width": 1 }));
    }

    if (st.mode === "line") {
      var pts = cs.map(function (c, i) { return X(i).toFixed(1) + "," + Y(c.c).toFixed(1); }).join(" ");
      var lastC = cs[cs.length - 1];
      var lc = target === null ? INK : lastC.c >= target ? UP : DOWN;
      svg.appendChild(el("polyline", { points: pts, fill: "none", stroke: lc, "stroke-width": 2.5, "stroke-linejoin": "round", "stroke-linecap": "round" }));
      svg.appendChild(el("circle", { cx: X(cs.length - 1), cy: Y(lastC.c), r: 4, fill: lc }));
    } else {
      cs.forEach(function (c, i) {
        var up = c.c >= c.o;
        var col = up ? UP : DOWN;
        var x = X(i);
        svg.appendChild(el("line", { x1: x, x2: x, y1: Y(c.h), y2: Y(c.l), stroke: col, "stroke-width": 1.25 }));
        var top = Y(Math.max(c.o, c.c)), bot = Y(Math.min(c.o, c.c));
        var bh = Math.max(1.5, bot - top);
        svg.appendChild(el("rect", { x: x - bw / 2, y: top, width: bw, height: bh, fill: col }));
      });
    }

    // Dashed target line with "Target" pill on the left and price pill on the right
    if (target !== null) {
      var ty = Y(target);
      svg.appendChild(el("line", { x1: x0, x2: x1, y1: ty, y2: ty, stroke: "#8A8A8A", "stroke-width": 1.25, "stroke-dasharray": "5 4" }));
      var fs = narrow ? 11 : 12, ph = 20;
      var py = ty - ph / 2;
      if (py < y0 - 8) py = y0 - 8;
      if (py + ph > y1 + 8) py = y1 + 8 - ph;
      var lTxt = "Target", rTxt = usd(target);
      var lw = lTxt.length * fs * 0.58 + 14, rw = rTxt.length * fs * 0.6 + 14;
      svg.appendChild(el("rect", { x: x0 + 4, y: py, width: lw, height: ph, fill: "#EFEFEF" }));
      svg.appendChild(el("text", { x: x0 + 4 + lw / 2, y: py + 14, "text-anchor": "middle", fill: "#404040", "font-size": fs, "font-family": "Poppins, sans-serif" }, lTxt));
      svg.appendChild(el("rect", { x: x1 - 4 - rw, y: py, width: rw, height: ph, fill: "#EFEFEF" }));
      svg.appendChild(el("text", { x: x1 - 4 - rw / 2, y: py + 14, "text-anchor": "middle", fill: "#404040", "font-size": fs, "font-family": "Poppins, sans-serif" }, rTxt));
    }

    // Bottom time axis: about 4-5 labels in WAT
    var axisY = y1 + 8;
    svg.appendChild(el("line", { x1: x0, x2: x1, y1: axisY, y2: axisY, stroke: "#E5E5E5", "stroke-width": 1 }));
    var want = narrow ? 4 : 6;
    var every = Math.max(1, Math.round(cs.length / want));
    var prevDay = null;
    for (var i = cs.length - 1 - Math.floor(every / 2); i >= 0; i -= every) {
      var t = cs[i].t;
      var lab = watHM(t);
      var day = watDay(t);
      if (st.tf === "1h" && day !== prevDay && prevDay !== null) lab = day;
      prevDay = day;
      svg.appendChild(el("text", { x: X(i), y: H - 6, "text-anchor": "middle", fill: MUTED, "font-size": narrow ? 11 : 12, "font-family": "Poppins, sans-serif" }, lab));
    }

    // Hover / touch crosshair
    var tip = $("kc-tip");
    if (st.hover !== null) {
      var idx = Math.max(0, Math.min(cs.length - 1, Math.floor((st.hover - x0) / step)));
      var c = cs[idx];
      var hx = X(idx);
      svg.appendChild(el("line", { x1: hx, x2: hx, y1: y0 - 6, y2: axisY, stroke: INK, "stroke-width": 1, "stroke-dasharray": "3 3" }));
      tip.hidden = false;
      tip.innerHTML = "";
      var t1 = document.createElement("strong");
      t1.textContent = watDay(c.t) + ", " + watHM(c.t) + " WAT";
      tip.appendChild(t1);
      [["O", c.o], ["H", c.h], ["L", c.l], ["C", c.c]].forEach(function (p) {
        var s = document.createElement("span");
        s.textContent = p[0] + " " + usd(p[1]);
        tip.appendChild(s);
      });
      var tw = tip.offsetWidth || 150;
      var left = hx + 12;
      if (left + tw > W - 4) left = hx - tw - 12;
      tip.style.left = Math.max(4, left) + "px";
      tip.style.top = "8px";
    } else {
      tip.hidden = true;
    }
    svg.setAttribute("aria-label", "BTC " + st.tf + " " + (st.mode === "line" ? "line" : "candlestick") + " chart, " + cs.length + " candles, latest close " + usd(cs[cs.length - 1].c) + (target !== null ? ", target " + usd(target) : ""));
  }

  function fromSnapshotTicks() {
    // Build OHLC candles from the snapshot's recorded ticks (t_wat HH:MM:SS, btc).
    var s = st.snapSeries;
    if (!s || !s.length) return [];
    var size = TF_MS[st.tf];
    var now = Date.now();
    var base = new Date(now + 3600000); // WAT date
    var out = [], map = {};
    s.forEach(function (p) {
      var m = /^(\d\d):(\d\d):(\d\d)$/.exec(p.t_wat || "");
      if (!m || !isNum(p.btc)) return;
      var t = Date.UTC(base.getUTCFullYear(), base.getUTCMonth(), base.getUTCDate(), +m[1], +m[2], +m[3]) - 3600000;
      if (t > now + 60000) t -= 86400000;
      var k = Math.floor(t / size) * size;
      if (!map[k]) { map[k] = { t: k, o: p.btc, h: p.btc, l: p.btc, c: p.btc }; out.push(map[k]); }
      else { var c = map[k]; c.h = Math.max(c.h, p.btc); c.l = Math.min(c.l, p.btc); c.c = p.btc; }
    });
    return out.sort(function (a, b) { return a.t - b.t; });
  }

  function setFoot(msg) { $("kc-foot").textContent = msg || ""; }

  function loadCandles() {
    var tf = st.tf;
    return fetch("/api/candles?tf=" + tf, { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) {
        if (tf !== st.tf) return;
        st.candles = d.candles || [];
        st.source = d.source === "binance" ? "Binance BTC/USDT" : "Coinbase BTC/USD";
        setFoot("Candles from " + st.source + ". Target from the active Bayse 15-minute round.");
        draw();
      })
      .catch(function () {
        return fetch("/api/snapshot", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (s) {
          st.snapSeries = (s.paper && s.paper.price_series) || [];
        }).catch(function () {}).then(function () {
          if (tf !== st.tf) return;
          st.candles = fromSnapshotTicks();
          setFoot(st.candles.length ? "Candle sources unavailable. Showing candles built from recorded Kairos BTC ticks." : "");
          draw();
        });
      });
  }

  function loadLive() {
    return fetch("/api/live-chart", { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) {
        if (d.updatedAt) st.offset = Date.parse(d.updatedAt) - Date.now();
        st.live = d;
        renderHeader();
        renderCountdown();
        draw();
      })
      .catch(function () { /* keep last values */ });
  }

  function refresh() {
    if (st.loading || document.hidden) return;
    st.loading = true;
    Promise.all([loadLive(), loadCandles()]).then(function () { st.loading = false; }, function () { st.loading = false; });
  }

  Array.prototype.forEach.call(document.querySelectorAll(".kc-tf"), function (b) {
    b.addEventListener("click", function () {
      st.tf = b.getAttribute("data-tf");
      st.hover = null;
      Array.prototype.forEach.call(document.querySelectorAll(".kc-tf"), function (o) { o.setAttribute("aria-pressed", String(o === b)); });
      loadCandles();
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll(".kc-mode"), function (b) {
    b.addEventListener("click", function () {
      st.mode = b.getAttribute("data-mode");
      Array.prototype.forEach.call(document.querySelectorAll(".kc-mode"), function (o) { o.setAttribute("aria-pressed", String(o === b)); });
      draw();
    });
  });

  var svg = $("kc-svg");
  function at(e) { var r = svg.getBoundingClientRect(); st.hover = e.clientX - r.left; draw(); }
  svg.addEventListener("pointermove", at);
  svg.addEventListener("pointerdown", at);
  svg.addEventListener("pointerleave", function () { st.hover = null; draw(); });
  svg.addEventListener("pointercancel", function () { st.hover = null; draw(); });
  window.addEventListener("resize", draw);

  refresh();
  setInterval(refresh, 10000);
  setInterval(renderCountdown, 1000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });
})();
