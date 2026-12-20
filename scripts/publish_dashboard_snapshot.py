#!/usr/bin/env python3
"""Build a compact, read-only Kairos paper-mode snapshot and (optionally) publish it to a Gist.

Safety:
- Both SQLite databases are opened strictly read-only (file:...?mode=ro) and copied with the
  sqlite3 backup API into a temp file, so the running recorder / paper runner / Telegram bot are
  never blocked, locked or written to.
- The output contains only non-sensitive paper telemetry. No tokens, chat IDs, env values or paths.
- Replay and calibration summaries run the project's own read-only CLI against the temp copies.

Usage:
  python3 publish_dashboard_snapshot.py --out kairos-snapshot.json            # one snapshot to a file
  python3 publish_dashboard_snapshot.py --gist-id <ID> --interval 30         # publish loop
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

WAT = timezone(timedelta(hours=1), "WAT")
DATA = Path("/workspace/edgetrader-data")
PAPER_DB = DATA / "kairos_paper.db"
RECORDER_DB = DATA / "bayse_btc15m.db"
KILL_FLAG = Path("/workspace/edgetrader-bot/edgetrader.kill")
CLI = Path(os.environ.get("KAIROS_CLI") or ("/workspace/edgetrader-bot/.venv/bin/edgetrader" if Path("/workspace/edgetrader-bot/.venv/bin/edgetrader").exists() else "/usr/local/bin/edgetrader"))
RECORDER_START_UTC = datetime(2026, 12, 18, 17, 54, 47, tzinfo=UTC)  # Fri 18 Dec 18:54 WAT
RECORDER_HOURS = 48.0
START_BANKROLL = 1000.0

GUARDRAILS = [
    {"rule": "Stake per market", "limit": "5% of bankroll", "detail": "One paper order never exceeds 5% of the bankroll."},
    {"rule": "Adjacent windows", "limit": "5% combined", "detail": "Same and neighbouring 15-minute windows together stay within 5%."},
    {"rule": "Total exposure", "limit": "20% of bankroll", "detail": "All open paper positions together stay within 20%."},
    {"rule": "Daily loss kill switch", "limit": "-5% in a day", "detail": "Trading stops for the day after a 5% loss."},
    {"rule": "Drawdown kill switch", "limit": "-10% over 7 days", "detail": "Trading stops after a 10% fall from the 7-day equity peak."},
    {"rule": "Loss cooldown", "limit": "3 losses, 60 min", "detail": "Three losses in a row pause new entries for 60 minutes."},
    {"rule": "Feed halt", "limit": "20 bps gap", "detail": "Entries halt when Coinbase and Kraken differ by more than 20 bps."},
    {"rule": "Sizing", "limit": "No averaging down", "detail": "No martingale, no averaging down, no recovery sizing."},
    {"rule": "Mode", "limit": "Paper only", "detail": "Live trading is disabled; orders are simulated."},
]


def fnum(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def rnd(v, n=4):
    return None if v is None else round(float(v), n)


def parse(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def wat(dt):
    return None if dt is None else dt.astimezone(WAT).strftime("%Y-%m-%d %H:%M:%S WAT")


def snapshot_copy(src: Path, dst: Path) -> sqlite3.Connection:
    """Copy a live WAL database into dst using a read-only source connection."""
    s = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        d = sqlite3.connect(dst)
        s.backup(d)
    finally:
        s.close()
    d.row_factory = sqlite3.Row
    return d


def tables(c):
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def decision_row(r, markets):
    try:
        inputs = json.loads(r["inputs_json"] or "{}")
    except ValueError:
        inputs = {}
    try:
        reasons = list(json.loads(r["reason_codes"] or "[]"))
    except ValueError:
        reasons = []
    side = r["side"]
    p_up = fnum(r["p_hat"])
    p_side = None
    if p_up is not None and side:
        p_side = p_up if str(side).lower() == "up" else 1 - p_up
    elif p_up is not None:
        p_side = p_up
    ask, fee = fnum(r["ask"]), fnum(r["fee"])
    edge = None
    key = f"{str(side).lower()}_edge" if side else None
    if key and inputs.get(key) is not None:
        edge = fnum(inputs[key])
    elif p_side is not None and ask is not None and fee is not None:
        edge = p_side - (ask + fee)
    bid = fnum(inputs.get(f"{str(side).lower()}_bid")) if side else None
    spread = ask - bid if ask is not None and bid is not None else None
    model = inputs.get("model") or {}
    m = markets.get(r["market_id"], {})
    beat = fnum(model.get("S0")) or fnum(m.get("price_to_beat"))
    spot = fnum(model.get("S_t"))
    ws = parse(m.get("window_start_utc"))
    we = parse(m.get("window_end_utc"))
    return {
        "id": r["id"],
        "timestamp_wat": wat(parse(r["decided_ts_utc"])),
        "action": str(r["action"]).upper(),
        "side": side,
        "stake": fnum(r["size"]) if str(r["action"]).upper() == "ENTER" else 0.0,
        "model_prob": rnd(p_side),
        "ask": rnd(ask),
        "fee": rnd(fee, 5),
        "ask_plus_fee": rnd(ask + fee, 5) if ask is not None and fee is not None else None,
        "net_edge": rnd(edge),
        "edge_hurdle": rnd(fnum(inputs.get("edge_hurdle"))),
        "beat": rnd(beat, 2),
        "spot": rnd(spot, 2),
        "spread": rnd(spread),
        "seconds_to_expiry": rnd(fnum(inputs.get("seconds_to_expiry")), 0),
        "window_wat": (ws.astimezone(WAT).strftime("%H:%M") + " to " + we.astimezone(WAT).strftime("%H:%M")) if ws and we else None,
        "market": m.get("slug"),
        "reasons": reasons,
        "_decided": r["decided_ts_utc"],
        "_bankroll": fnum(inputs.get("bankroll")),
    }


def price_series(c, points=60):
    rows = c.execute(
        "SELECT lower(source) s, price, received_ts_utc t FROM btc_ticks ORDER BY received_ts_utc DESC LIMIT ?",
        (points * 3,),
    ).fetchall()
    cb = [(parse(r["t"]), fnum(r["price"])) for r in rows if r["s"] == "coinbase"]
    kr = [(parse(r["t"]), fnum(r["price"])) for r in rows if r["s"] == "kraken"]
    cb.reverse()
    kr.reverse()
    out = []
    for t, p in cb:
        if t is None or p is None:
            continue
        best = None
        for kt, kp in kr:
            if kt is None or kp is None:
                continue
            d = abs((kt - t).total_seconds())
            if best is None or d < best[0]:
                best = (d, kp)
        gap = None
        k = None
        if best and best[0] <= 10:
            k = best[1]
            mid = (p + k) / 2
            gap = abs(p - k) / mid * 10000 if mid > 0 else None
        out.append({"t_wat": t.astimezone(WAT).strftime("%H:%M:%S"), "btc": round(p, 2),
                    "kraken": round(k, 2) if k is not None else None, "gap_bps": rnd(gap, 2)})
    return out[-points:]


def build_paper(c):
    t = tables(c)
    markets = {r["market_id"]: dict(r) for r in c.execute("SELECT * FROM markets")} if "markets" in t else {}
    rows = c.execute("SELECT * FROM decisions ORDER BY id DESC").fetchall() if "decisions" in t else []
    decisions = [decision_row(r, markets) for r in rows]
    actions = Counter(d["action"] for d in decisions)
    reasons = Counter()
    for d in decisions:
        if d["action"] == "PASS":
            reasons.update(d["reasons"])

    start = START_BANKROLL
    if decisions and decisions[0]["_bankroll"]:
        start = decisions[0]["_bankroll"]
    realized = 0.0
    day = 0.0
    exposure = 0.0
    open_positions = 0
    settled = 0
    now = datetime.now(UTC)
    day_start = now.astimezone(WAT).replace(hour=0, minute=0, second=0, microsecond=0)
    if "positions" in t:
        cols = {r[1] for r in c.execute("PRAGMA table_info(positions)")}
        has_settled = {"settled", "cost", "payout"} <= cols
        for p in c.execute("SELECT * FROM positions"):
            p = dict(p)
            cost = fnum(p.get("cost"))
            if cost is None:
                cost = (fnum(p.get("size")) or 0) * (fnum(p.get("avg_price")) or 0)
            is_settled = bool(p.get("settled")) if has_settled else False
            if is_settled:
                settled += 1
                pnl = (fnum(p.get("payout")) or 0) - cost
                realized += pnl
                w = parse(p.get("updated_ts_utc"))
                if w and w >= day_start:
                    day += pnl
            elif (fnum(p.get("size")) or 0) > 0:
                open_positions += 1
                exposure += cost
    current = start + realized
    tripped = KILL_FLAG.exists()
    kill_reason = None
    if "kill_switch" in t:
        k = c.execute("SELECT tripped, reason FROM kill_switch WHERE id=1").fetchone()
        if k and k[0]:
            tripped = True
            kill_reason = k[1]

    def clean(d):
        return {k: v for k, v in d.items() if not k.startswith("_")}

    series = price_series(c)
    feed = series[-1]["gap_bps"] if series else None
    return {
        "bankroll_start": round(start, 2),
        "bankroll_current": round(current, 2),
        "realized_pnl": round(realized, 2),
        "day_pnl": round(day, 2),
        "exposure_usd": round(exposure, 2),
        "exposure_pct": round(exposure / current * 100, 2) if current else None,
        "exposure_cap_pct": 20.0,
        "open_positions": open_positions,
        "settled_positions": settled,
        "kill_switch": {"tripped": tripped, "status": "TRIPPED" if tripped else "Clear", "reason": kill_reason},
        "total_decisions": len(decisions),
        "enters": actions.get("ENTER", 0),
        "passes": actions.get("PASS", 0),
        "windows": len({d["market"] for d in decisions if d["market"]}),
        "first_decision_wat": wat(parse(decisions[-1]["_decided"])) if decisions else None,
        "latest_decision": clean(decisions[0]) if decisions else None,
        "recent_decisions": [clean(d) for d in decisions[:25]],
        "pass_reason_counts": [{"reason": k, "count": v} for k, v in reasons.most_common()],
        "feed_gap_bps": feed,
        "price_series": series,
    }


def build_performance(c, paper, recorder_conn=None):
    """Scorecard of fired paper calls and P&L, computed from the paper database copy."""
    t = tables(c)
    markets = {r["market_id"]: dict(r) for r in c.execute("SELECT * FROM markets")} if "markets" in t else {}
    start = paper.get("bankroll_start") or START_BANKROLL

    fees_by_pos = {}
    first_fill = {}
    total_fees = 0.0
    if "fills" in t and "orders" in t:
        for r in c.execute(
            "SELECT o.market_id, o.outcome_id, f.fee, f.filled_ts_utc FROM fills f "
            "JOIN orders o ON o.order_id = f.order_id WHERE o.mode = 'paper' ORDER BY f.filled_ts_utc"
        ):
            key = (r[0], r[1])
            fee = fnum(r[2]) or 0.0
            fees_by_pos[key] = fees_by_pos.get(key, 0.0) + fee
            total_fees += fee
            first_fill.setdefault(key, r[3])

    def latest_bid(outcome_id):
        for conn in (c, recorder_conn):
            if conn is None or "book_snapshots" not in tables(conn):
                continue
            row = conn.execute(
                "SELECT best_bid FROM book_snapshots WHERE outcome_id=? AND best_bid IS NOT NULL "
                "ORDER BY received_ts_utc DESC LIMIT 1",
                (outcome_id,),
            ).fetchone()
            if row is not None and fnum(row[0]) is not None:
                return fnum(row[0])
        return None

    calls = []
    realized = 0.0
    unrealized = 0.0
    unrealized_known = True
    open_calls = settled = correct = wrong = 0
    now = datetime.now(UTC)
    day_start = now.astimezone(WAT).replace(hour=0, minute=0, second=0, microsecond=0)
    day_pnl = 0.0
    if "positions" in t:
        cols = {r[1] for r in c.execute("PRAGMA table_info(positions)")}
        has_settled = {"settled", "cost", "payout"} <= cols
        for p in c.execute("SELECT * FROM positions WHERE mode = 'paper' ORDER BY id DESC"):
            p = dict(p)
            size = fnum(p.get("size")) or 0.0
            cost = fnum(p.get("cost"))
            if cost is None:
                cost = size * (fnum(p.get("avg_price")) or 0.0)
            is_settled = bool(p.get("settled")) if has_settled else False
            payout = fnum(p.get("payout")) if has_settled else None
            m = markets.get(p["market_id"], {})
            if m.get("up_outcome_id") == p["outcome_id"]:
                side = "Up"
            elif m.get("down_outcome_id") == p["outcome_id"]:
                side = "Down"
            else:
                side = None
            ws, we = parse(m.get("window_start_utc")), parse(m.get("window_end_utc"))
            window = None
            if ws and we:
                window = ws.astimezone(WAT).strftime("%d %b %H:%M") + " to " + we.astimezone(WAT).strftime("%H:%M")
            key = (p["market_id"], p["outcome_id"])
            opened = first_fill.get(key)
            pnl = None
            unreal = None
            settled_at = None
            if is_settled:
                settled += 1
                pnl = (payout or 0.0) - cost
                realized += pnl
                if pnl > 0:
                    correct += 1
                    status = "WON"
                else:
                    wrong += 1
                    status = "LOST"
                w = parse(p.get("updated_ts_utc"))
                if w and w >= day_start:
                    day_pnl += pnl
                settled_at = wat(w)
            else:
                if size <= 0:
                    continue
                open_calls += 1
                status = "OPEN"
                bid = latest_bid(p["outcome_id"])
                if bid is not None:
                    unreal = size * bid - cost
                    unrealized += unreal
                else:
                    unrealized_known = False
            calls.append({
                "id": p["id"],
                "window": window,
                "side": side,
                "opened_at_wat": wat(parse(opened)) if opened else None,
                "entry_price": rnd(fnum(p.get("avg_price"))),
                "fee_usd": round(fees_by_pos.get(key, 0.0), 4),
                "stake_usd": round(cost, 2),
                "shares": rnd(size),
                "status": status,
                "realized_pnl_usd": round(pnl, 2) if pnl is not None else None,
                "unrealized_pnl_usd": round(unreal, 2) if unreal is not None else None,
                "settled_at_wat": settled_at,
            })

    total_pnl = realized + (unrealized if unrealized_known else 0.0)
    hurdle = None
    for d in paper.get("recent_decisions") or []:
        if d.get("edge_hurdle") is not None:
            hurdle = d["edge_hurdle"]
            break
    if hurdle is None and "decisions" in t:
        for r in c.execute("SELECT inputs_json FROM decisions ORDER BY id DESC LIMIT 200"):
            try:
                h = fnum(json.loads(r[0] or "{}").get("edge_hurdle"))
            except ValueError:
                h = None
            if h is not None:
                hurdle = rnd(h)
                break
    return {
        "calls_fired": paper.get("enters", 0),
        "passes": paper.get("passes", 0),
        "total_decisions": paper.get("total_decisions", 0),
        "windows_watched": paper.get("windows", 0),
        "open_calls": open_calls,
        "settled_calls": settled,
        "correct_calls": correct,
        "wrong_calls": wrong,
        "win_rate_pct": round(correct / settled * 100, 1) if settled else None,
        "bankroll_start": round(start, 2),
        "bankroll_current": round(start + realized, 2),
        "total_pnl_usd": round(total_pnl, 2),
        "total_pnl_pct": round(total_pnl / start * 100, 2) if start else None,
        "day_pnl_usd": round(day_pnl, 2),
        "realized_pnl_usd": round(realized, 2),
        "unrealized_pnl_usd": round(unrealized, 2) if unrealized_known else None,
        "total_fees_usd": round(total_fees, 4),
        "edge_hurdle": hurdle,
        "calls": calls[:30],
    }


def run_cli(args, timeout=90):
    try:
        p = subprocess.run([str(CLI), *args], capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        return p.stdout
    except Exception:
        return ""


def build_recorder(c, copy_path, heavy=True, cache=None):
    t = tables(c)

    def count(name):
        return int(c.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]) if name in t else 0

    now = datetime.now(UTC)
    elapsed = max(0.0, (now - RECORDER_START_UTC).total_seconds() / 3600)
    up = down = 0
    if "outcomes" in t:
        for r in c.execute("SELECT winner_label, COUNT(*) FROM outcomes GROUP BY winner_label"):
            if str(r[0]).lower() == "up":
                up = r[1]
            elif str(r[0]).lower() == "down":
                down = r[1]
    halted = 0
    max_gap = None
    if "feed_checks" in t:
        halted = int(c.execute("SELECT COUNT(*) FROM feed_checks WHERE disagreement=1").fetchone()[0])
        mg = c.execute("SELECT MAX(CAST(max_diff_bps AS REAL)) FROM feed_checks").fetchone()[0]
        max_gap = rnd(mg, 2)
    end = RECORDER_START_UTC + timedelta(hours=RECORDER_HOURS)
    out = {
        "started_wat": wat(RECORDER_START_UTC),
        "ends_wat": wat(end),
        "elapsed_hours": round(elapsed, 2),
        "target_hours": RECORDER_HOURS,
        "pct_complete": round(min(100.0, elapsed / RECORDER_HOURS * 100), 1),
        "markets": count("markets"),
        "book_snapshots": count("book_snapshots"),
        "btc_ticks": count("btc_ticks"),
        "feed_checks": count("feed_checks"),
        "feed_disagreements": halted,
        "max_feed_gap_bps": max_gap,
        "resolved_up": up,
        "resolved_down": down,
        "resolved_total": up + down,
    }
    summary = cache or {}
    if heavy:
        summary = {}
        rep = run_cli(["report", "--db", str(copy_path), "--json"])
        try:
            j = json.loads(rep)
            summary["replay"] = {
                "markets_replayed": j.get("markets_replayed"),
                "decisions": j.get("decisions"),
                "enter_decisions": j.get("enter_decisions"),
                "trades_settled": j.get("trades_settled"),
                "lookahead_violations": j.get("lookahead_violations"),
                "verdict": j.get("verdict"),
            }
        except ValueError:
            summary["replay"] = (cache or {}).get("replay")
        cal = run_cli(["calibrate", "--db", str(copy_path)])
        if cal:
            def grab(pattern, cast=float):
                m = re.search(pattern, cal)
                return cast(m.group(1)) if m else None
            verdict = None
            m = re.search(r"^Verdict:\s*(.+)$", cal, re.M)
            if m:
                verdict = m.group(1).strip()
            summary["calibration"] = {
                "resolved_with_outcome": grab(r"resolved markets with a recorded outcome:\s*(\d+)", int),
                "usable_markets": grab(r"resolved markets usable for the model:\s*(\d+)", int),
                "holdout_forecasts": grab(r"baseline, holdout\s+n=(\d+)", int),
                "holdout_brier": grab(r"baseline, holdout\s+n=\d+\s+Brier=([\d.]+)"),
                "market_mid_holdout_brier": grab(r"market mid, holdout\s+n=\d+\s+Brier=([\d.]+)"),
                "naive_brier": 0.25,
                "verdict": verdict,
            }
        else:
            summary["calibration"] = (cache or {}).get("calibration")
    out["replay"] = summary.get("replay")
    out["calibration"] = summary.get("calibration")
    return out, summary


SECRET_PATTERNS = [re.compile(p, re.I) for p in [r"token", r"chat_id", r"secret", r"api_key", r"password", r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"]]


def assert_clean(obj):
    text = json.dumps(obj)
    for p in SECRET_PATTERNS:
        if p.search(text):
            raise RuntimeError(f"snapshot failed secret scan: {p.pattern}")


def build(heavy=True, cache=None):
    with tempfile.TemporaryDirectory(prefix="kairos-snap-") as tmp:
        pc = snapshot_copy(PAPER_DB, Path(tmp) / "paper.db")
        rc_path = Path(tmp) / "rec.db"
        rc = snapshot_copy(RECORDER_DB, rc_path)
        try:
            paper = build_paper(pc)
            performance = build_performance(pc, paper, rc)
            recorder, summary = build_recorder(rc, rc_path, heavy=heavy, cache=cache)
        finally:
            pc.close()
            rc.close()
    now = datetime.now(UTC)
    snap = {
        "updated_at_wat": wat(now),
        "updated_at_epoch_ms": int(now.timestamp() * 1000),
        "mode": "PAPER",
        "live_trading_enabled": False,
        "paper": paper,
        "performance": performance,
        "recorder": recorder,
        "guardrails": GUARDRAILS,
    }
    assert_clean(snap)
    return snap, summary


def publish(gist_id, snap):
    """Update the snapshot Gist: GitHub REST API when a token env var is set (Fly.io), else gh CLI."""
    content = json.dumps(snap, separators=(",", ":"))
    token = (os.environ.get("KAIROS_GIST_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        import urllib.error
        import urllib.request

        body = json.dumps({"files": {"kairos-snapshot.json": {"content": content}}}).encode()
        req = urllib.request.Request(
            f"https://api.github.com/gists/{gist_id}",
            data=body,
            method="PATCH",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "kairos-dashboard-publisher",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"gist patch HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"gist patch HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"gist patch failed: {type(exc.reason).__name__}") from None
        return
    with tempfile.TemporaryDirectory(prefix="kairos-gist-") as tmp:
        f = Path(tmp) / "kairos-snapshot.json"
        f.write_text(content)
        p = subprocess.run(["gh", "gist", "edit", gist_id, "-f", "kairos-snapshot.json", str(f)],
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f"gist edit failed: {p.stderr.strip()[:300]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path)
    ap.add_argument("--gist-id")
    ap.add_argument("--interval", type=float, default=0, help="seconds between publishes; 0 = run once")
    ap.add_argument("--heavy-every", type=int, default=10, help="rerun replay/calibration every N cycles")
    a = ap.parse_args()
    cache = None
    cycle = 0
    while True:
        t0 = time.time()
        try:
            heavy = cache is None or cycle % max(1, a.heavy_every) == 0
            snap, cache = build(heavy=heavy, cache=cache)
            if a.out:
                a.out.write_text(json.dumps(snap, indent=1))
            if a.gist_id:
                publish(a.gist_id, snap)
            print(f"{snap['updated_at_wat']} ok decisions={snap['paper']['total_decisions']} "
                  f"books={snap['recorder']['book_snapshots']} gist={'yes' if a.gist_id else 'no'}", flush=True)
        except Exception as e:  # keep the loop alive
            print(f"{datetime.now(WAT).strftime('%Y-%m-%d %H:%M:%S WAT')} error {type(e).__name__}: {e}", flush=True)
        cycle += 1
        if not a.interval or a.interval <= 0:
            break
        time.sleep(max(1.0, a.interval - (time.time() - t0)))


if __name__ == "__main__":
    sys.exit(main())
