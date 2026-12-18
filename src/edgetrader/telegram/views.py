"""Read recorded state and build Telegram message texts (M7).

Read paths open SQLite with ``mode=ro``. Only `/kill` and `/unkill confirm`
write, and they write only the M5 kill-switch state.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from edgetrader.risk.limits import HARD_MAX_TOTAL_EXPOSURE_FRACTION
from edgetrader.telegram.cards import DIVIDER, NA, CardData, format_card, money

DEFAULT_BANKROLL = Decimal("1000")


def open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _age(ts: str | None, now: datetime) -> str:
    dt = _parse(ts)
    if dt is None:
        return NA
    secs = int((now - dt).total_seconds())
    if secs < 0:
        secs = 0
    if secs < 120:
        return f"{secs}s ago"
    if secs < 7200:
        return f"{secs // 60}m ago"
    return f"{secs // 3600}h ago"


def _latest_ticks(conn: sqlite3.Connection, at_or_before: str | None) -> dict[str, Decimal]:
    if "btc_ticks" not in _tables(conn):
        return {}
    out: dict[str, Decimal] = {}
    for source in ("coinbase", "kraken"):
        if at_or_before:
            row = conn.execute(
                "SELECT price FROM btc_ticks WHERE lower(source)=? AND received_ts_utc<=? "
                "ORDER BY received_ts_utc DESC LIMIT 1",
                (source, at_or_before),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT price FROM btc_ticks WHERE lower(source)=? "
                "ORDER BY received_ts_utc DESC LIMIT 1",
                (source,),
            ).fetchone()
        if row is not None:
            d = _dec(row[0])
            if d is not None:
                out[source] = d
    return out


def _diff_bps(ticks: dict[str, Decimal]) -> Decimal | None:
    if len(ticks) < 2:
        return None
    vals = list(ticks.values())
    mid = Decimal(sum(vals)) / len(vals)
    if mid <= 0:
        return None
    return (max(vals) - min(vals)) / mid * Decimal(10000)


def _has_settled(conn: sqlite3.Connection) -> bool:
    if "positions" not in _tables(conn):
        return False
    cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)")}
    return {"settled", "cost", "payout"} <= cols


def _open_positions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    if "positions" not in _tables(conn):
        return []
    if not _has_settled(conn):
        return list(
            conn.execute(
                "SELECT * FROM positions WHERE CAST(size AS REAL) > 0 ORDER BY updated_ts_utc"
            )
        )
    return list(
        conn.execute(
            "SELECT * FROM positions WHERE settled = 0 AND CAST(size AS REAL) > 0 "
            "ORDER BY updated_ts_utc"
        )
    )


def _exposure_cost(rows: list[sqlite3.Row]) -> Decimal:
    total = Decimal(0)
    for r in rows:
        cost = _dec(r["cost"]) if "cost" in tuple(r.keys()) else None
        if cost is None:
            size = _dec(r["size"]) or Decimal(0)
            price = _dec(r["avg_price"]) or Decimal(0)
            cost = size * price
        total += cost
    return total


def _day_pnl(conn: sqlite3.Connection, now: datetime) -> Decimal | None:
    if not _has_settled(conn):
        return None
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    total = Decimal(0)
    for r in conn.execute("SELECT * FROM positions WHERE settled = 1"):
        when = _parse(r["updated_ts_utc"])
        if when is None or when < start or when > now + timedelta(seconds=1):
            continue
        cost = _dec(r["cost"])
        payout = _dec(r["payout"])
        if cost is None or payout is None:
            continue
        total += payout - cost
    return total


def _bankroll(conn: sqlite3.Connection) -> Decimal:
    """Starting bankroll from the latest decision inputs, else the default."""
    if "decisions" in _tables(conn):
        row = conn.execute("SELECT inputs_json FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
        if row is not None and row[0]:
            try:
                b = _dec(json.loads(row[0]).get("bankroll"))
                if b is not None and b > 0:
                    return b
            except (ValueError, AttributeError):
                pass
    return DEFAULT_BANKROLL


def _kill_state(
    conn: sqlite3.Connection, flag_path: Path
) -> tuple[bool, str | None, str | None, str | None]:
    file_on = flag_path.exists()
    db_on = False
    reason = at = None
    if "kill_switch" in _tables(conn):
        row = conn.execute(
            "SELECT tripped, reason, tripped_at_utc FROM kill_switch WHERE id = 1"
        ).fetchone()
        if row is not None and row[0]:
            db_on = True
            reason = row[1]
            at = row[2]
    if not file_on and not db_on:
        return False, None, None, None
    source = "file+db" if file_on and db_on else ("file" if file_on else "db")
    if file_on and reason is None:
        reason = f"kill switch file present: {flag_path}"
    return True, source, reason, at


def latest_card(
    conn: sqlite3.Connection, flag_path: Path, decision_id: int | None = None
) -> str | None:
    tables = _tables(conn)
    if "decisions" not in tables:
        return None
    if decision_id is None:
        row = conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
    else:
        row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
    if row is None:
        return None
    try:
        inputs: dict[str, Any] = json.loads(row["inputs_json"] or "{}")
    except ValueError:
        inputs = {}
    try:
        reasons = tuple(json.loads(row["reason_codes"] or "[]"))
    except ValueError:
        reasons = ()
    side = row["side"]
    p_up = _dec(row["p_hat"])
    p_side = None
    if p_up is not None and side:
        p_side = p_up if str(side).lower() == "up" else Decimal(1) - p_up
    ask = _dec(row["ask"])
    fee = _dec(row["fee"])
    edge = None
    key = f"{str(side).lower()}_edge" if side else None
    if key and inputs.get(key) is not None:
        edge = _dec(inputs[key])
    elif p_side is not None and ask is not None and fee is not None:
        edge = p_side - (ask + fee)

    bid = None
    if side:
        bid = _dec(inputs.get(f"{str(side).lower()}_bid"))
    spread = ask - bid if ask is not None and bid is not None else None

    market = None
    if "markets" in tables:
        market = conn.execute(
            "SELECT price_to_beat FROM markets WHERE market_id=?", (row["market_id"],)
        ).fetchone()
    model = inputs.get("model") or {}
    beat = _dec(model.get("S0")) or (_dec(market[0]) if market else None)
    spot = _dec(model.get("S_t"))

    decided = row["decided_ts_utc"]
    ticks = _latest_ticks(conn, decided)
    feed = inputs.get("feed") or {}
    feeds_ok = None
    if feed:
        feeds_ok = bool(feed.get("fresh")) and not bool(feed.get("disagreement"))
    bayse_ok = None
    if side:
        bayse_ok = ask is not None
    elif inputs.get("up_ask") is not None or inputs.get("down_ask") is not None:
        bayse_ok = True
    elif "up_ask" in inputs:
        bayse_ok = False

    decided_dt = _parse(decided) or datetime.now(UTC)
    bankroll = _dec(inputs.get("bankroll")) or _bankroll(conn)
    total_exp = _dec(inputs.get("total_exposure"))
    exposure_fraction = total_exp / bankroll if total_exp is not None and bankroll > 0 else None
    action = str(row["action"]).upper()
    stake = _dec(row["size"]) if action == "ENTER" else None
    card = CardData(
        action=action,
        side=str(side) if side else None,
        stake=stake,
        ask=ask,
        fee_per_share=fee,
        p_side=p_side,
        edge=edge,
        seconds_to_expiry=inputs.get("seconds_to_expiry"),
        price_to_beat=beat,
        spot=spot,
        spread=spread,
        primary_reason=reasons[0] if reasons else None,
        exposure_fraction=exposure_fraction,
        exposure_cap=HARD_MAX_TOTAL_EXPOSURE_FRACTION,
        day_pnl=_day_pnl(conn, decided_dt),
        feed_diff_bps=_diff_bps(ticks),
        feeds_ok=feeds_ok,
        bayse_ok=bayse_ok,
        reasons=reasons,
    )
    text = format_card(card)
    extra = []
    if len(reasons) > 1:
        extra.append("Also")
        extra.extend(f" · {r}" for r in reasons[1:])
    dt = _parse(decided)
    stamp = dt.strftime("%m-%d %H:%M UTC") if dt else NA
    extra.append(f"At     {stamp} · #{row['id']}")
    return text + "\n" + "\n".join(extra)


def status_text(
    conn: sqlite3.Connection, db_path: Path, flag_path: Path, now: datetime | None = None
) -> str:
    now = now or datetime.now(UTC)
    tables = _tables(conn)

    def count(t: str) -> int:
        return int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) if t in tables else 0

    def newest(t: str, col: str) -> str | None:
        if t not in tables:
            return None
        r = conn.execute(f"SELECT MAX({col}) FROM {t}").fetchone()
        return r[0] if r else None

    bankroll = _bankroll(conn)
    positions = _open_positions(conn)
    exposure = _exposure_cost(positions)
    realized = Decimal(0)
    if _has_settled(conn):
        for r in conn.execute("SELECT cost, payout FROM positions WHERE settled = 1"):
            c, p = _dec(r[0]), _dec(r[1])
            if c is not None and p is not None:
                realized += p - c
    tripped, source, reason, at = _kill_state(conn, flag_path)
    kill = "TRIPPED" if tripped else "clear"
    if tripped:
        kill += f" ({source}: {reason or NA})"
    ticks = _latest_ticks(conn, None)
    diff = _diff_bps(ticks)
    books_age = _age(newest("book_snapshots", "received_ts_utc"), now)
    tick_age = _age(newest("btc_ticks", "received_ts_utc"), now)
    dec_age = _age(newest("decisions", "decided_ts_utc"), now)
    lines = [
        "KAIROS · STATUS (PAPER)",
        DIVIDER,
        f"DB     {db_path.name}",
        f"Mkts   {count('markets')} · outcomes {count('outcomes')}",
        f"Books  {count('book_snapshots')} · last {books_age}",
        f"Ticks  {count('btc_ticks')} · last {tick_age}",
    ]
    if diff is not None:
        lines.append(f"       CB/KR gap {diff:.1f} bps")
    lines += [
        f"Decis  {count('decisions')} · last {dec_age}",
        f"Orders {count('orders')} · fills {count('fills')}",
        DIVIDER,
        f"Bank   {money(bankroll + realized)}",
        f"Start  {money(bankroll)} · real {money(realized, signed=True)}",
        f"Day    {money(_day_pnl(conn, now), signed=True)}",
        f"Open   {len(positions)} pos · {money(exposure)}",
        f"Cap    {HARD_MAX_TOTAL_EXPOSURE_FRACTION * 100:.0f}% total exposure",
        f"Kill   {kill}",
        "Mode   paper only · live disabled",
    ]
    return "\n".join(lines)


def positions_text(conn: sqlite3.Connection) -> str:
    rows = _open_positions(conn)
    lines = ["KAIROS · OPEN POSITIONS (PAPER)", DIVIDER]
    if not rows:
        lines.append("No open paper positions.")
        return "\n".join(lines)
    tables = _tables(conn)
    for r in rows:
        label = NA
        if "markets" in tables:
            m = conn.execute(
                "SELECT up_outcome_id, slug FROM markets WHERE market_id=?", (r["market_id"],)
            ).fetchone()
            if m is not None:
                label = "UP" if m[0] == r["outcome_id"] else "DOWN"
        cost = _dec(r["cost"]) if "cost" in tuple(r.keys()) else None
        lines.append(f"{label:<4} {float(_dec(r['size']) or 0):.2f} sh @ {money(r['avg_price'])}")
        lines.append(f"     cost {money(cost)} · {r['market_id'][:8]}")
    lines.append(DIVIDER)
    lines.append(f"Total cost {money(_exposure_cost(rows))}")
    return "\n".join(lines)
