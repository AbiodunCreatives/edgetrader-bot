"""Visual PNG receipts for every Kairos live auto-trader action."""

from __future__ import annotations

import io
from collections.abc import Callable
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from edgetrader.exec import live_runner, receipts
from edgetrader.exec.live_auto import LiveStore
from edgetrader.exec.live_runner import LiveAutoTrader, Notice
from edgetrader.telegram.bot import TelegramClient, TelegramConfig

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _check(png: bytes) -> Image.Image:
    assert png.startswith(PNG_MAGIC)
    img = Image.open(io.BytesIO(png))
    img.load()
    assert img.width == receipts.WIDTH == 900
    assert img.height > 300
    return img


def _buy() -> bytes:
    return receipts.buy_receipt(
        side="DOWN",
        limit_price=D("0.30"),
        stake_ngn=200,
        model_p=D("0.483"),
        edge=D("0.059"),
        order_id="0834958d-d30a",
        status="open",
        created="2026-12-18T20:51:29+00:00",
    )


def _settle(won: bool) -> bytes:
    return receipts.settlement_receipt(
        side="UP",
        won=won,
        avg_price=D("0.153"),
        shares=16,
        cost_ngn=249,
        payout_ngn=D("1629") if won else D(0),
        pnl_ngn=D("1380") if won else D(-249),
        event_outcome="Yes" if won else "No",
        order_id="0834958d",
        settled_at="2026-12-18T22:02:00+00:00",
    )


def _action(badge: str, tone: str, rows: list[tuple[str, str]]) -> bytes:
    return receipts.action_receipt(title=badge, badge=badge, tone=tone, rows=rows)


CASES: dict[str, Callable[[], bytes]] = {
    "buy": _buy,
    "won": lambda: _settle(True),
    "lost": lambda: _settle(False),
    "armed": lambda: _action("Armed", "green", [("Stake", "₦200/trade")]),
    "disarmed": lambda: _action("Paused", "amber", [("Spent Today", "₦400 / ₦2,000")]),
    "kill": lambda: _action("Kill Switch", "red", [("Status", "Halted & Locked")]),
    "unkill": lambda: _action("Unlocked", "blue", [("Status", "Cleared · Disarmed")]),
    "balance": lambda: _action("Balance", "blue", [("NGN Available", "₦1,849.00")]),
    "status": lambda: _action("Disarmed", "slate", [("Daily Spend", "₦0 / ₦2,000")]),
}


@pytest.mark.parametrize("name", list(CASES))
def test_every_receipt_is_valid_png(name: str) -> None:
    _check(CASES[name]())


def test_receipts_are_deterministic() -> None:
    assert _buy() == _buy()
    assert _settle(False) == _settle(False)


def test_naira_glyph_present_in_font() -> None:
    font = receipts._font("bold", 32)
    missing = bytes(font.getmask("\ue000")) if hasattr(font, "getmask") else b""
    assert bytes(font.getmask("₦")) != missing
    assert bytes(font.getmask("¢")) != missing


def test_formatters() -> None:
    assert receipts.ngn(200) == "₦200.00"
    assert receipts.ngn_price(D("0.61")) == "₦61"
    assert receipts.wat("2026-12-18T22:02:00+00:00") == "Dec 18, 11:02PM WAT"
    assert receipts.short_id("0834958d-d30a-4600") == "0834958d"


# --- live runner wiring -------------------------------------------------------


class FakeTG:
    def __init__(self, fail_photo: bool = False, has_photo: bool = True) -> None:
        self.photos: list[tuple[int, bytes, str]] = []
        self.messages: list[tuple[int, str]] = []
        self.fail_photo = fail_photo
        if has_photo:
            self.send_photo = self._send_photo

    def _send_photo(self, chat_id: int, png: bytes, caption: str = "") -> None:
        if self.fail_photo:
            raise RuntimeError("Telegram sendPhoto error: boom")
        self.photos.append((chat_id, png, caption))

    def send_message(self, chat_id: int, text: str, html: bool = True) -> None:
        self.messages.append((chat_id, text))


def test_send_receipt_prefers_photo() -> None:
    tg = FakeTG()
    live_runner.send_receipt(tg, 1, "text", _buy, "cap")
    assert len(tg.photos) == 1 and tg.photos[0][2] == "cap" and not tg.messages
    assert tg.photos[0][1].startswith(PNG_MAGIC)


def test_send_receipt_falls_back_when_photo_fails() -> None:
    tg = FakeTG(fail_photo=True)
    live_runner.send_receipt(tg, 1, "text", _buy, "cap")
    assert not tg.photos and tg.messages == [(1, "text")]


def test_send_receipt_falls_back_when_render_fails() -> None:
    tg = FakeTG()

    def bad() -> bytes:
        raise ValueError("render")

    live_runner.send_receipt(tg, 1, "text", bad, "cap")
    assert not tg.photos and tg.messages == [(1, "text")]


def test_send_receipt_without_photo_support() -> None:
    tg = FakeTG(has_photo=False)
    live_runner.send_receipt(tg, 1, "text", _buy, "cap")
    assert tg.messages == [(1, "text")]
    live_runner.send_receipt(tg, 1, "plain", None, "")
    assert len(tg.messages) == 2


class FakeRead:
    def balances(self) -> dict[str, D]:
        return {"NGN": D("1849"), "USD": D("0")}


@pytest.fixture
def trader(tmp_path: Path) -> LiveAutoTrader:
    t = LiveAutoTrader(store=LiveStore(tmp_path / "live.db"), live_allowed=True)
    t.read_client = FakeRead()  # type: ignore[assignment]
    return t


@pytest.mark.parametrize(
    ("cmd", "caption_part"),
    [
        ("/auto on", "armed"),
        ("/auto off", "paused"),
        ("/kill", "kill switch tripped"),
        ("/unkill confirm", "cleared"),
        ("/balance", "balance"),
        ("/auto_status", "status"),
        ("/auto", "status"),
    ],
)
def test_commands_attach_receipt(trader: LiveAutoTrader, cmd: str, caption_part: str) -> None:
    if "unkill" in cmd:
        trader.handle_command("/kill")
    reply = trader.handle_command(cmd)
    assert reply
    assert trader.last_receipt is not None
    assert caption_part in trader.last_caption.lower()
    _check(trader.last_receipt())


def test_help_and_warnings_have_no_receipt(trader: LiveAutoTrader) -> None:
    trader.handle_command("/auto on")
    trader.handle_command("/help")
    assert trader.last_receipt is None
    trader.handle_command("/unkill")
    assert trader.last_receipt is None


def test_cannot_arm_has_no_armed_receipt(tmp_path: Path) -> None:
    t = LiveAutoTrader(store=LiveStore(tmp_path / "g.db"), live_allowed=False)
    assert "Cannot arm" in t.handle_command("/auto on")
    assert t.last_receipt is None


def test_order_and_settle_notices_render() -> None:
    row: dict[str, Any] = {
        "side": "UP",
        "stake_ngn": "200",
        "limit_price": "0.25",
        "model_p": "0.4",
        "edge": "0.05",
        "order_id": "abc12345",
        "status": "open",
        "created_utc": "2026-12-18T20:00:00+00:00",
    }
    n = live_runner._order_notice(row, dry=False)
    assert isinstance(n, Notice) and n.image is not None
    _check(n.image())
    from datetime import UTC, datetime

    s = live_runner._settle_notice(
        {**row, "payout_ngn": D(0), "pnl_ngn": D(-200)},
        filled_shares=D(8),
        spent=D(200),
        winner="DOWN",
        settled_at=datetime.now(UTC),
    )
    assert s.image is not None and "Lost" in s.caption
    _check(s.image())


def test_run_loop_sends_command_receipt_as_photo(
    trader: LiveAutoTrader, monkeypatch: pytest.MonkeyPatch
) -> None:
    tg = FakeTG()
    updates = [{"update_id": 1, "message": {"chat": {"id": 7}, "text": "/auto_status"}}]
    calls = {"n": 0}

    def get_updates(offset: int | None, timeout: int = 1) -> list[dict[str, Any]]:
        calls["n"] += 1
        return updates if calls["n"] == 1 else []

    tg.get_updates = get_updates  # type: ignore[attr-defined]
    monkeypatch.setattr(trader, "cycle", lambda *a, **k: None)
    live_runner.run(
        trader,
        tg,  # type: ignore[arg-type]
        TelegramConfig(token="t", allowed_chat_ids=frozenset({7})),
        max_cycles=1,
        sleep=lambda s: None,
    )
    assert len(tg.photos) == 1 and tg.photos[0][0] == 7
    assert not tg.messages


def test_send_photo_multipart_redacts_token() -> None:
    class Resp:
        def json(self) -> dict[str, Any]:
            return {"ok": False, "description": "bad SECRETTOKEN"}

    class Transport:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def post(self, url: str, **kwargs: Any) -> Resp:
            self.kwargs = kwargs
            return Resp()

    tr = Transport()
    client = TelegramClient("SECRETTOKEN", transport=tr)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError) as exc:
        client.send_photo(5, b"png", "hello")
    assert "SECRETTOKEN" not in str(exc.value)
    assert tr.kwargs["files"]["photo"][0] == "receipt.png"
    assert tr.kwargs["data"]["caption"] == "hello"


def test_block_event_receipts_render() -> None:
    from edgetrader.exec import live_runner
    from edgetrader.exec.live_auto import BlockEvent

    for kind in ("step_up", "new_block", "auto_stop"):
        ev = BlockEvent(kind, 1, D("120"), 6, 4, 2, D(200), D(250))
        notice = live_runner._block_notice(ev)
        assert notice.image is not None
        _check(notice.image())


def test_long_block_progress_row_does_not_overlap(tmp_path: Path) -> None:
    from edgetrader.exec.live_auto import LiveStore
    from edgetrader.exec.live_runner import LiveAutoTrader

    store = LiveStore(tmp_path / "live.db")
    for _ in range(10):
        store.record_block_settlement(D(50))
    t = LiveAutoTrader(store=store, live_allowed=True)
    t.handle_command("/auto_status")
    assert t.last_receipt is not None
    _check(t.last_receipt())


def test_middots_are_removed_from_card_text() -> None:
    assert receipts.clean("Block #2 · ₦250/trade") == "Block #2, ₦250/trade"
    assert "·" not in receipts.clean("a·b")


def test_block_minimal_geometry_only() -> None:
    from pathlib import Path

    import edgetrader.exec.receipts as mod

    src = Path(mod.__file__).read_text()
    assert "rounded_rectangle" not in src
    assert "ellipse" not in src
    assert receipts.WHITE == (255, 255, 255)
    assert receipts.INK == (10, 10, 10)


CASE_LIST = list(CASES)


@pytest.mark.parametrize("name", CASE_LIST)
def test_receipts_use_white_canvas_and_black_hero(name: str) -> None:
    img = _check(CASES[name]()).convert("RGB")
    assert img.getpixel((5, 5)) == (255, 255, 255)
    colors = img.getcolors(maxcolors=1_000_000) or []
    palette = {c for _, c in colors}
    assert (10, 10, 10) in palette
    # old navy header is gone
    assert (23, 52, 120) not in palette


def test_live_runner_receipt_strings_render_without_middots() -> None:
    from edgetrader.exec import live_runner
    from edgetrader.exec.live_auto import BlockEvent

    for kind in ("step_up", "new_block", "auto_stop"):
        n = live_runner._block_notice(BlockEvent(kind, 1, D("120"), 6, 4, 2, D(200), D(250)))
        assert n.image is not None
        _check(n.image())
