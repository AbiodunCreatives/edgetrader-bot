(function () {
  "use strict";
  var REFRESH_MS = 30000;
  var state = { data: null, filter: "all", source: "live", loading: false };

  var $ = function (id) { return document.getElementById(id); };
  var NA = "n/a";

  function money(v, signed) {
    if (v === null || v === undefined || isNaN(v)) return NA;
    var s = "$" + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (signed) return (v < 0 ? "\u2212" : "+") + s;
    return (v < 0 ? "\u2212" : "") + s;
  }
  function pct(v, digits, signed) {
    if (v === null || v === undefined || isNaN(v)) return NA;
    var x = v * 100;
    var s = Math.abs(x).toFixed(digits === undefined ? 1 : digits) + "%";
    if (signed) return (x < 0 ? "\u2212" : "+") + s;
    return (x < 0 ? "\u2212" : "") + s;
  }
  function cents(v) {
    if (v === null || v === undefined || isNaN(v)) return NA;
    var c = (v * 100).toFixed(1).replace(/\.0$/, "");
    return c + "\u00A2";
  }
  function num(v, d) {
    if (v === null || v === undefined || isNaN(v)) return NA;
    return Number(v).toLocaleString("en-US", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 });
  }
  function int(v) { return v === null || v === undefined ? NA : Number(v).toLocaleString("en-US"); }
  function text(id, v) { var el = $(id); if (el) el.textContent = v; }
  function esc(s) { return String(s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function reasonLabel(r) {
    var s = String(r || "").toLowerCase().replace(/_/g, " ");
    s = s.charAt(0).toUpperCase() + s.slice(1);
    return s.replace(/\bev\b/g, "EV").replace(/\bbtc\b/g, "BTC");
  }
  function hms(wat) {
    if (!wat) return NA;
    var m = /(\d{2}:\d{2}:\d{2})/.exec(wat);
    return m ? m[1] : wat;
  }

  function renderHero(d) {
    var p = d.paper || {};
    var l = p.latest_decision;
    if (!l) { text("h-action", "No decisions yet"); return; }
    text("h-action", l.action);
    text("h-side", l.side ? "Side " + l.side : "No side chosen");
    var reasons = (l.reasons || []).map(reasonLabel);
    text("h-reason", l.action === "ENTER" ? "Paper entry, stake " + money(l.stake) : (reasons.length ? "Reason: " + reasons[0] + (reasons.length > 1 ? ". Also " + reasons.slice(1).join(", ").toLowerCase() : "") : ""));
    text("h-edge", pct(l.net_edge, 2, true));
    text("h-model", pct(l.model_prob));
    text("h-cost", l.ask_plus_fee === null ? NA : cents(l.ask) + " + " + cents(l.fee));
    text("h-spot", money(l.spot));
    text("h-beat", money(l.beat));
    text("h-spread", cents(l.spread));
    text("h-gap", p.feed_gap_bps === null || p.feed_gap_bps === undefined ? NA : p.feed_gap_bps.toFixed(1) + " bps");
    var foot = "Decision #" + l.id + " at " + hms(l.timestamp_wat) + " WAT";
    if (l.window_wat) foot += ". Window " + l.window_wat + " WAT";
    if (l.edge_hurdle !== null && l.edge_hurdle !== undefined) foot += ". Edge hurdle " + pct(l.edge_hurdle);
    text("h-foot", foot);
  }

  function hm(hours) {
    if (hours === null || hours === undefined || isNaN(hours)) return NA;
    var mins = Math.round(hours * 60);
    return Math.floor(mins / 60) + "h " + String(mins % 60).padStart(2, "0") + "m";
  }
  function signedPctPoints(v) {
    if (v === null || v === undefined || isNaN(v)) return NA;
    return (v < 0 ? "\u2212" : "+") + Math.abs(v).toFixed(2) + "%";
  }

  function renderScorecard(d) {
    var perf = d.performance || {}, p = d.paper || {}, r = d.recorder || {};
    var fired = perf.calls_fired !== undefined ? perf.calls_fired : p.enters;
    text("s-calls", int(fired));
    text("s-calls-note", int(perf.open_calls || 0) + " open, " + int(perf.passes !== undefined ? perf.passes : p.passes) +
      " passes across " + int(perf.windows_watched !== undefined ? perf.windows_watched : p.windows) + " windows");
    var settled = perf.settled_calls || 0;
    text("s-correct", int(perf.correct_calls || 0) + " / " + int(settled));
    text("s-correct-note", settled > 0 && perf.win_rate_pct !== null && perf.win_rate_pct !== undefined
      ? perf.win_rate_pct.toFixed(1) + "% win rate, " + int(perf.wrong_calls || 0) + " wrong"
      : "Win rate: \u2014 until a call settles");
    text("s-pnl", money(perf.total_pnl_usd || 0, true));
    text("s-pnl-note", signedPctPoints(perf.total_pnl_pct || 0) + " on " + money(perf.bankroll_start || 1000) +
      " bankroll, Day " + money(perf.day_pnl_usd || 0, true));
    var age = d.updated_at_epoch_ms ? (Date.now() - d.updated_at_epoch_ms) / 1000 : 0;
    var live = state.source === "live" && age <= 180;
    text("s-sys", live ? "Live" : (state.source === "bundled" ? "Offline" : "Stale"));
    var bar = $("m-rec-bar");
    bar.setAttribute("aria-valuenow", String(r.pct_complete || 0));
    bar.firstElementChild.style.width = Math.max(0, Math.min(100, r.pct_complete || 0)) + "%";
    var gap = p.feed_gap_bps === null || p.feed_gap_bps === undefined ? NA : p.feed_gap_bps.toFixed(1) + " bps";
    var kill = p.kill_switch && p.kill_switch.tripped ? "Kill switch tripped" : "Kill switch clear";
    text("s-sys-note", hm(r.elapsed_hours) + " of " + int(r.target_hours) + "h recorded. Feed gap " + gap + ", " + kill);
  }

  function renderCalls(d) {
    var perf = d.performance || {};
    var calls = perf.calls || [];
    var empty = $("calls-empty"), wrap = $("calls-wrap");
    if (!calls.length) {
      var fired = perf.calls_fired || 0;
      var hurdle = perf.edge_hurdle !== null && perf.edge_hurdle !== undefined ? (perf.edge_hurdle * 100).toFixed(1) + "%" : "its edge hurdle";
      empty.hidden = false;
      wrap.hidden = true;
      empty.innerHTML = fired === 0
        ? "<strong>0 calls fired yet.</strong> Kairos only fires when net edge after Bayse fees clears " + esc(hurdle) + " with enough book depth."
        : "<strong>" + int(fired) + " call" + (fired === 1 ? "" : "s") + " fired.</strong> No paper position has been recorded yet.";
    } else {
      empty.hidden = true;
      wrap.hidden = false;
      $("call-rows").innerHTML = calls.map(function (c) {
        var pnl = c.status === "OPEN" ? c.unrealized_pnl_usd : c.realized_pnl_usd;
        return "<tr><td class=\"t\">" + esc(c.opened_at_wat ? hms(c.opened_at_wat) : NA) + "</td><td class=\"window\">" + esc(c.window || NA) +
          "</td><td class=\"side\">" + esc(c.side || NA) + "</td><td class=\"num entry\" data-label=\"Entry\">" + cents(c.entry_price) +
          "</td><td class=\"num fee\" data-label=\"Fee\">" + money(c.fee_usd) + "</td><td class=\"num stake\" data-label=\"Stake\">" + money(c.stake_usd) +
          "</td><td class=\"outcome\"><span class=\"outcome-tag outcome-" + esc(String(c.status).toLowerCase()) + "\">" + esc(c.status) + "</span></td>" +
          "<td class=\"num pnl\" data-label=\"P&amp;L\">" + (pnl === null || pnl === undefined ? NA : money(pnl, true)) + (c.status === "OPEN" && pnl !== null && pnl !== undefined ? " open" : "") + "</td></tr>";
      }).join("");
    }
    $("calls-totals").innerHTML =
      row(money(perf.realized_pnl_usd || 0, true), "Realized P&L", int(perf.settled_calls || 0) + " settled, " + int(perf.open_calls || 0) + " open") +
      row(perf.unrealized_pnl_usd === null || perf.unrealized_pnl_usd === undefined ? NA : money(perf.unrealized_pnl_usd, true), "Unrealized P&L on open calls", "Marked at the latest best bid") +
      row(money(perf.total_fees_usd || 0), "Fees paid, paper", "Bayse taker fees are charged in shares");
  }

  function renderSpark(d) {
    if (!$("spark")) return;
    var s = (d.paper && d.paper.price_series) || [];
    var svg = $("spark");
    var W = 600, H = 180, padT = 12, padB = 12;
    if (s.length < 2) { svg.innerHTML = ""; text("spark-range", "Not enough price ticks yet"); return; }
    var vals = s.map(function (x) { return x.btc; });
    var beats = [];
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    if (hi - lo < 1) { hi += 1; lo -= 1; }
    var span = hi - lo;
    var x = function (i) { return (i / (s.length - 1)) * W; };
    var y = function (v) { return padT + (1 - (v - lo) / span) * (H - padT - padB); };
    var pts = s.map(function (p, i) { return x(i).toFixed(1) + "," + y(p.btc).toFixed(1); }).join(" ");
    var last = s[s.length - 1];
    svg.innerHTML =
      '<line x1="0" y1="' + (H - padB) + '" x2="' + W + '" y2="' + (H - padB) + '" stroke="#0A0A0A" stroke-width="2" vector-effect="non-scaling-stroke"/>' +
      '<polyline points="' + pts + '" fill="none" stroke="#0A0A0A" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>' +
      '<circle cx="' + x(s.length - 1).toFixed(1) + '" cy="' + y(last.btc).toFixed(1) + '" r="4" fill="#0A0A0A"/>';
    svg.setAttribute("aria-label", "BTC price from " + money(vals[0]) + " at " + s[0].t_wat + " WAT to " + money(last.btc) + " at " + last.t_wat + " WAT");
    text("spark-range", "Low " + money(lo) + ", high " + money(hi) + ", latest " + money(last.btc));
    text("spark-time", s[0].t_wat + " to " + last.t_wat + " WAT, " + s.length + " ticks");
  }

  function renderBars(d) {
    var list = (d.paper && d.paper.pass_reason_counts) || [];
    var el = $("bars");
    if (!list.length) { el.innerHTML = '<p class="muted">No passes recorded yet.</p>'; return; }
    var max = list[0].count || 1;
    el.innerHTML = list.map(function (r) {
      var w = Math.max(1, (r.count / max) * 100);
      return '<div class="bar-row"><span class="bar-name">' + esc(reasonLabel(r.reason)) + '</span><span class="bar-count">' + int(r.count) +
        '</span><span class="bar-track" aria-hidden="true"><span class="bar-fill" style="width:' + w.toFixed(1) + '%"></span></span></div>';
    }).join("");
  }

  function renderRows(d) {
    var list = (d.paper && d.paper.recent_decisions) || [];
    var f = state.filter;
    var rows = list.filter(function (r) {
      if (f === "all") return true;
      if (f === "ENTER" || f === "PASS") return r.action === f;
      return r.side === f;
    });
    $("rows").innerHTML = rows.map(function (r) {
      return "<tr><td class=\"t\">" + esc(hms(r.timestamp_wat)) + "</td><td class=\"action\">" + esc(r.action) + "</td><td class=\"side\">" + esc(r.side || NA) +
        "</td><td class=\"num model\" data-label=\"Model\">" + pct(r.model_prob) + "</td><td class=\"num cost\" data-label=\"Ask + fee\">" + (r.ask_plus_fee === null ? NA : cents(r.ask_plus_fee)) +
        "</td><td class=\"num edge\" data-label=\"Net edge\">" + pct(r.net_edge, 1, true) + "</td><td class=\"reasons\">" + esc((r.reasons || []).map(reasonLabel).join(", ") || NA) + "</td></tr>";
    }).join("");
    $("rows-empty").hidden = rows.length > 0;
  }

  function row(label, value, note) {
    return "<div><dt>" + esc(label) + "</dt><dd>" + esc(value) + (note ? '<span class="muted">' + esc(note) + "</span>" : "") + "</dd></div>";
  }

  function renderRecorder(d) {
    var r = d.recorder || {};
    $("rec-rows").innerHTML =
      row(num(r.elapsed_hours, 1) + " h", "Hours recorded of " + int(r.target_hours), "Started " + (r.started_wat || NA) + ", ends " + (r.ends_wat || NA)) +
      row(int(r.markets), "Markets seen") +
      row(int(r.book_snapshots), "Order book snapshots") +
      row(int(r.btc_ticks), "BTC price ticks") +
      row(int(r.feed_checks), "Feed checks", int(r.feed_disagreements) + " flagged as disagreement, largest gap " + (r.max_feed_gap_bps === null || r.max_feed_gap_bps === undefined ? NA : r.max_feed_gap_bps.toFixed(2) + " bps")) +
      row(int(r.resolved_up) + " / " + int(r.resolved_down), "Resolved Up / Down", int(r.resolved_total) + " resolved markets");
    var rp = r.replay || {};
    $("replay-rows").innerHTML = r.replay ?
      row(int(rp.markets_replayed), "Markets replayed") +
      row(int(rp.decisions), "Replay decisions", int(rp.enter_decisions) + " would have entered") +
      row(int(rp.trades_settled), "Simulated trades settled") +
      row(int(rp.lookahead_violations), "Lookahead violations") +
      row("Verdict", rp.verdict || NA) : row(NA, "Replay summary not available yet");
    var c = r.calibration || {};
    $("cal-rows").innerHTML = r.calibration ?
      row(int(c.usable_markets), "Resolved markets usable for the model", int(c.resolved_with_outcome) + " resolved with a recorded outcome") +
      row(int(c.holdout_forecasts), "Holdout forecasts evaluated", "At least 100 are needed before judging the model") +
      row(c.holdout_brier === null || c.holdout_brier === undefined ? NA : c.holdout_brier.toFixed(4), "Model Brier score on holdout, lower is better") +
      row(c.market_mid_holdout_brier === null || c.market_mid_holdout_brier === undefined ? NA : c.market_mid_holdout_brier.toFixed(4), "Market midpoint Brier score on holdout") +
      row("0.2500", "Naive 50% baseline Brier score") +
      row("Verdict", c.verdict || NA) : row(NA, "Calibration summary not available yet");
  }

  function renderRisk(d) {
    var g = d.guardrails || [];
    $("risk-rows").innerHTML = g.map(function (x) { return row(x.limit, x.rule, x.detail); }).join("");
    var p = d.paper || {};
    var k = p.kill_switch || {};
    $("state-rows").innerHTML =
      row(k.status || NA, "Kill switch", k.reason || "New paper entries are allowed") +
      row((p.exposure_pct === undefined || p.exposure_pct === null ? NA : p.exposure_pct.toFixed(1) + "%"), "Current exposure against the 20% cap", money(p.exposure_usd) + " open") +
      row(money(p.day_pnl, true), "Day P&L, paper", "Daily loss limit is -5%") +
      row(int(p.total_decisions), "Paper decisions so far", int(p.enters) + " enter, " + int(p.passes) + " pass, across " + int(p.windows) + " windows") +
      row(d.live_trading_enabled ? "Enabled" : "Disabled", "Live trading");
  }

  function render(d) {
    state.data = d;
    var stamp = hms(d.updated_at_wat);
    text("updated", "Updated " + stamp + " WAT");
    renderHero(d); renderScorecard(d); renderCalls(d); renderSpark(d); renderBars(d); renderRows(d); renderRecorder(d); renderRisk(d);
    var age = d.updated_at_epoch_ms ? (Date.now() - d.updated_at_epoch_ms) / 1000 : 0;
    var msg = "";
    if (state.source === "bundled") msg = "Live feed unavailable. Showing the snapshot bundled at deploy time.";
    else if (age > 180) msg = "Snapshot is " + Math.round(age / 60) + " minutes old. Waiting for the next live sync.";
    text("status", msg);
  }

  function load(manual) {
    if (state.loading) return Promise.resolve();
    state.loading = true;
    var btn = $("refresh");
    if (manual) { btn.disabled = true; btn.textContent = "Refreshing"; }
    return fetch("/api/snapshot", { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("api " + r.status); return r.json(); })
      .then(function (d) { state.source = "live"; render(d); })
      .catch(function () {
        return fetch("/kairos-snapshot.json", { cache: "no-store" })
          .then(function (r) { if (!r.ok) throw new Error("bundled " + r.status); return r.json(); })
          .then(function (d) { state.source = "bundled"; if (!state.data || state.source) render(d); })
          .catch(function () { text("status", "Could not load the snapshot. Try Refresh again."); });
      })
      .then(function () {
        state.loading = false;
        if (manual) { btn.disabled = false; btn.textContent = "Refresh"; }
      });
  }

  // Tabs
  var tabs = Array.prototype.slice.call(document.querySelectorAll('[role="tab"]'));
  function selectTab(tab) {
    // Secondary panels: clicking the open tab closes it again.
    var close = tab && tab.getAttribute("aria-selected") === "true";
    tabs.forEach(function (t) {
      var on = !close && t === tab;
      t.setAttribute("aria-selected", on ? "true" : "false");
      $(t.getAttribute("aria-controls")).hidden = !on;
    });
    try { history.replaceState(null, "", close || !tab ? location.pathname : "#" + tab.id.replace("tab-", "")); } catch (e) {}
  }
  tabs.forEach(function (t, i) {
    t.addEventListener("click", function () { selectTab(t); });
    t.addEventListener("keydown", function (e) {
      var n = null;
      if (e.key === "ArrowRight") n = tabs[(i + 1) % tabs.length];
      if (e.key === "ArrowLeft") n = tabs[(i + tabs.length - 1) % tabs.length];
      if (n) { e.preventDefault(); n.focus(); selectTab(n); }
    });
  });
  var hash = (location.hash || "").replace("#", "");
  var initial = tabs.filter(function (t) { return t.id === "tab-" + hash; })[0];
  if (initial) selectTab(initial);

  // Filters
  Array.prototype.forEach.call(document.querySelectorAll(".filter"), function (b) {
    b.addEventListener("click", function () {
      state.filter = b.getAttribute("data-filter");
      Array.prototype.forEach.call(document.querySelectorAll(".filter"), function (o) { o.setAttribute("aria-pressed", o === b ? "true" : "false"); });
      if (state.data) renderRows(state.data);
    });
  });

  $("refresh").addEventListener("click", function () { load(true); });
  document.addEventListener("visibilitychange", function () { if (!document.hidden) load(false); });
  load(false);
  setInterval(function () { if (!document.hidden) load(false); }, REFRESH_MS);
})();
