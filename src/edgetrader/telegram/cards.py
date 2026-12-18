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


def _feeds_line(card: CardData) -> str:
    if card.feed_diff_bps is None and card.feeds_ok is None:
        feeds = f"Coinbase & Kraken {NA}"
    else:
        diff = NA if card.feed_diff_bps is None else f"{card.feed_diff_bps:.1f} bps"
        state = "" if card.feeds_ok is None or card.feeds_ok else " · stale/disagree"
        feeds = f"Coinbase & Kraken {diff}{state}"
    bayse = NA if card.bayse_ok is None else ("OK" if card.bayse_ok else "no book")
    return f"Feeds    {feeds} · Bayse {bayse}"


def format_card(card: CardData) -> str:
    side = card.side.upper() if card.side else None
    if card.action == "ENTER":
        head = f"🔵 ENTER {side or NA} · {money(card.stake)} @ {cents(card.ask)}  (PAPER)"
    else:
        reason = card.primary_reason or "NO REASON RECORDED"
        head = f"⚪ PASS · {reason}  (PAPER)"

    model = pct(card.p_side)
    detail = f"(Model {model} vs Ask {cents(card.ask)} + {cents(card.fee_per_share)} fee)"
    if card.edge is None:
        edge = f"Edge     {NA}"
        if card.p_side is not None or card.ask is not None:
            edge += f" {detail}"
    else:
        edge = f"Edge     {pct(card.edge, signed=True)} net {detail}"

    levels = (
        f"Levels   Beat {money(card.price_to_beat)} · Spot {money(card.spot)} · "
        f"Spread {cents(card.spread)}"
    )
    exposure = (
        f"Exposure {pct(card.exposure_fraction, 2)} / {pct(card.exposure_cap)} cap · "
        f"Day {money(card.day_pnl, signed=True)}"
    )
    return "\n".join(
        [
            head,
            f"KAIROS · BTC 15m · {time_left(card.seconds_to_expiry)}",
            "",
            edge,
            levels,
            "",
            DIVIDER,
            exposure,
            _feeds_line(card),
        ]
    )


def pre(text: str) -> str:
    """Wrap in a code block so Telegram shows the columns in monospace."""
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"<pre>{escaped}</pre>"


def kill_alert(tripped: bool, reason: str | None, at: str | None, source: str | None) -> str:
    if tripped:
        return "\n".join(
            [
                "🔴 KILL SWITCH TRIPPED  (PAPER)",
                DIVIDER,
                f"Reason   {reason or NA}",
                f"Source   {source or NA}",
                f"At       {fmt_ts(at)}",
                "New paper orders are blocked; open paper orders are cancelled "
                "on the runner's next cycle.",
            ]
        )
    return "🟢 KILL SWITCH CLEAR  (PAPER)\nNew paper orders are allowed again."


def fmt_ts(value: str | None) -> str:
    if not value:
        return NA
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return value
