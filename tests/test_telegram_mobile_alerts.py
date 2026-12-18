"""Tests for mobile-tight Kairos cards and the paper alert watcher."""

from __future__ import annotations

import sqlite3
import unicodedata
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from edgetrader.store import db
from edgetrader.telegram.alerts import AlertWatcher
from edgetrader.telegram.bot import (
    HELP_TEXT,
    CommandHandler,
    TelegramClient,
    TelegramConfig,
    preview,
    run_polling,
)
from edgetrader.telegram.cards import format_card, kill_alert, settlement_card
from edgetrader.timeutil import to_iso
from tests.test_telegram import TOKEN, FakeTransport, card, make_paper_db

LIMIT = 38


def width(line: str) -> int:
    """Approximate phone width: emoji and wide glyphs take two columns."""
    total = 0
    for ch in line:
        if ord(ch) >= 0x1F300 or unicodedata.east_asian_width(ch) in ("W", "F"):
            total += 2
        else:
            total += 1
    return total


def assert_fits(text: str, limit: int = LIMIT) -> None:
    for line in text.split("\n"):
        assert width(line) <= limit, f"{width(line)} cols: {line!r}"


def test_option_3_cards_fit_mobile_width() -> None:
    assert_fits(format_card(card()))
    assert_fits(format_card(card(action="PASS", stake=None, primary_reason="EDGE_BELOW_HURDLE")))
    assert_fits(
        format_card(
            card(
                action="PASS",
                primary_reason="ALREADY_EXPOSED_NO_AVERAGING",
                stake=Decimal("1234.56"),
            )
        )
    )
    assert_fits(format_card(card(feeds_ok=False, bayse_ok=False)))


def test_other_messages_fit_mobile_width(tmp_path: Path) -> None:
    p = tmp_path / "paper.db"
    make_paper_db(p)
    assert_fits(HELP_TEXT)
    assert_fits(kill_alert(True, "manual kill from Telegram", "2026-12-18T18:16:00+00:00", "db"))
    assert_fits(kill_alert(False, None, None, None))
    for block in preview(p, tmp_path / "x.kill").split("=== "):
        assert_fits(block.split("\n", 1)[1] if "\n" in block else block)


def test_settlement_cards() -> None:
    win = settlement_card(
        side="Up",
        pnl=Decimal("6.20"),
        payout=Decimal("14.70"),
        cost=Decimal("8.50"),
        shares=Decimal("15.74"),
        bankroll=Decimal("1006.20"),
        day_pnl=Decimal("6.20"),
        settled_at="2026-12-18T18:32:00+00:00",
    )
    loss = settlement_card(
        side="Down",
        pnl=Decimal("-8.50"),
        payout=Decimal("0"),
        cost=Decimal("8.50"),
        bankroll=Decimal("991.50"),
        day_pnl=Decimal("-8.50"),
    )
    assert win.split("\n")[0] == "🟢 SETTLED WIN · +$6.20 (PAPER)"
    assert loss.split("\n")[0] == "🔴 SETTLED LOSS · -$8.50 (PAPER)"
    assert "Payout $14.70" in win and "Cost   $8.50 · 15.74 sh" in win
    assert "Bank   $1,006.20 · Day +$6.20" in win
    unknown = settlement_card(side=None, pnl=None, payout=None, cost=None)
    assert "n/a" in unknown and "$" not in unknown
    for text in (win, loss, unknown):
        assert_fits(text)


# --- alert watcher -----------------------------------------------------------


def add_decision(path: Path, action: str) -> None:
    conn = db.connect(path)
    src = conn.execute("SELECT * FROM decisions ORDER BY id LIMIT 1").fetchone()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(decisions)") if r[1] != "id"]
    values = dict(zip(cols, src[1:], strict=True))
    values["action"] = action
    if action == "ENTER":
        values["size"] = "8.50"
    conn.execute(
        f"INSERT INTO decisions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        [values[c] for c in cols],
    )
    conn.commit()
    conn.close()


def add_position(path: Path, settled: int, payout: str = "0", outcome: str = "up1") -> int:
    conn = db.connect(path)
    cur = conn.execute(
        "INSERT INTO positions (market_id, outcome_id, size, avg_price, mode, updated_ts_utc, "
        "cost, settled, payout, window_start_utc) VALUES ('m1', ?, '15.74', '0.54', 'paper', ?, "
        "'8.50', ?, ?, NULL)",
        (outcome, to_iso(datetime(2026, 12, 18, 18, 31, tzinfo=UTC)), settled, payout),
    )
    conn.commit()
    pid = int(cur.lastrowid or 0)
    conn.close()
    return pid


def settle(path: Path, pid: int, payout: str) -> None:
    conn = db.connect(path)
    conn.execute("UPDATE positions SET settled = 1, payout = ? WHERE id = ?", (payout, pid))
    conn.commit()
    conn.close()


@pytest.fixture
def paper_db(tmp_path: Path) -> Path:
    p = tmp_path / "paper.db"
    make_paper_db(p)
    return p


def watcher(p: Path) -> AlertWatcher:
    w = AlertWatcher(p, p.parent / "x.kill")
    assert w.poll() == []  # startup watermark
    return w


def test_startup_watermark_does_not_replay_history(paper_db: Path) -> None:
    add_decision(paper_db, "ENTER")
    add_position(paper_db, settled=1, payout="14.70")
    w = watcher(paper_db)
    assert w.poll() == []
    assert AlertWatcher(paper_db, paper_db.parent / "x.kill").poll() == []


def test_new_enter_alerts_once_and_pass_does_not(paper_db: Path) -> None:
    w = watcher(paper_db)
    add_decision(paper_db, "PASS")
    assert w.poll() == []
    add_decision(paper_db, "ENTER")
    alerts = w.poll()
    assert len(alerts) == 1
    assert alerts[0].split("\n")[0] == "🔵 ENTER UP · $8.50 @ 54¢ (PAPER)"
    assert_fits(alerts[0])
    assert w.poll() == []


def test_earlier_enter_rendered_when_followed_by_pass(paper_db: Path) -> None:
    w = watcher(paper_db)
    add_decision(paper_db, "ENTER")
    add_decision(paper_db, "PASS")
    alerts = w.poll()
    assert len(alerts) == 1 and alerts[0].startswith("🔵 ENTER UP")


def test_settlement_alerts_once(paper_db: Path) -> None:
    pid = add_position(paper_db, settled=0)
    w = watcher(paper_db)
    assert w.poll() == []
    settle(paper_db, pid, "14.70")
    alerts = w.poll()
    assert len(alerts) == 1
    assert alerts[0].split("\n")[0] == "🟢 SETTLED WIN · +$6.20 (PAPER)"
    assert "UP" in alerts[0].split("\n")[1]
    assert w.poll() == []
    pid2 = add_position(paper_db, settled=0, outcome="down1")
    settle(paper_db, pid2, "0")
    alerts = w.poll()
    assert len(alerts) == 1 and alerts[0].startswith("🔴 SETTLED LOSS · -$8.50")
    assert w.poll() == []


def test_watcher_is_read_only(paper_db: Path) -> None:
    w = watcher(paper_db)
    add_decision(paper_db, "ENTER")
    before = paper_db.read_bytes()
    w.poll()
    assert paper_db.read_bytes() == before


def test_missing_or_old_db_does_not_crash(tmp_path: Path) -> None:
    missing = AlertWatcher(tmp_path / "nope.db", tmp_path / "x.kill")
    assert missing.poll() == [] and missing.poll() == []
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE markets (market_id TEXT)")
    conn.commit()
    conn.close()
    w = AlertWatcher(old, tmp_path / "x.kill")
    assert w.poll() == [] and w.poll() == []
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database at all, definitely not sqlite" * 10)
    j = AlertWatcher(junk, tmp_path / "x.kill")
    assert j.poll() == [] and j.poll() == []


def test_db_appearing_later_sets_watermark_first(tmp_path: Path) -> None:
    p = tmp_path / "later.db"
    w = AlertWatcher(p, tmp_path / "x.kill")
    assert w.poll() == []
    make_paper_db(p)
    add_decision(p, "ENTER")
    assert w.poll() == []  # first successful read is the baseline
    add_decision(p, "ENTER")
    assert len(w.poll()) == 1


class RecordingTransport(FakeTransport):
    pass


def run(p: Path, allowed: set[int], polls: int) -> list[tuple[str, dict[str, Any]]]:
    fake = RecordingTransport([[] for _ in range(polls)])
    client = TelegramClient(TOKEN, transport=fake)
    handler = CommandHandler(p, TelegramConfig(TOKEN, frozenset(allowed)), p.parent / "x.kill")
    run_polling(client, handler, max_polls=polls, watcher=AlertWatcher(p, p.parent / "x.kill"))
    return [c for c in fake.calls if c[0] == "sendMessage"]


def test_polling_pushes_alerts_only_to_allowed_chats(paper_db: Path) -> None:
    # Poll 1 sets the watermark inside run_polling; rows added before start are old.
    add_decision(paper_db, "ENTER")
    assert run(paper_db, {42}, 2) == []


def test_polling_pushes_new_enter(paper_db: Path) -> None:
    fake = RecordingTransport([[], []])
    client = TelegramClient(TOKEN, transport=fake)
    handler = CommandHandler(paper_db, TelegramConfig(TOKEN, frozenset({42, 43})), paper_db)
    w = AlertWatcher(paper_db, paper_db.parent / "x.kill")

    calls = {"n": 0}
    original = fake.post

    def post(url: str, json: dict[str, Any], timeout: float) -> Any:
        if url.endswith("getUpdates"):
            calls["n"] += 1
            if calls["n"] == 2:
                add_decision(paper_db, "ENTER")
        return original(url, json, timeout)

    fake.post = post  # type: ignore[method-assign]
    run_polling(client, handler, max_polls=3, watcher=w)
    sent = [c for c in fake.calls if c[0] == "sendMessage"]
    assert [c[1]["chat_id"] for c in sent] == [42, 43]
    assert "🔵 ENTER UP" in sent[0][1]["text"]
    assert sent[0][1]["text"].startswith("<pre>")


def test_empty_allowlist_never_pushes(paper_db: Path) -> None:
    fake = RecordingTransport([])
    client = TelegramClient(TOKEN, transport=fake)
    w = AlertWatcher(paper_db, paper_db.parent / "x.kill")
    w.poll()
    add_decision(paper_db, "ENTER")
    from edgetrader.telegram.bot import push_alerts

    assert push_alerts(client, w, frozenset()) == 0
    assert [c for c in fake.calls if c[0] == "sendMessage"] == []
