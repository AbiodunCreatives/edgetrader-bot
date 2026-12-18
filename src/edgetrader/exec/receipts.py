"""Visual PNG receipt cards for the Kairos live auto-trader.

Block-minimal design matching the Kairos 15m Chart Mini App: pure white canvas,
stark black ink, sharp 0px square corners, 3px black rules, a solid inverted
black hero block and a 3px-bordered key/value table. Emerald and crimson are
used only for direction and outcome (Up/Won/Armed/Step-Up, Down/Lost/Kill).
Every renderer returns PNG ``bytes``. Missing values are drawn as `n/a`;
nothing is invented. No secrets are ever drawn.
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
MARGIN = 40
NA = "n/a"

WHITE = (255, 255, 255)
INK = (10, 10, 10)
MUTED = (82, 82, 82)
HAIRLINE = (229, 229, 229)
GREEN = (10, 123, 62)
RED = (200, 30, 30)
ON_BLACK_MUTED = (190, 190, 190)
ON_BLACK_LINE = (70, 70, 70)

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


def clean(s: object) -> str:
    """Card text never contains middots: replace them with a comma separator."""
    text = str(s)
    return text.replace(" · ", ", ").replace("·", ",")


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
    def __init__(self, height: int = 2200) -> None:
        self.img = Image.new("RGB", (WIDTH, height), WHITE)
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
        self.d.text(xy, clean(s), font=_font(weight, size), fill=fill, anchor=anchor)

    def width_of(self, s: str, size: int, weight: str = "regular") -> float:
        return float(self.d.textlength(clean(s), font=_font(weight, size)))

    def fit(self, s: str, size: int, weight: str, max_w: float, min_size: int = 20) -> int:
        while size > min_size and self.width_of(s, size, weight) > max_w:
            size -= 1
        return size


def _top_bar(card: Card, tag: str) -> int:
    """White top bar: bold KAIROS left, square uppercase tag right, 3px bottom rule."""
    y = 78
    card.text((MARGIN, y), "KAIROS", 46, INK, "bold", anchor="lm")
    tag = clean(tag).upper()
    size = 24
    tw = card.width_of(tag, size, "bold")
    x1 = WIDTH - MARGIN
    x0 = x1 - tw - 36
    card.d.rectangle((x0, y - 26, x1, y + 26), outline=INK, width=3)
    card.text(((x0 + x1) / 2, y), tag, size, INK, "bold", anchor="mm")
    card.d.rectangle((MARGIN, 140, WIDTH - MARGIN, 143), fill=INK)
    return 143


def _hero(
    card: Card,
    top: int,
    label: str,
    headline: str,
    sub: str,
    accent: tuple[int, int, int] | None = None,
) -> int:
    """Solid inverted black block: small label, big headline, white sub-rule, metric."""
    x0, x1 = MARGIN, WIDTH - MARGIN
    h = 300
    card.d.rectangle((x0, top, x1, top + h), fill=INK)
    pad = 36
    card.text((x0 + pad, top + 52), label, 28, ON_BLACK_MUTED, "regular", anchor="lm")
    hsize = card.fit(headline, 76, "bold", x1 - x0 - 2 * pad, 36)
    card.text((x0 + pad, top + 132), headline, hsize, WHITE, "bold", anchor="lm")
    if accent is not None:
        # small square direction marker beside the label, the only colour on black
        lw = card.width_of(label, 28)
        card.d.rectangle((x0 + pad + lw + 18, top + 42, x0 + pad + lw + 38, top + 62), fill=accent)
    card.d.rectangle((x0 + pad, top + 196, x1 - pad, top + 198), fill=WHITE)
    ssize = card.fit(sub, 32, "bold", x1 - x0 - 2 * pad, 20)
    card.text((x0 + pad, top + 246), sub, ssize, WHITE, "bold", anchor="lm")
    return top + h


def _table(card: Card, top: int, rows: Sequence[Row]) -> int:
    x0, x1 = MARGIN, WIDTH - MARGIN
    row_h = 76
    bottom = top + row_h * len(rows)
    pad = 32
    for i, row in enumerate(rows):
        ry = top + i * row_h
        cy = ry + row_h / 2
        weight = "bold" if row.bold else "regular"
        label_size, value_size = 30, 32
        avail = (x1 - pad) - (x0 + pad) - 28
        while (
            label_size > 18
            and card.width_of(row.label, label_size) + card.width_of(row.value, value_size, weight)
            > avail
        ):
            label_size -= 1
            value_size -= 1
        card.text((x0 + pad, cy), row.label, label_size, MUTED, "regular", anchor="lm")
        card.text((x1 - pad, cy), row.value, value_size, row.color, weight, anchor="rm")
        if i < len(rows) - 1:
            card.d.line((x0 + 3, ry + row_h, x1 - 3, ry + row_h), fill=HAIRLINE, width=1)
    card.d.rectangle((x0, top, x1, bottom), outline=INK, width=3)
    return bottom


def _footer(card: Card, y: int, stamp: str) -> int:
    fy = y + 46
    card.text((MARGIN, fy), "KAIROS LIVE AUTO", 24, MUTED, "bold", anchor="lm")
    card.text((WIDTH - MARGIN, fy), stamp, 24, MUTED, "regular", anchor="rm")
    return fy + 40


def _finish(card: Card, bottom: int) -> bytes:
    img = card.img.crop((0, 0, WIDTH, bottom))
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _shares_txt(sh: Decimal | None) -> str:
    if sh is None:
        return NA
    return f"{sh:.2f}".rstrip("0").rstrip(".")


def _side_color(side: object) -> tuple[int, int, int]:
    return GREEN if str(side).upper() == "UP" else RED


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
    up = str(side).upper() == "UP"
    side_txt = "Up" if up else "Down"
    y = _top_bar(card, "Dry Run" if dry_run else "Automated Trade")
    lim = _dec(limit_price)
    stake = _dec(stake_ngn)
    sh = _dec(shares)
    if sh is None and lim and stake and lim > 0:
        sh = stake / (lim * 100)  # estimate at the limit price, before fees
    payout = sh * 100 if sh is not None else None
    gain = (payout / stake - 1) if payout is not None and stake else None
    label = "Buy Order Completed" if str(status) == "filled" else "Buy Order Placed"
    if dry_run:
        label = "Dry Run, Would Buy"
    headline = f"{'Would Buy' if dry_run else 'Buy'} {side_txt}"
    sub = f"{_shares_txt(sh)} shares at {ngn_price(lim)} limit, {ngn(stake)} invested"
    y = _hero(
        card,
        y + 32,
        f"{label}  |  Bitcoin Up or Down, 15 minutes",
        headline,
        sub,
        _side_color(side),
    )
    rows = [
        Row("Market", "Bitcoin Up or Down, 15 minutes"),
        Row("Side", side_txt, _side_color(side)),
        Row("You Bought", f"{_shares_txt(sh)} shares @ {ngn_price(lim)} limit"),
        Row("Investment", ngn(stake)),
        Row(
            "Payout if Correct",
            NA if payout is None else f"{ngn(payout)} ({pct(gain, signed=True)})",
            GREEN,
        ),
        Row("Model / Net Edge", f"{pct(model_p)} ({pct(edge, signed=True)})"),
        Row("Status", str(status or NA)),
        Row("Order ID", short_id(order_id)),
    ]
    y = _table(card, y + 32, rows)
    return _finish(card, _footer(card, y, wat(created)))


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
    y = _top_bar(card, "Payout")
    pnl = _dec(pnl_ngn)
    side_txt = str(side).capitalize() if side else NA
    headline = (
        f"{'Won' if won else 'Lost'} {ngn(pnl, signed=True)}"
        if pnl is not None
        else ("Won" if won else "Lost")
    )
    sub = f"Picked {side_txt}, payout {ngn(payout_ngn)}, cost {ngn(cost_ngn)}"
    y = _hero(
        card,
        y + 32,
        "Settlement  |  Bitcoin Up or Down, 15 minutes",
        headline,
        sub,
        GREEN if won else RED,
    )
    rows = [
        Row("Order", "Payout"),
        Row("You Picked", side_txt, _side_color(side) if side else INK),
        Row("Average Price", ngn_price(avg_price)),
        Row("Settlement Price", "₦100" if won else "₦0"),
        Row("Number of Shares", _shares_txt(_dec(shares))),
        Row("Cost", ngn(cost_ngn)),
        Row("Event Outcome", str(event_outcome) if event_outcome else NA),
        Row("Result", "Won" if won else "Lost", GREEN if won else RED),
        Row("Payout", ngn(payout_ngn), GREEN if won else INK),
        Row("Net P&L", ngn(pnl, signed=True), GREEN if pnl is not None and pnl >= 0 else RED),
        Row("Payout Date", wat(settled_at)),
        Row("Order ID", short_id(order_id)),
    ]
    y = _table(card, y + 32, rows)
    return _finish(card, _footer(card, y, wat(settled_at)))


def _tone_color(tone: str) -> tuple[int, int, int] | None:
    if tone == "green":
        return GREEN
    if tone == "red":
        return RED
    return None


def _tag_for(title: str, badge: str) -> str:
    t = f"{title} {badge}".lower()
    if "balance" in t:
        return "Balance"
    if "status" in t:
        return "Status"
    if "kill" in t:
        return "Kill Switch"
    if "step-up" in t or "block" in t:
        return "Block"
    if "stop" in t:
        return "Auto-Stop"
    return "Live Auto-Trader"


def action_receipt(
    *,
    title: str,
    badge: str,
    tone: str,
    rows: Sequence[tuple[str, str]],
    timestamp: object = None,
) -> bytes:
    card = Card()
    y = _top_bar(card, _tag_for(title, badge))
    accent = _tone_color(tone)
    # Hero headline: the badge (Armed, Paused, ...); balance shows the NGN amount.
    headline = clean(badge)
    sub = clean(title)
    if badge.lower() == "balance":
        for label, value in rows:
            if label.lower().startswith("ngn"):
                headline = clean(value)
                sub = "NGN available"
                break
    if badge.lower() != "balance":
        pick = None
        for key in ("stake", "block & stake", "status"):
            match = [(a, b) for a, b in rows if a.lower() == key]
            if match:
                pick = match[0]
                break
        if pick is not None:
            sub = f"{clean(pick[0])}: {clean(pick[1])}"
    y = _hero(card, y + 32, clean(title), headline, sub, accent)
    table: list[Row] = []
    for label, value in rows:
        color = INK
        v = clean(value)
        low = label.lower()
        if low in ("you picked", "side") and v.lower() in ("up", "down"):
            color = GREEN if v.lower() == "up" else RED
        if "p&l" in low or "p&l" in v.lower():
            color = RED if "-₦" in v else GREEN
        table.append(Row(clean(label), v, color))
    y = _table(card, y + 32, table)
    return _finish(card, _footer(card, y, wat(timestamp)))
