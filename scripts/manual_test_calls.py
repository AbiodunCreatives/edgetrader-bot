#!/usr/bin/env python3
"""Manual-test call watcher for Bayse BTC 15m (read-only, alerts only).

Standalone script. It reads public Bayse market data and Coinbase/Kraken BTC
spot, and sends Telegram messages with lowered-hurdle "manual test" calls so a
human can decide whether to place small manual trades. It NEVER places orders
and never writes to any database.

Rules: 120-780 s left, Coinbase/Kraken gap < 20 bps, ask in [0.05, 0.90],
spread <= 0.10, net edge after Bayse taker fee > +1.0%, at most one call per
15-minute window, stop after 5 calls.

Environment: TELEGRAM_BOT_TOKEN (required to send), TELEGRAM_CHAT_ID (required),
optional MANUAL_TEST_MAX_CALLS (default 5), MANUAL_TEST_DRY_RUN=1 (no Telegram,
prints cards instead). The token is never printed or logged.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402

from edgetrader.data.btc_feeds import check_disagreement, default_feeds  # noqa: E402
from edgetrader.math.fees import bayse_taker_fee  # noqa: E402
from edgetrader.model.baseline import (  # noqa: E402
    PricePoint,
    baseline_probability,
    ewma_sigma_per_sqrt_second,
)
from edgetrader.timeutil import parse_iso, to_iso, utc_now  # noqa: E402
from edgetrader.venue.bayse import BaysePublicClient  # noqa: E402

RECORDER_DB = Path("/workspace/edgetrader-data/bayse_btc15m.db")
POLL_SECONDS = 5.0
MIN_LEFT, MAX_LEFT = 120.0, 780.0
MAX_GAP_BPS = Decimal("20")
MIN_ASK, MAX_ASK = Decimal("0.05"), Decimal("0.90")
MAX_SPREAD = Decimal("0.10")
MIN_NET_EDGE = Decimal("0.01")
VOL_LOOKBACK_S = 1800
DEFAULT_FEE_RATE = Decimal("0.10")

_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{20,}")


def redact(text: str, token: str | None) -> str:
    if token:
        text = text.replace(token, "[REDACTED]")
    return _TOKEN_RE.sub("[REDACTED]", text)


def log(msg: str, token: str | None = None) -> None:
    stamp = datetime.now(UTC).astimezone().strftime("%H:%M:%S")
    print(f"{stamp} {redact(msg, token)}", flush=True)


class Telegram:
    def __init__(self, token: str | None, chat_id: str | None, dry_run: bool) -> None:
        self.token = token
        self.chat_id = chat_id
        self.dry_run = dry_run

    def send(self, text: str, pre: bool = True) -> bool:
        if self.dry_run:
            log("DRY RUN message:\n" + text)
            return True
        body = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        payload = {
            "chat_id": self.chat_id,
            "text": f"<pre>{body}</pre>" if pre else body,
            "parse_mode": "HTML",
        }
        try:
            r = httpx.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage", json=payload, timeout=20
            )
            ok = r.status_code == 200 and bool(r.json().get("ok"))
            log(f"telegram sendMessage HTTP {r.status_code} ok={ok}", self.token)
            return ok
        except Exception as exc:
            log(f"telegram send failed: {type(exc).__name__}: {exc}", self.token)
            return False


def preload(history: list[PricePoint]) -> int:
    if not RECORDER_DB.exists():
        return 0
    now = utc_now()
    cutoff = now - timedelta(seconds=VOL_LOOKBACK_S)
    try:
        conn = sqlite3.connect(RECORDER_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                "SELECT source, price, received_ts_utc FROM btc_ticks "
                "WHERE received_ts_utc >= ? AND received_ts_utc <= ? ORDER BY received_ts_utc",
                (to_iso(cutoff), to_iso(now)),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        log(f"preload skipped: {exc}")
        return 0
    latest: dict[str, float] = {}
    i = 0
    while i < len(rows):
        j = i
        while j < len(rows) and rows[j][2] == rows[i][2]:
            latest[str(rows[j][0])] = float(rows[j][1])
            j += 1
        history.append(PricePoint(parse_iso(rows[i][2]), sum(latest.values()) / len(latest)))
        i = j
    return len(history)


def close_of(end: datetime) -> datetime:
    return end + timedelta(milliseconds=1) if end.microsecond >= 999_000 else end


def cents(x: Decimal | None) -> str:
    if x is None:
        return "n/a"
    return f"{(x * 100):.1f}".rstrip("0").rstrip(".") + "¢"


def pct(x: Decimal | float | None, signed: bool = False) -> str:
    if x is None:
        return "n/a"
    v = float(x) * 100
    return f"{v:+.1f}%" if signed else f"{v:.1f}%"


def usd(x: object) -> str:
    return "n/a" if x is None else f"${float(x):,.2f}"


def card(n: int, total: int, c: dict[str, object]) -> str:
    left = int(float(c["left"]))  # type: ignore[arg-type]
    start = c["start"]
    assert isinstance(start, datetime)
    wat = start.astimezone(UTC) + timedelta(hours=1)
    return "\n".join(
        [
            f"🔵 MANUAL TEST CALL ({n}/{total})",
            f"BTC 15m · {wat:%H:%M} WAT · {left // 60:02d}m {left % 60:02d}s left",
            "",
            f"Side   {c['side']}",
            f"Ask    {cents(c['ask'])} + {cents(c['fee'])} fee",  # type: ignore[arg-type]
            f"Model  {pct(c['p_side'])}",  # type: ignore[arg-type]
            f"Edge   {pct(c['edge'], signed=True)} net after fee",  # type: ignore[arg-type]
            "",
            "──────────────────",
            f"Spot   {usd(c['spot'])}",
            f"Beat   {usd(c['beat'])}",
            f"Spread {cents(c['spread'])} · Gap {float(c['gap']):.1f} bps",  # type: ignore[arg-type]
            "",
            "Lowered hurdle (>1% net) ·",
            "Unproven model · Manual test only",
        ]
    )


def evaluate(
    market: object,
    books: dict[str, object],
    spot: float,
    gap: Decimal,
    sigma: float | None,
    now: datetime,
) -> tuple[dict[str, object] | None, str]:
    close = close_of(market.window_end)  # type: ignore[attr-defined]
    left = (close - now).total_seconds()
    if not (MIN_LEFT <= left <= MAX_LEFT):
        return None, f"time left {left:.0f}s outside 120-780s"
    if gap >= MAX_GAP_BPS:
        return None, f"feed gap {gap:.1f} bps"
    beat = market.price_to_beat  # type: ignore[attr-defined]
    est = baseline_probability(float(beat) if beat is not None else None, spot, left, sigma)
    if est.p_hat is None:
        return None, f"model unavailable ({est.reason})"
    fee_rate = market.fee_rate or DEFAULT_FEE_RATE  # type: ignore[attr-defined]
    best: dict[str, object] | None = None
    notes = []
    for side, oid in (("UP", market.up_outcome_id), ("DOWN", market.down_outcome_id)):  # type: ignore[attr-defined]
        book = books.get(oid or "")
        if book is None or book.best_ask is None:  # type: ignore[attr-defined]
            notes.append(f"{side}: no ask")
            continue
        ask = book.best_ask  # type: ignore[attr-defined]
        bid = book.best_bid  # type: ignore[attr-defined]
        spread = ask - bid if bid is not None else None
        p_side = Decimal(str(est.p_hat if side == "UP" else 1 - est.p_hat))
        fee = bayse_taker_fee(Decimal(1), ask, fee_rate)
        edge = p_side - ask - fee
        notes.append(f"{side}: ask {ask} edge {edge:+.3f}")
        if not (MIN_ASK <= ask <= MAX_ASK):
            continue
        if spread is None or spread > MAX_SPREAD:
            continue
        if edge <= MIN_NET_EDGE:
            continue
        if best is None or edge > best["edge"]:  # type: ignore[operator]
            best = {
                "side": side,
                "ask": ask,
                "fee": fee,
                "p_side": p_side,
                "edge": edge,
                "spread": spread,
                "left": left,
                "start": market.window_start,  # type: ignore[attr-defined]
                "spot": spot,
                "beat": beat,
                "gap": gap,
            }
    return best, "; ".join(notes)


def main() -> int:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip() or None
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip() or None
    dry_run = os.environ.get("MANUAL_TEST_DRY_RUN") == "1"
    max_calls = int(os.environ.get("MANUAL_TEST_MAX_CALLS", "5"))
    if not dry_run and (not token or not chat_id):
        log("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set (or MANUAL_TEST_DRY_RUN=1)")
        return 2
    tg = Telegram(token, chat_id, dry_run)
    history: list[PricePoint] = []
    loaded = preload(history)
    log(f"preloaded {loaded} BTC points (read-only)")

    tg.send(
        f"Kairos manual test watcher started (0/{max_calls} calls sent). Watching Bayse BTC 15m "
        "for net edge > +1.0% after fees (max 1 call per window). Will stop automatically "
        f"after {max_calls} calls.",
        pre=False,
    )

    client = BaysePublicClient()
    feeds = default_feeds()
    alerted: set[str] = set()
    sent = 0
    errors = 0
    try:
        while sent < max_calls:
            cycle_start = time.monotonic()
            try:
                now = utc_now()
                ticks = []
                for feed in feeds:
                    try:
                        ticks.append(feed.fetch())
                    except Exception as exc:
                        log(f"feed {feed.source if hasattr(feed, 'source') else '?'} error: {exc}")
                check = check_disagreement(ticks, MAX_GAP_BPS)
                if ticks:
                    spot = float(sum(t.price for t in ticks) / len(ticks))
                    history.append(PricePoint(now, spot))
                cutoff = now - timedelta(seconds=VOL_LOOKBACK_S)
                history[:] = [p for p in history if p.ts >= cutoff]
                markets = client.get_markets()
                active = [m for m in markets if m.window_start <= now < close_of(m.window_end)]
                if not ticks or check.disagreement or check.max_diff_bps is None:
                    log("skip: BTC feeds missing or disagreeing")
                elif not active:
                    log("skip: no active window market")
                else:
                    market = active[0]
                    if market.market_id in alerted:
                        log("skip: already called this window")
                    else:
                        books = {b.outcome_id: b for b in client.get_book(market.outcome_ids)}
                        sigma = ewma_sigma_per_sqrt_second(history)
                        best, note = evaluate(
                            market, books, spot, check.max_diff_bps, sigma, utc_now()
                        )
                        if best is None:
                            log(f"{market.slug}: no call ({note})")
                        else:
                            alerted.add(market.market_id)
                            sent += 1
                            log(f"{market.slug}: CALL {sent}/{max_calls} ({note})")
                            tg.send(card(sent, max_calls, best))
                errors = 0
            except Exception as exc:
                errors += 1
                log(f"cycle error ({errors}): {type(exc).__name__}: {exc}", token)
            if sent >= max_calls:
                break
            time.sleep(max(0.5, POLL_SECONDS - (time.monotonic() - cycle_start)))
    except KeyboardInterrupt:
        log("interrupted")
        return 0
    finally:
        client.close()
        for feed in feeds:
            feed.close()
    tg.send(f"Manual test complete ({sent}/{max_calls} calls sent). Script stopped.", pre=False)
    log(f"done: {sent}/{max_calls} calls sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
