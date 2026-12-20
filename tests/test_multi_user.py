"""Tests for multi-user Kairos Telegram trading, encryption, onboarding, and dispatch."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from edgetrader.exec.crypto import KeyCipher, KeyCipherError
from edgetrader.exec.live_auto import (
    MAX_USER_STAKE_NGN,
    MIN_USER_STAKE_NGN,
    Candidate,
    LiveStore,
)
from edgetrader.exec.live_runner import LiveAutoTrader, run
from edgetrader.exec.multi_user import MultiUserBot
from edgetrader.telegram.bot import TelegramConfig
from edgetrader.venue.bayse_trading import BayseCredentials, BayseTradingError

ADMIN_ID = 1311864948
USER_B = 9988776655
CLOSE = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class FakeBayseClient:
    def __init__(
        self,
        *,
        ngn: Decimal = Decimal("10000"),
        fail_balance: bool = False,
        fail_order: bool = False,
        orders: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.ngn = ngn
        self.fail_balance = fail_balance
        self.fail_order = fail_order
        self.placed: list[dict[str, Any]] = []
        self.orders = orders or {}

    def balances(self) -> dict[str, Decimal]:
        if self.fail_balance:
            raise BayseTradingError("HTTP 401: Invalid API credentials")
        return {"NGN": self.ngn}

    def place_limit_buy(self, event_id: str, market_id: str, body: dict[str, Any]) -> Any:
        if self.fail_order:
            raise BayseTradingError("HTTP 400: Insufficient balance")
        self.placed.append(body)
        oid = f"ord-{len(self.placed)}"
        return {"engine": "CLOB", "order": {"id": oid, "status": "filled"}}

    def get_order(self, order_id: str) -> dict[str, Any]:
        return self.orders.get(
            order_id,
            {"id": order_id, "status": "filled", "filledQuantity": "10", "amount": "200"},
        )


class FakeMarket:
    def __init__(self, market_id: str = "m1", resolved: str | None = None) -> None:
        self.market_id = market_id
        self.event_id = "ev1"
        self.window_start = CLOSE - timedelta(minutes=15)
        self.window_end = CLOSE
        self.resolved_outcome = resolved


class FakePublic:
    def __init__(self, resolved: str | None = None) -> None:
        self.resolved = resolved

    def get_market_for_window(self, start: datetime) -> FakeMarket:
        return FakeMarket(resolved=self.resolved)


def _candidate() -> Candidate:
    return Candidate(
        side="UP",
        outcome_id="o-up",
        ask=Decimal("0.24"),
        bid=Decimal("0.22"),
        spread=Decimal("0.02"),
        fee=Decimal("0.01"),
        p_side=Decimal("0.42"),
        edge=Decimal("0.17"),
        limit_price=Decimal("0.26"),
    )


def test_fernet_cipher_roundtrip_and_redaction() -> None:
    key = KeyCipher.generate_key()
    cipher = KeyCipher(key)
    assert "[REDACTED]" in repr(cipher)
    assert key not in repr(cipher)
    ct = cipher.encrypt("sk_live_supersecret_value")
    assert "sk_live_supersecret_value" not in ct
    assert cipher.decrypt(ct) == "sk_live_supersecret_value"

    other = KeyCipher(KeyCipher.generate_key())
    with pytest.raises(KeyCipherError):
        other.decrypt(ct)
    with pytest.raises(KeyCipherError):
        KeyCipher("not-a-valid-fernet-key")


def test_legacy_db_migration_preserves_admin_block_and_trades(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id TEXT NOT NULL,
            window_start_utc TEXT NOT NULL,
            day_utc TEXT NOT NULL,
            outcome_id TEXT NOT NULL,
            side TEXT NOT NULL,
            stake_ngn TEXT NOT NULL,
            limit_price TEXT NOT NULL,
            model_p TEXT,
            edge TEXT,
            order_id TEXT,
            status TEXT NOT NULL,
            filled_ngn TEXT,
            payout_ngn TEXT,
            pnl_ngn TEXT,
            settled INTEGER NOT NULL DEFAULT 0,
            created_utc TEXT NOT NULL,
            updated_utc TEXT NOT NULL
        );
        INSERT INTO state VALUES ('block_number', '1'), ('block_stake_ngn', '200'),
            ('block_trades_settled', '4'), ('block_pnl_ngn', '-30.0'),
            ('consecutive_losses', '3'), ('block_wins', '1'), ('block_losses', '3');
        INSERT INTO trades (market_id, window_start_utc, day_utc, outcome_id, side,
            stake_ngn, limit_price, status, filled_ngn, payout_ngn, pnl_ngn, settled,
            created_utc, updated_utc)
        VALUES ('m-old', '2026-12-19T07:15:00+00:00', '2026-12-19', 'o1', 'DOWN',
            '200', '0.17', 'filled', '200', '0', '-200', 1,
            '2026-12-19T07:23:00+00:00', '2026-12-19T07:32:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    store = LiveStore(db, admin_chat_id=ADMIN_ID)
    admin = store.get_user(ADMIN_ID)
    assert admin is not None
    assert admin.use_env_keys is True
    assert admin.enabled is True
    assert admin.stake_ngn == Decimal("200")
    assert admin.block_number == 1
    assert admin.block_trades == 4
    assert admin.block_pnl_ngn == Decimal("-30.0")
    assert admin.consecutive_losses == 3
    row = store.conn.execute("SELECT chat_id FROM trades WHERE market_id = 'm-old'").fetchone()
    assert int(row["chat_id"]) == ADMIN_ID
    store.close()


def test_new_user_start_connect_delete_verify_and_disconnect(tmp_path: Path) -> None:
    store = LiveStore(tmp_path / "live.db", admin_chat_id=ADMIN_ID)
    cipher = KeyCipher(KeyCipher.generate_key())
    deleted: list[tuple[int, int]] = []

    def record_delete(c: int, m: int) -> bool:
        deleted.append((c, m))
        return True

    seen_creds: list[BayseCredentials] = []

    def factory(creds: BayseCredentials) -> Any:
        seen_creds.append(creds)
        if creds.secret_key == "sk_live_badsecret":
            return FakeBayseClient(fail_balance=True)
        return FakeBayseClient(ngn=Decimal("12500.50"))

    bot = MultiUserBot(
        store=store,
        cipher=cipher,
        admin_chat_ids=frozenset({ADMIN_ID}),
        client_factory=factory,
    )

    # Brand new user on another device sends /start
    r0 = bot.handle_message(USER_B, "/start", username="alice", first_name="Alice")
    assert "Not connected" in r0.text
    assert r0.reply_markup is not None
    btn_texts = [b["text"] for row in r0.reply_markup["inline_keyboard"] for b in row]
    assert "🔑 Connect Bayse" in btn_texts
    assert "💰 Set Stake" in btn_texts
    assert "📈 15m Chart" in btn_texts

    # Cannot start trading before connecting keys
    r_no = bot.handle_callback(USER_B, "trading:start")
    assert "Connect your Bayse account first" in r_no.text

    # Connect flow with invalid keys -> rejected, messages deleted, NOT saved
    bot.handle_callback(USER_B, "connect:keys")
    bot.handle_message(
        USER_B,
        "pk_live_alicepub1",
        message_id=101,
        delete_message=record_delete,
    )
    r_bad = bot.handle_message(
        USER_B,
        "sk_live_badsecret",
        message_id=102,
        delete_message=record_delete,
    )
    assert (USER_B, 101) in deleted and (USER_B, 102) in deleted
    assert "VERIFICATION FAILED" in r_bad.text
    assert USER_B not in bot.onboarding
    u_after_bad = store.get_user(USER_B)
    assert u_after_bad is not None and not u_after_bad.is_connected

    # Connect flow with valid keys -> encrypted at rest, memory cleared, live balance shown
    bot.handle_callback(USER_B, "connect:keys")
    bot.handle_message(
        USER_B,
        "pk_live_alicepub2",
        message_id=103,
        delete_message=record_delete,
    )
    r_ok = bot.handle_message(
        USER_B,
        "sk_live_alicesec2",
        message_id=104,
        delete_message=record_delete,
    )
    assert (USER_B, 103) in deleted and (USER_B, 104) in deleted
    assert "BAYSE CONNECTED" in r_ok.text
    assert "₦12,500.50" in r_ok.text
    assert USER_B not in bot.onboarding

    u = store.get_user(USER_B)
    assert u is not None and u.is_connected and not u.enabled
    assert u.encrypted_public_key is not None and "pk_live_alicepub2" not in u.encrypted_public_key
    assert u.encrypted_secret_key is not None and "sk_live_alicesec2" not in u.encrypted_secret_key
    assert cipher.decrypt(u.encrypted_public_key) == "pk_live_alicepub2"
    assert cipher.decrypt(u.encrypted_secret_key) == "sk_live_alicesec2"

    # Start trading -> enabled=True, shows guardrails
    r_on = bot.handle_callback(USER_B, "trading:start")
    assert "TRADING ACTIVE" in r_on.text and "5 consecutive losses" in r_on.text
    u_on = store.get_user(USER_B)
    assert u_on is not None and u_on.enabled

    # Status renders PNG receipt and shows only user's own data
    r_st = bot.handle_callback(USER_B, "status")
    assert "₦12,500.50" in r_st.text
    assert r_st.image is not None and r_st.image().startswith(b"\x89PNG")

    # Disconnect wipes keys and disables trading
    r_dc = bot.handle_callback(USER_B, "disconnect")
    assert "DISCONNECTED" in r_dc.text
    u_dc = store.get_user(USER_B)
    assert u_dc is not None and not u_dc.is_connected and not u_dc.enabled
    assert u_dc.encrypted_public_key is None and u_dc.encrypted_secret_key is None
    store.close()


def test_stake_presets_custom_and_bounds(tmp_path: Path) -> None:
    store = LiveStore(tmp_path / "live.db", admin_chat_id=ADMIN_ID)
    bot = MultiUserBot(store=store, cipher=KeyCipher(KeyCipher.generate_key()))

    # Preset callback
    r = bot.handle_callback(USER_B, "stake:1000")
    assert "₦1,000" in r.text
    u = store.get_user(USER_B)
    assert u is not None and u.stake_ngn == Decimal("1000")

    # Custom flow
    bot.handle_callback(USER_B, "stake:custom")
    r_c = bot.handle_message(USER_B, "₦2,500")
    assert "₦2,500" in r_c.text
    u2 = store.get_user(USER_B)
    assert u2 is not None and u2.stake_ngn == Decimal("2500")

    # Bounds: exact min and max accepted
    bot.handle_message(USER_B, f"/stake {MIN_USER_STAKE_NGN}")
    assert store.get_user(USER_B).stake_ngn == MIN_USER_STAKE_NGN  # type: ignore[union-attr]
    bot.handle_message(USER_B, f"/stake {MAX_USER_STAKE_NGN}")
    assert store.get_user(USER_B).stake_ngn == MAX_USER_STAKE_NGN  # type: ignore[union-attr]

    # Invalid / out-of-bounds rejected without changing stake
    for bad in ("50", "50001", "abc", "nan", "inf", "-200"):
        r_bad = bot.handle_message(USER_B, f"/stake {bad}")
        assert "Invalid stake" in r_bad.text
    assert store.get_user(USER_B).stake_ngn == MAX_USER_STAKE_NGN  # type: ignore[union-attr]

    # Admin-only guard
    assert "Admin only" in bot.handle_message(USER_B, "/kill test").text
    assert not store.kill_tripped()
    store.close()


def test_multi_user_dispatch_isolation_and_auto_pause(tmp_path: Path) -> None:
    store = LiveStore(tmp_path / "live.db", admin_chat_id=ADMIN_ID)
    cipher = KeyCipher(KeyCipher.generate_key())
    admin_client = FakeBayseClient(ngn=Decimal("5000"))
    user_b_client = FakeBayseClient(ngn=Decimal("10000"), fail_order=True)
    user_c = 1122334455
    user_c_client = FakeBayseClient(ngn=Decimal("20000"))

    store.set_user_keys(USER_B, cipher.encrypt("pk_b"), cipher.encrypt("sk_b"))
    store.set_user_stake(USER_B, Decimal("1000"))
    store.set_user_enabled(USER_B, True)

    store.set_user_keys(user_c, cipher.encrypt("pk_c"), cipher.encrypt("sk_c"))
    store.set_user_stake(user_c, Decimal("500"))
    store.set_user_enabled(user_c, True)

    def factory(creds: BayseCredentials) -> Any:
        return user_b_client if creds.public_key == "pk_b" else user_c_client

    trader = LiveAutoTrader(
        store=store,
        live_allowed=True,
        trading=admin_client,  # type: ignore[arg-type]
        public=FakePublic(resolved="Up"),
        cipher=cipher,
        admin_chat_ids=frozenset({ADMIN_ID}),
        client_factory=factory,
        multi_user=True,
    )

    now = CLOSE - timedelta(seconds=400)
    # Late-window guard blocks everyone cleanly
    assert (
        trader._dispatch_multi_user(
            FakeMarket(), _candidate(), CLOSE, CLOSE - timedelta(seconds=150), "2026-12-19"
        )
        is None
    )
    assert trader.last_skip == "GTD_EXPIRY_TOO_CLOSE"
    assert admin_client.placed == [] and user_c_client.placed == []

    # Valid window: User B fails order, Admin (₦200) and User C (₦500) both succeed!
    trader._dispatch_multi_user(FakeMarket(), _candidate(), CLOSE, now, "2026-12-19")
    assert len(admin_client.placed) == 1 and admin_client.placed[0]["amount"] == 200
    assert len(user_c_client.placed) == 1 and user_c_client.placed[0]["amount"] == 500

    # Notices are targeted strictly to each user's own chat_id
    by_chat = {n.chat_id: n for n in trader.outbox}
    assert ADMIN_ID in by_chat and USER_B in by_chat and user_c in by_chat
    assert "LIVE ORDER FAILED" in by_chat[USER_B].text
    assert "LIVE ORDER FAILED" not in by_chat[ADMIN_ID].text

    # 5 consecutive losses auto-pauses ONLY User C, leaving Admin enabled
    for _ in range(5):
        paused, _ = store.record_user_settlement(user_c, Decimal("-500"), "2026-12-19")
    assert paused is True
    assert store.get_user(user_c).enabled is False  # type: ignore[union-attr]
    assert store.get_user(ADMIN_ID).enabled is True  # type: ignore[union-attr]
    store.close()


def test_polling_loop_accepts_any_chat_and_callbacks(tmp_path: Path) -> None:
    store = LiveStore(tmp_path / "live.db", admin_chat_id=ADMIN_ID)
    cipher = KeyCipher(KeyCipher.generate_key())
    trader = LiveAutoTrader(
        store=store,
        live_allowed=True,
        trading=FakeBayseClient(),  # type: ignore[arg-type]
        public=FakePublic(),
        cipher=cipher,
        admin_chat_ids=frozenset({ADMIN_ID}),
        multi_user=True,
    )

    class FakeTG:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str, Any]] = []
            self.answered: list[tuple[str, str]] = []
            self.polled = False

        def get_updates(
            self, offset: int | None, timeout: int = 1, allowed_updates: list[str] | None = None
        ) -> list[dict[str, Any]]:
            if self.polled:
                return []
            self.polled = True
            return [
                {
                    "update_id": 1,
                    "message": {
                        "message_id": 10,
                        "chat": {"id": USER_B},
                        "from": {"username": "bob", "first_name": "Bob"},
                        "text": "/start",
                    },
                },
                {
                    "update_id": 2,
                    "callback_query": {
                        "id": "cb-1",
                        "from": {"username": "bob", "first_name": "Bob"},
                        "message": {"chat": {"id": USER_B}},
                        "data": "stake:500",
                    },
                },
            ]

        def send_message(
            self, chat_id: int, text: str, html: bool = True, reply_markup: Any = None
        ) -> None:
            self.sent.append((chat_id, text, reply_markup))

        def delete_message(self, chat_id: int, message_id: int) -> bool:
            return True

        def answer_callback_query(self, cb_id: str, text: str = "") -> bool:
            self.answered.append((cb_id, text))
            return True

    tg = FakeTG()
    cfg = TelegramConfig(
        token="12345:abcde12345678901234567890", allowed_chat_ids=frozenset({ADMIN_ID})
    )
    run(trader, tg, cfg, max_cycles=1, sleep=lambda _: None)  # type: ignore[arg-type]

    assert len(tg.sent) == 2
    assert tg.sent[0][0] == USER_B and "KAIROS" in tg.sent[0][1]
    assert tg.sent[1][0] == USER_B and "₦500" in tg.sent[1][1]
    assert tg.answered == [("cb-1", "Stake set to ₦500")]
    assert store.get_user(USER_B).stake_ngn == Decimal("500")  # type: ignore[union-attr]
    store.close()
