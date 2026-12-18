"""Visual PNG receipt cards for the Kairos live auto-trader.

Design follows the Bayse receipt screenshots (white ticket, coloured header,
pill badge, dashed divider, key/value rows, scalloped bottom edge) but is
branded KAIROS. Every renderer returns PNG ``bytes``. Missing values are drawn
as ``n/a``; nothing is invented. No secrets are ever drawn.
"""

from __future__ import annotations

import contextlib
import io
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH = 900
MARGIN = 36
NA = "n/a"

NAVY = (23, 52, 120)
BLUE = (37, 84, 199)
INK = (22, 27, 38)
MUTED = (120, 130, 148)
LINE = (222, 226, 234)
BG = (236, 239, 244)
WHITE = (255, 255, 255)
GREEN = (34, 160, 90)
GREEN_BG = (226, 246, 234)
RED = (214, 69, 65)
RED_BG = (252, 231, 230)
AMBER = (176, 118, 16)
AMBER_BG = (253, 241, 214)
SLATE = (80, 92, 112)
SLATE_BG = (232, 236, 242)
BLUE_BG = (228, 236, 252)

FONT_DIRS = [
    Path("/usr/share/fonts/truetype/sand-box/google/Inter"),
    Path("/usr/share/fonts/truetype/sand-box/google/Noto Sans"),
    Path("/usr/share/fonts/truetype/dejavu"),
]
FONT_FILES = {
    "regular": [
        "Inter-VariableFont_opsz,wght.ttf",
        "NotoSans-VariableFont_wdth,wght.ttf",
        "DejaVuSans.ttf",
    ],
    "bold": [
        "Inter-VariableFont_opsz,wght.ttf",
        "NotoSans-VariableFont_wdth,wght.ttf",
        "DejaVuSans-Bold.ttf",
    ],
}


def _font(weight: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for directory in FONT_DIRS:
        for name in FONT_FILES[weight]:
            path = directory / name
            if not path.exists():
                continue
            try:
                font = ImageFont.truetype(str(path), size)
            except OSError:
                continue
            if "Variable" in name:
                with contextlib.suppress(OSError, ValueError):
                    font.set_variation_by_name("Bold" if weight == "bold" else "Regular")
            return font
    return ImageFont.load_default()


def _dec(v: object) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def ngn(v: object, signed: bool = False) -> str:
    d = _dec(v)
    if d is None:
        return NA
    if signed:
        return f"{'+' if d >= 0 else '-'}₦{abs(d):,.2f}"
    return f"₦{d:,.2f}"


def ngn_price(prob: object) -> str:
    """A 0-1 share price shown in naira (a winning share pays ₦100)."""
    d = _dec(prob)
    if d is None:
        return NA
    v = d * 100
    text = f"{v:.1f}".rstrip("0").rstrip(".")
    return f"₦{text}"


def pct(v: object, signed: bool = False) -> str:
    d = _dec(v)
    if d is None:
        return NA
    x = d * 100
    return f"{x:+.1f}%" if signed else f"{x:.1f}%"


def wat(ts: object = None) -> str:
    if isinstance(ts, datetime):
        dt = ts
    elif isinstance(ts, str) and ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return ts
    else:
        dt = datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt.astimezone(UTC) + timedelta(hours=1)).strftime("%b %d, %I:%M%p") + " WAT"


def short_id(value: object) -> str:
    s = str(value or "")
    return s[:8] if s else NA


@dataclass
class Row:
    label: str
    value: str
    color: tuple[int, int, int] = INK
    bold: bool = True


class Card:
    def __init__(self, height: int = 1800) -> None:
        self.img = Image.new("RGB", (WIDTH, height), BG)
        self.d = ImageDraw.Draw(self.img)

    def text(
        self,
        xy: tuple[float, float],
        s: str,
        size: int,
        fill: tuple[int, int, int] = INK,
        weight: str = "regular",
        anchor: str = "la",
    ) -> None:
        self.d.text(xy, s, font=_font(weight, size), fill=fill, anchor=anchor)

    def width_of(self, s: str, size: int, weight: str = "regular") -> float:
        return float(self.d.textlength(s, font=_font(weight, size)))


def _pill(
    card: Card, x: int, y: int, label: str, fg: tuple[int, int, int], bg: tuple[int, int, int]
) -> None:
    size = 28
    w = card.width_of(label, size, "bold")
    h = 50
    card.d.rounded_rectangle((x, y, x + w + 44, y + h), radius=12, fill=bg)
    card.text((x + 22, y + h / 2), label, size, fg, "bold", anchor="lm")


def _dashed(card: Card, x0: int, x1: int, y: int) -> None:
    x = x0
    while x < x1:
        card.d.line((x, y, min(x + 16, x1), y), fill=(196, 202, 214), width=3)
        x += 28


def _finish(card: Card, bottom: int) -> bytes:
    """Crop to content, draw the scalloped receipt edge, return PNG bytes."""
    scallop = 22
    height = bottom + 24 + scallop
    img = card.img.crop((0, 0, WIDTH, height))
    d = ImageDraw.Draw(img)
    y = height - scallop
    d.rectangle((MARGIN, y - 4, WIDTH - MARGIN, y), fill=WHITE)
    x = MARGIN
    r = 15
    while x < WIDTH - MARGIN:
        d.ellipse((x, y - r, x + 2 * r, y + r), fill=BG)
        x += 2 * r + 6
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _ticket_base(card: Card) -> None:
    card.d.rounded_rectangle((MARGIN, 30, WIDTH - MARGIN, 1800), radius=34, fill=WHITE)


def _header(card: Card, right: str) -> None:
    card.d.rounded_rectangle((MARGIN, 30, WIDTH - MARGIN, 170), radius=34, fill=NAVY)
    card.d.rectangle((MARGIN, 120, WIDTH - MARGIN, 170), fill=NAVY)
    card.text((MARGIN + 44, 100), "kairos", 54, WHITE, "bold", anchor="lm")
    card.text((WIDTH - MARGIN - 44, 100), right, 30, (206, 218, 245), "regular", anchor="rm")


def _rows_box(card: Card, top: int, rows: Sequence[Row], boxed: bool) -> int:
    x0, x1 = MARGIN + 44, WIDTH - MARGIN - 44
    row_h = 74
    pad = 22 if boxed else 0
    box_bottom = top + pad * 2 + row_h * len(rows)
    if boxed:
        card.d.rounded_rectangle((x0, top, x1, box_bottom), radius=22, outline=LINE, width=3)
    y = top + pad
    inset = 34 if boxed else 0
    for i, row in enumerate(rows):
        cy = y + row_h / 2
        weight = "bold" if row.bold else "regular"
        label_size, value_size = 30, 32
        avail = (x1 - inset) - (x0 + inset) - 24  # keep a gap between label and value
        while (
            label_size > 20
            and card.width_of(row.label, label_size) + card.width_of(row.value, value_size, weight)
            > avail
        ):
            label_size -= 1
            value_size -= 1
        card.text((x0 + inset, cy), row.label, label_size, MUTED, "regular", anchor="lm")
        card.text(
            (x1 - inset, cy),
            row.value,
            value_size,
            row.color,
            weight,
            anchor="rm",
        )
        if i < len(rows) - 1:
            card.d.line(
                (x0 + inset, y + row_h, x1 - inset, y + row_h), fill=(238, 240, 245), width=2
            )
        y += row_h
    return int(box_bottom)


def _footer(card: Card, y: int, note: str = "KAIROS · Automated · Real money") -> int:
    card.text((WIDTH / 2, y + 34), note, 26, MUTED, "regular", anchor="mm")
    return y + 60


def _shares_txt(sh: Decimal | None) -> str:
    if sh is None:
        return NA
    return f"{sh:.2f}".rstrip("0").rstrip(".")


def buy_receipt(
    *,
    side: str,
    limit_price: object,
    stake_ngn: object,
    model_p: object,
    edge: object,
    order_id: object,
    status: object = None,
    shares: object = None,
    dry_run: bool = False,
    created: object = None,
) -> bytes:
    card = Card()
    _ticket_base(card)
    _header(card, "Dry Run" if dry_run else "Automated Trade")
    y = 210
    card.text((MARGIN + 44, y), "Bitcoin Up or Down - 15 minutes?", 40, INK, "bold")
    y += 66
    up = str(side).upper() == "UP"
    label = "Buy Order Completed!" if str(status) == "filled" else "Buy Order Placed"
    if dry_run:
        label = "Dry Run · Would Buy"
    card.text((MARGIN + 44, y), label, 32, MUTED, "regular")
    y += 52
    _pill(
        card,
        MARGIN + 44,
        y,
        "Up" if up else "Down",
        GREEN if up else RED,
        GREEN_BG if up else RED_BG,
    )
    y += 80
    _dashed(card, MARGIN + 44, WIDTH - MARGIN - 44, y)
    y += 26

    lim = _dec(limit_price)
    stake = _dec(stake_ngn)
    sh = _dec(shares)
    if sh is None and lim and stake and lim > 0:
        sh = stake / (lim * 100)  # estimate at the limit price, before fees
    payout = sh * 100 if sh is not None else None
    gain = (payout / stake - 1) if payout is not None and stake else None
    rows = [
        Row("You Bought", f"{_shares_txt(sh)} Shares @ {ngn_price(lim)} Limit"),
        Row("Investment", ngn(stake)),
        Row(
            "Payout if Correct",
            NA if payout is None else f"{ngn(payout)} ({pct(gain, signed=True)})",
            GREEN,
        ),
        Row("Model / Net Edge", f"{pct(model_p)} ({pct(edge, signed=True)})"),
        Row("Status", str(status or NA)),
        Row("Time", wat(created)),
        Row("Order ID", short_id(order_id)),
    ]
    y = _rows_box(card, y, rows, boxed=False)
    y = _footer(card, y + 6)
    return _finish(card, y)


def settlement_receipt(
    *,
    side: str,
    won: bool,
    avg_price: object,
    shares: object,
    cost_ngn: object,
    payout_ngn: object,
    pnl_ngn: object,
    event_outcome: object,
    order_id: object,
    settled_at: object = None,
) -> bytes:
    card = Card()
    _ticket_base(card)
    y = 80
    card.text((MARGIN + 44, y), "Bitcoin Up or Down - 15 minutes?", 40, INK, "bold")
    y += 64
    _pill(
        card,
        MARGIN + 44,
        y,
        "Won" if won else "Lost",
        GREEN if won else RED,
        GREEN_BG if won else RED_BG,
    )
    y += 80
    pnl = _dec(pnl_ngn)
    rows = [
        Row("Order", "Payout"),
        Row("You Picked", str(side).capitalize() if side else NA),
        Row("Average Price", ngn_price(avg_price)),
        Row("Settlement Price", "₦100" if won else "₦0"),
        Row("Number of Shares", _shares_txt(_dec(shares))),
        Row("Cost", ngn(cost_ngn)),
        Row("Event Outcome", str(event_outcome) if event_outcome else NA),
        Row("Payout", ngn(payout_ngn), GREEN if won else INK),
        Row("Net P&L", ngn(pnl, signed=True), GREEN if pnl is not None and pnl >= 0 else RED),
        Row("Payout Date", wat(settled_at)),
        Row("Order ID", short_id(order_id)),
    ]
    y = _rows_box(card, y, rows, boxed=True)
    y = _footer(card, y + 10)
    return _finish(card, y)


def action_receipt(
    *,
    title: str,
    badge: str,
    tone: str,
    rows: Sequence[tuple[str, str]],
    timestamp: object = None,
) -> bytes:
    tones = {
        "green": (GREEN, GREEN_BG),
        "red": (RED, RED_BG),
        "amber": (AMBER, AMBER_BG),
        "slate": (SLATE, SLATE_BG),
        "blue": (BLUE, BLUE_BG),
    }
    fg, bg = tones.get(tone, tones["slate"])
    card = Card()
    _ticket_base(card)
    _header(card, "Live Auto-Trader")
    y = 210
    card.text((MARGIN + 44, y), title, 40, INK, "bold")
    y += 66
    _pill(card, MARGIN + 44, y, badge, fg, bg)
    y += 80
    full = [*rows, ("Time", wat(timestamp))]
    y = _rows_box(card, y, [Row(a, b) for a, b in full], boxed=True)
    y = _footer(card, y + 10)
    return _finish(card, y)
