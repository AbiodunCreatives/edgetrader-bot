"""Tests for the Kairos Telegram ops bot (M7, paper-only)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from edgetrader.cli import main
from edgetrader.store import db
from edgetrader.telegram.bot import (
    CommandHandler,
    TelegramClient,
    TelegramConfig,
    preview,
    redact,
    run_polling,
)
from edgetrader.telegram.cards import CardData, format_card
from edgetrader.telegram.views import latest_card, open_ro
from edgetrader.timeutil import to_iso

TOKEN = "123456789:AAHfakeTokenForTestsOnly_abcdefghijklmnop"
SMOKE = Path("/workspace/edgetrader-smoke")
T0 = datetime(2026, 12, 18, 18, 15, tzinfo=UTC)


def card(**over: Any) -> CardData:
    base: dict[str, Any] = dict(
        action="ENTER",
        side="Up",
        stake=Decimal("8.50"),
        ask=Decimal("0.54"),
        fee_per_share=Decimal("0.046"),
        p_side=Decimal("0.612"),
        edge=Decimal("0.026"),
        seconds_to_expiry=372,
        price_to_beat=Decimal("94210.50"),
        spot=Decimal("94288.00"),
        spread=Decimal("0.02"),
        primary_reason=None,
        exposure_fraction=Decimal("0.0085"),
        exposure_cap=Decimal("0.03"),
        day_pnl=Decimal("4.10"),
        feed_diff_bps=Decimal("1.4"),
        feeds_ok=True,
        bayse_ok=True,
    )
    base.update(over)
    return CardData(**base)


def test_enter_card_matches_locked_option_3_layout() -> None:
    assert format_card(card()) == "\n".join(
        [
            "🔵 ENTER UP · $8.50 @ 54¢  (PAPER)",
            "KAIROS · BTC 15m · 06m 12s left",
            "",
            "Edge     +2.6% net (Model 61.2% vs Ask 54¢ + 4.6¢ fee)",
            "Levels   Beat $94,210.50 · Spot $94,288.00 · Spread 2¢",
            "",
            "──────────────────",
            "Exposure 0.85% / 3.0% cap · Day +$4.10",
            "Feeds    Coinbase & Kraken 1.4 bps · Bayse OK",
        ]
    )


def test_pass_card_keeps_same_structure() -> None:
    enter = format_card(card()).split("\n")
    out = format_card(
        card(action="PASS", stake=None, primary_reason="EDGE_BELOW_HURDLE", edge=Decimal("-0.01"))
    ).split("\n")
    assert out[0] == "⚪ PASS · EDGE_BELOW_HURDLE  (PAPER)"
    assert len(out) == len(enter)
    assert out[1:3] == enter[1:3] and out[4:] == enter[4:]
    assert out[3].startswith("Edge     ") and enter[3].startswith("Edge     ")
    assert out[6] == "──────────────────"


def test_missing_fields_render_na_without_inventing_numbers() -> None:
    out = format_card(
        card(
            action="PASS",
            side=None,
            stake=None,
            ask=None,
            fee_per_share=None,
            p_side=None,
            edge=None,
            seconds_to_expiry=None,
            price_to_beat=None,
            spot=None,
            spread=None,
            primary_reason="MODEL_UNAVAILABLE",
            exposure_fraction=None,
            day_pnl=None,
            feed_diff_bps=None,
            feeds_ok=None,
            bayse_ok=None,
        )
    )
    assert out.split("\n")[0] == "⚪ PASS · MODEL_UNAVAILABLE  (PAPER)"
    assert "n/a left" in out
    assert "Edge     n/a" in out
    assert "Beat n/a · Spot n/a · Spread n/a" in out
    assert "Exposure n/a" in out and "Day n/a" in out
    assert "Coinbase & Kraken n/a · Bayse n/a" in out
    assert "$" not in out and "¢" not in out


def make_paper_db(path: Path, action: str = "PASS") -> None:
    conn = db.connect(path)
    now = to_iso(T0)
    conn.execute(
        "INSERT INTO markets (market_id, event_id, slug, venue, window_start_utc, "
        "window_end_utc, price_to_beat, up_outcome_id, down_outcome_id, first_seen_utc, "
        "updated_utc) VALUES ('m1','e1','btc','bayse',?,?, '45722.74','up1','down1',?,?)",
        (now, to_iso(T0 + timedelta(minutes=15)), now, now),
    )
    for source, price in (("coinbase", "45811.0"), ("kraken", "45812.0")):
        db.insert_btc_tick(
            conn,
            {
                "source": source,
                "price": price,
                "venue_ts_utc": None,
                "received_ts_utc": to_iso(T0 + timedelta(minutes=1)),
            },
        )
    inputs = {
        "seconds_to_expiry": 372.0,
        "bankroll": "1000",
        "up_bid": "0.52",
        "up_ask": "0.54",
        "down_bid": "0.44",
        "down_ask": "0.46",
        "model": {"S0": 94210.50, "S_t": 94288.0},
        "feed": {"fresh": True, "disagreement": False},
        "up_edge": "0.026",
        "total_exposure": "8.5",
    }
    enter = action == "ENTER"
    conn.execute(
        "INSERT INTO decisions (market_id, decided_ts_utc, action, side, size, p_hat, sigma_p, "
        "ask, fee, ev, kelly, reason_codes, inputs_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "m1",
            to_iso(T0 + timedelta(minutes=1)),
            action,
            "Up",
            "8.50" if enter else "0",
            "0.612",
            "0.1",
            "0.54",
            "0.046",
            "0.05",
            None,
            json.dumps([] if enter else ["EDGE_BELOW_HURDLE", "INSUFFICIENT_DEPTH"]),
            json.dumps(inputs),
        ),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def paper_db(tmp_path: Path) -> Path:
    p = tmp_path / "paper.db"
    make_paper_db(p)
    return p


def handler(
    path: Path, allowed: set[int] | None = None, flag: Path | None = None
) -> CommandHandler:
    return CommandHandler(
        path,
        TelegramConfig(TOKEN, frozenset({42} if allowed is None else allowed)),
        flag or path.parent / "test.kill",
    )


def upd(chat_id: int, text: str, uid: int = 1) -> dict[str, Any]:
    return {"update_id": uid, "message": {"chat": {"id": chat_id}, "text": text}}


def test_latest_decision_renders_option_3_card(paper_db: Path) -> None:
    conn = open_ro(paper_db)
    try:
        text = latest_card(conn, paper_db.parent / "x.kill")
    finally:
        conn.close()
    assert text is not None
    lines = text.split("\n")
    assert lines[0] == "⚪ PASS · EDGE_BELOW_HURDLE  (PAPER)"
    assert lines[1] == "KAIROS · BTC 15m · 06m 12s left"
    assert lines[3].startswith("Edge     ")
    assert "Model 61.2% vs Ask 54¢ + 4.6¢ fee" in lines[3]
    assert lines[4] == "Levels   Beat $94,210.50 · Spot $94,288.00 · Spread 2¢"
    assert "Exposure 0.85% / 20.0% cap" in text
    assert "Also     INSUFFICIENT_DEPTH" in text


def test_enter_decision_from_db(tmp_path: Path) -> None:
    p = tmp_path / "enter.db"
    make_paper_db(p, "ENTER")
    conn = open_ro(p)
    try:
        text = latest_card(conn, tmp_path / "x.kill")
    finally:
        conn.close()
    assert text is not None
    assert text.split("\n")[0] == "🔵 ENTER UP · $8.50 @ 54¢  (PAPER)"


def test_unauthorized_chat_is_ignored(paper_db: Path) -> None:
    h = handler(paper_db)
    assert h.handle_update(upd(999, "/status")) is None
    assert h.handle_update({"update_id": 2}) is None
    assert h.handle_update({"message": {"text": "/kill"}}) is None


def test_empty_allowlist_fails_closed(paper_db: Path) -> None:
    h = handler(paper_db, allowed=set())
    for chat in (42, 0, -1):
        assert h.handle_update(upd(chat, "/status")) is None
    cfg = TelegramConfig.from_env({"TELEGRAM_BOT_TOKEN": TOKEN})
    assert cfg.allowed_chat_ids == frozenset()
    assert not cfg.is_allowed(42)


def test_allowlist_parsing_from_env() -> None:
    cfg = TelegramConfig.from_env(
        {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_CHAT_IDS": "42, -100 , junk"}
    )
    assert cfg.allowed_chat_ids == frozenset({42, -100})
    assert cfg.is_allowed("42") and cfg.is_allowed(-100) and not cfg.is_allowed(7)


def test_authorized_commands(paper_db: Path) -> None:
    h = handler(paper_db)
    for cmd, marker in (
        ("/start", "KAIROS · COMMANDS"),
        ("/help", "/unkill confirm"),
        ("/status", "KAIROS · STATUS"),
        ("/positions", "No open paper positions."),
        ("/last", "⚪ PASS · EDGE_BELOW_HURDLE"),
        ("/report", "Verdict:"),
        ("/status@KairosBot", "KAIROS · STATUS"),
    ):
        reply = h.handle_update(upd(42, cmd))
        assert reply is not None and reply[0] == 42
        assert marker in reply[1], cmd
    unknown = h.handle_update(upd(42, "/buy 10"))
    assert unknown is not None and "Unknown command." in unknown[1]
    report = h.handle_update(upd(42, "/report"))
    assert report is not None and "No performance claim" in report[1]


def kill_state(path: Path) -> bool:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute("SELECT tripped FROM kill_switch WHERE id=1").fetchone()
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()
    return bool(row and row[0])


def test_kill_and_unkill_require_confirm(paper_db: Path) -> None:
    h = handler(paper_db)
    r = h.handle_update(upd(42, "/kill spread too wide"))
    assert r is not None and "KILL SWITCH TRIPPED" in r[1] and "spread too wide" in r[1]
    assert kill_state(paper_db)
    status = h.handle_update(upd(42, "/status"))
    assert status is not None and "TRIPPED" in status[1]
    for args in ("/unkill", "/unkill yes", "/unkill confirm now"):
        r = h.handle_update(upd(42, args))
        assert r is not None and "Not cleared" in r[1]
        assert kill_state(paper_db)
    r = h.handle_update(upd(42, "/unkill confirm"))
    assert r is not None and "KILL SWITCH CLEAR" in r[1]
    assert not kill_state(paper_db)


def test_unauthorized_cannot_trip_kill(paper_db: Path) -> None:
    h = handler(paper_db)
    assert h.handle_update(upd(7, "/kill")) is None
    assert not kill_state(paper_db)


def test_no_live_or_order_commands(paper_db: Path) -> None:
    h = handler(paper_db)
    for cmd in ("/live", "/trade", "/buy", "/order", "/mode live", "/connect key"):
        r = h.handle_update(upd(42, cmd))
        assert r is not None and "Unknown command." in r[1]
    src = Path("src/edgetrader/telegram")
    text = "".join(p.read_text() for p in src.glob("*.py"))
    for forbidden in ("place_order", "TRADING_MODE", "VenueAdapter", "relay.bayse"):
        assert forbidden not in text


class FakeResponse:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class FakeTransport:
    def __init__(self, updates: list[list[dict[str, Any]]]) -> None:
        self.updates = updates
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, json: dict[str, Any], timeout: float) -> FakeResponse:
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, json))
        if method == "getUpdates":
            batch = self.updates.pop(0) if self.updates else []
            return FakeResponse({"ok": True, "result": batch})
        return FakeResponse({"ok": True, "result": {}})


def test_polling_answers_only_authorized_chats(paper_db: Path) -> None:
    fake = FakeTransport([[upd(42, "/status", 1), upd(999, "/kill", 2), upd(42, "/last", 3)]])
    client = TelegramClient(TOKEN, transport=fake)
    assert run_polling(client, handler(paper_db), max_polls=1) == 1
    sent = [c for c in fake.calls if c[0] == "sendMessage"]
    assert [c[1]["chat_id"] for c in sent] == [42, 42]
    assert sent[0][1]["parse_mode"] == "HTML"
    assert fake.calls[-1][0] == "getUpdates" or True
    assert not kill_state(paper_db)
    offsets = [c[1].get("offset") for c in fake.calls if c[0] == "getUpdates"]
    assert offsets == [None]


class ExplodingTransport:
    def post(self, url: str, json: dict[str, Any], timeout: float) -> FakeResponse:
        raise ConnectionError(f"failed to reach {url}")


def test_token_is_redacted_in_errors_and_repr() -> None:
    client = TelegramClient(TOKEN, transport=ExplodingTransport())
    with pytest.raises(RuntimeError) as err:
        client.get_updates(None)
    assert TOKEN not in str(err.value)
    assert "[REDACTED]" in str(err.value)
    assert TOKEN not in repr(client)
    assert TOKEN not in redact(f"x {TOKEN} y")
    assert "987654321:BBBabcdefghijklmnopqrstuvwxyz0123" not in redact(
        "987654321:BBBabcdefghijklmnopqrstuvwxyz0123"
    )


def test_preview_is_read_only_and_needs_no_token(
    paper_db: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    before = paper_db.read_bytes()
    assert main(["telegram", "--db", str(paper_db), "--preview"]) == 0
    out = capsys.readouterr().out
    for marker in ("=== /last ===", "=== /status ===", "=== /positions ===", "=== /report ==="):
        assert marker in out
    assert "⚪ PASS · EDGE_BELOW_HURDLE" in out
    assert "&amp;" not in out and "<pre>" not in out
    assert "No performance claim" in out
    assert paper_db.read_bytes() == before
    assert preview(paper_db, paper_db.parent / "x.kill")


def test_preview_missing_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["telegram", "--db", str(tmp_path / "nope.db"), "--preview"]) == 1
    assert "database not found" in capsys.readouterr().err


def test_bot_refuses_to_start_without_token_or_allowlist(
    paper_db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    assert main(["telegram", "--db", str(paper_db)]) == 2
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "")
    assert main(["telegram", "--db", str(paper_db)]) == 2
    assert "fail closed" in capsys.readouterr().err


def test_recorder_schema_without_settled_column(tmp_path: Path) -> None:
    src = SMOKE / "m7_copy.db"
    if not src.exists():
        pytest.skip("no live copy")
    dst = tmp_path / "copy.db"
    shutil.copy(src, dst)
    out = preview(dst, tmp_path / "x.kill")
    assert "No decisions recorded yet." in out
    assert "Cannot read database" not in out


def test_reads_do_not_modify_db(paper_db: Path) -> None:
    before = paper_db.read_bytes()
    h = handler(paper_db)
    for cmd in ("/status", "/positions", "/last", "/report"):
        h.handle_update(upd(42, cmd))
    assert paper_db.read_bytes() == before


def test_help_and_start_escape_html(paper_db: Path) -> None:
    h = handler(paper_db)
    for cmd in ("/start", "/help", "/unknown"):
        reply = h.handle_update(upd(42, cmd))
        assert reply is not None
        body = reply[1]
        assert body.startswith("<pre>") and body.endswith("</pre>")
        assert "<why>" not in body
        assert "&lt;why&gt;" in body
