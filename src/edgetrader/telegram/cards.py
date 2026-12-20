"""Option 3 (Signal-First Minimalist, blue accent) status cards and ops messages.

Every value comes from recorded data. A missing value renders as ``n/a`` and is
never invented. The ENTER and PASS cards share the same fixed line structure so
the layout never jumps.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

DIVIDER = "──────────────────"
NA = "n/a"


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def money(value: object, signed: bool = False) -> str:
    d = _dec(value)
    if d is None:
        return NA
    if signed:
        sign = "+" if d >= 0 else "-"
        return f"{sign}${abs(d):,.2f}"
    return f"${d:,.2f}"


def cents(value: object) -> str:
    d = _dec(value)
    if d is None:
        return NA
    c = d * 100
    text = f"{c:.1f}".rstrip("0").rstrip(".")
    return f"{text}¢"


def pct(value: object, digits: int = 1, signed: bool = False) -> str:
    d = _dec(value)
    if d is None:
        return NA
    v = d * 100
    return f"{v:+.{digits}f}%" if signed else f"{v:.{digits}f}%"


def time_left(seconds: object) -> str:
    d = _dec(seconds)
    if d is None:
        return f"{NA} left"
    total = max(0, int(d))
    return f"{total // 60:02d}m {total % 60:02d}s left"


@dataclass
class CardData:
    action: str  # ENTER or PASS
    side: str | None  # Up / Down / None
    stake: Decimal | None
    ask: Decimal | None
    fee_per_share: Decimal | None
    p_side: Decimal | None  # model probability of the shown side
    edge: Decimal | None  # p_side - (ask + fee)
    seconds_to_expiry: float | None
    price_to_beat: Decimal | None
    spot: Decimal | None
    spread: Decimal | None
    primary_reason: str | None
    exposure_fraction: Decimal | None
    exposure_cap: Decimal | None
    day_pnl: Decimal | None
    feed_diff_bps: Decimal | None
    feeds_ok: bool | None
    bayse_ok: bool | None
    reasons: tuple[str, ...] = ()


MOBILE_WIDTH = 36


def _feeds_lines(card: CardData) -> list[str]:
    if card.feed_diff_bps is None and card.feeds_ok is None:
        line = f"Feeds  CB/KR {NA}"
    else:
        diff = NA if card.feed_diff_bps is None else f"{card.feed_diff_bps:.1f} bps"
        line = f"Feeds  CB/KR {diff}"
    bayse = NA if card.bayse_ok is None else ("OK" if card.bayse_ok else "no book")
    line += f" · Bayse {bayse}"
    if card.feeds_ok is False:
        return [line, "       feeds stale/disagree"]
    return [line]


def format_card(card: CardData) -> str:
    """Option 3 card, compacted so every line fits a phone screen (<=36 chars)."""
    side = card.side.upper() if card.side else None
    if card.action == "ENTER":
        head = f"🔵 ENTER {side or NA} · {money(card.stake)} @ {cents(card.ask)} (PAPER)"
    else:
        reason = card.primary_reason or "NO REASON"
        head = f"⚪ PASS · {reason} (PAPER)"
        if len(head) > MOBILE_WIDTH + 1:
            head = f"⚪ PASS · {reason}"

    if card.edge is None:
        edge = f"Edge   {NA}"
    else:
        edge = f"Edge   {pct(card.edge, signed=True)} net (Mod {pct(card.p_side)})"
    cost = f"Cost   Ask {cents(card.ask)} + {cents(card.fee_per_share)} fee"
    beat = f"Beat   {money(card.price_to_beat)}"
    spot = f"Spot   {money(card.spot)} · Spr {cents(card.spread)}"
    risk = (
        f"Risk   {pct(card.exposure_fraction, 2)} / {pct(card.exposure_cap, 0)} · "
        f"Day {money(card.day_pnl, signed=True)}"
    )
    return "\n".join(
        [
            head,
            f"KAIROS · BTC 15m · {time_left(card.seconds_to_expiry)}",
            "",
            edge,
            cost,
            beat,
            spot,
            "",
            DIVIDER,
            risk,
            *_feeds_lines(card),
        ]
    )


def settlement_card(
    *,
    side: str | None,
    pnl: object,
    payout: object,
    cost: object,
    shares: object = None,
    bankroll: object = None,
    day_pnl: object = None,
    settled_at: str | None = None,
) -> str:
    """Settlement card for a newly settled paper position."""
    p = _dec(pnl)
    if p is None:
        head = f"⚪ SETTLED · {NA} (PAPER)"
    elif p >= 0:
        head = f"🟢 SETTLED WIN · {money(p, signed=True)} (PAPER)"
    else:
        head = f"🔴 SETTLED LOSS · {money(p, signed=True)} (PAPER)"
    sh = _dec(shares)
    label = side.upper() if side else NA
    lines = [
        head,
        f"KAIROS · BTC 15m · {label}",
        "",
        f"Payout {money(payout)}",
        f"Cost   {money(cost)}" + (f" · {sh:.2f} sh" if sh is not None else ""),
        f"P&L    {money(p, signed=True)}",
        "",
        DIVIDER,
        f"Bank   {money(bankroll)} · Day {money(day_pnl, signed=True)}",
    ]
    if settled_at:
        lines.append(f"At     {fmt_ts(settled_at)}")
    return "\n".join(lines)


def pre(text: str) -> str:
    """Wrap in a code block so Telegram shows the columns in monospace."""
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"<pre>{escaped}</pre>"


def kill_alert(tripped: bool, reason: str | None, at: str | None, source: str | None) -> str:
    if tripped:
        lines = [
            "🔴 KILL SWITCH TRIPPED (PAPER)",
            DIVIDER,
            f"Reason {reason or NA}",
            f"Source {source or NA}",
            f"At     {fmt_ts(at)}",
            "New paper orders blocked;",
            "open paper orders cancelled",
            "on the runner's next cycle.",
        ]
        return "\n".join(lines)
    return "🟢 KILL SWITCH CLEAR (PAPER)\nNew paper orders allowed again."


def fmt_ts(value: str | None) -> str:
    if not value:
        return NA
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return value
