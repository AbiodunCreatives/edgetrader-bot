"""Tests for the live NGN 200 Bayse auto-trader (no network, no real orders)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from edgetrader.cli import main
from edgetrader.exec.live_auto import (
    LiveStore,
    capped_limit_price,
    check_live_gate,
    risk_block_reasons,
    stake_ngn,
)
from edgetrader.exec.live_runner import KEY_WARNING, LiveAutoTrader
from edgetrader.timeutil import to_iso, utc_now
from edgetrader.venue.bayse_trading import (
    BayseCredentials,
    BayseTradingClient,
    BayseTradingError,
    build_limit_buy,
    encode_body,
    redact_secrets,
    signing_payload,
)

CREDS = BayseCredentials("pk_live_publickey123", "sk_live_secretkey456")


def test_signing_matches_documented_scheme() -> None:
    body = '{"side":"BUY"}'
    ts = 1700000000
    payload = signing_payload(ts, "post", "/v1/x", body)
    assert payload == f"{ts}.POST./v1/x.{hashlib.sha256(body.encode()).hexdigest()}"
    # no body: hash is the empty string, payload ends with a dot
    assert (
        signing_payload(ts, "DELETE", "/v1/pm/orders/abc", b"") == f"{ts}.DELETE./v1/pm/orders/abc."
    )


def test_write_request_headers_are_signed_over_exact_bytes() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = request.headers
        seen["body"] = request.content
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"engine": "CLOB", "order": {"id": "o1", "status": "open"}})

    client = BayseTradingClient(
        CREDS, transport=httpx.MockTransport(handler), clock=lambda: 1700000000.9
    )
    body = build_limit_buy("out1", 200, Decimal("0.30"), expires_at="2026-12-18T22:00:00Z")
    client.place_limit_buy("ev1", "mk1", body)
    path = "/v1/pm/events/ev1/markets/mk1/orders"
    assert seen["url"].endswith(path)
    raw = seen["body"]
    assert raw == encode_body(body)
    expected_payload = f"1700000000.POST.{path}.{hashlib.sha256(raw).hexdigest()}"
    expected_sig = base64.b64encode(
        hmac.new(CREDS.secret_key.encode(), expected_payload.encode(), hashlib.sha256).digest()
    ).decode()
    h = seen["headers"]
    assert h["X-Public-Key"] == CREDS.public_key
    assert h["X-Timestamp"] == "1700000000"
    assert h["X-Signature"] == expected_sig


def test_read_requests_send_only_public_key() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = request.headers
        return httpx.Response(200, json={"assets": [{"symbol": "NGN", "availableBalance": 2300}]})

    client = BayseTradingClient(CREDS, transport=httpx.MockTransport(handler))
    assert client.balances() == {"NGN": Decimal("2300")}
    assert "X-Signature" not in seen["headers"]
    assert seen["headers"]["X-Public-Key"] == CREDS.public_key


def test_errors_and_reprs_redact_secrets() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"bad key {CREDS.secret_key} {CREDS.public_key}")

    client = BayseTradingClient(CREDS, transport=httpx.MockTransport(handler))
    with pytest.raises(BayseTradingError) as err:
        client.get_assets()
    assert CREDS.secret_key not in str(err.value)
    assert CREDS.public_key not in str(err.value)
    assert CREDS.secret_key not in repr(client) and CREDS.secret_key not in repr(CREDS)
    assert "sk_live_secretkey456" not in redact_secrets("x sk_live_secretkey456")


def test_ngn_200_limit_buy_payload() -> None:
    body = build_limit_buy(
        "out1", Decimal("200"), Decimal("0.30"), expires_at="2026-12-18T22:00:00Z"
    )
    assert body == {
        "side": "BUY",
        "outcomeId": "out1",
        "amount": 200,
        "type": "LIMIT",
        "price": 0.3,
        "currency": "NGN",
        "timeInForce": "GTD",
        "expiresAt": "2026-12-18T22:00:00Z",
    }
    json.dumps(body)
    with pytest.raises(ValueError):
        build_limit_buy("out1", 200, Decimal("0.30"))  # GTD needs expiresAt
    with pytest.raises(ValueError):
        build_limit_buy("out1", 200, Decimal("0.999"), time_in_force="GTC")


def test_live_gate_requires_both_flags_and_credentials() -> None:
    assert check_live_gate("live", True, True).allowed
    for mode, flag, creds in (
        ("paper", True, True),
        ("live", False, True),
        ("live", True, False),
        ("paper", False, False),
    ):
        assert not check_live_gate(mode, flag, creds).allowed


def test_stake_ceiling() -> None:
    assert stake_ngn(None) == Decimal("200")
    assert stake_ngn("5000") == Decimal("200")
    assert stake_ngn("150") == Decimal("150")
    assert stake_ngn("10") == Decimal("100")  # Bayse NGN minimum
    assert stake_ngn("junk") == Decimal("200")


def test_limit_price_never_above_model_minus_fee() -> None:
    # ask 0.30, model 0.40, fee 0.02 -> ceiling-edge = 0.37 -> min(0.30, 0.37) = 0.30
    assert capped_limit_price(Decimal("0.30"), Decimal("0.40"), Decimal("0.02")) == Decimal("0.30")
    # model barely above ask: cap below ask
    limit = capped_limit_price(Decimal("0.30"), Decimal("0.325"), Decimal("0.01"))
    assert limit == Decimal("0.30")
    limit = capped_limit_price(Decimal("0.30"), Decimal("0.318"), Decimal("0.01"))
    assert limit == Decimal("0.29")
    for ask, p, fee in (
        ("0.30", "0.40", "0.02"),
        ("0.30", "0.318", "0.01"),
        ("0.12", "0.20", "0.009"),
        ("0.35", "0.36", "0.02"),
    ):
        got = capped_limit_price(Decimal(ask), Decimal(p), Decimal(fee))
        if got is not None:
            assert got <= Decimal(ask)
            assert got <= Decimal(p) - Decimal(fee)
            assert got == got.quantize(Decimal("0.01"))


@pytest.fixture
def store(tmp_path: Path) -> LiveStore:
    return LiveStore(tmp_path / "live.db")


def add(store: LiveStore, market: str, day: str = "2026-12-18", status: str = "filled") -> None:
    now = to_iso(utc_now())
    store.record_trade(
        {
            "market_id": market,
            "window_start_utc": now,
            "day_utc": day,
            "outcome_id": "o",
            "side": "UP",
            "stake_ngn": "200",
            "limit_price": "0.30",
            "status": status,
            "created_utc": now,
            "updated_utc": now,
            "settled": 1,
        }
    )


def reasons(store: LiveStore, market: str = "new", **kw: Any) -> list[str]:
    args: dict[str, Any] = dict(
        armed=True, live_allowed=True, market_id=market, stake=Decimal("200"), day_utc="2026-12-18"
    )
    args.update(kw)
    return risk_block_reasons(store, **args)


def test_clean_state_allows_trade(store: LiveStore) -> None:
    assert reasons(store) == []


def test_daily_5000_cap_and_trade_count(store: LiveStore) -> None:
    for i in range(19):
        add(store, f"m{i}")
    assert reasons(store) == []
    add(store, "m19")
    out = reasons(store)
    assert "DAILY_TRADE_COUNT_CAP" in out
    # 10 trades no longer ends the day: a profitable block can start a second block
    # another day starts fresh
    assert reasons(store, day_utc="2026-12-19") == []


def test_failed_and_rejected_orders_do_not_count(store: LiveStore) -> None:
    for i in range(10):
        add(store, f"m{i}", status="rejected")
    assert reasons(store) == []


def test_one_trade_per_window_and_one_open_position(store: LiveStore) -> None:
    add(store, "mA")
    assert "WINDOW_ALREADY_TRADED" in reasons(store, "mA")
    store.conn.execute("UPDATE trades SET settled = 0")
    store.conn.commit()
    assert "OPEN_POSITION_EXISTS" in reasons(store, "mB")


def test_disarmed_gate_and_kill_block(store: LiveStore) -> None:
    assert "DISARMED" in reasons(store, armed=False)
    assert "LIVE_GATE_CLOSED" in reasons(store, live_allowed=False)
    store.trip_kill("test")
    assert "KILL_SWITCH" in reasons(store)


def test_kill_persists_across_restart(tmp_path: Path) -> None:
    p = tmp_path / "live.db"
    s = LiveStore(p)
    s.trip_kill("telegram")
    s.close()
    again = LiveStore(p)
    assert again.kill_tripped()
    again.clear_kill()
    again.close()
    assert not LiveStore(p).kill_tripped()


def trader(store: LiveStore, live: bool = True) -> LiveAutoTrader:
    return LiveAutoTrader(
        store=store, live_allowed=live, gate_reasons=() if live else ("TRADING_MODE is not 'live'",)
    )


def test_starts_disarmed_and_auto_transitions(store: LiveStore) -> None:
    t = trader(store)
    assert not t.armed
    assert "ARMED" in t.handle_command("/auto on")
    assert t.armed
    assert "DISARMED" in t.handle_command("/auto off")
    assert not t.armed
    # restart is disarmed
    t.armed = True
    assert not trader(store).armed


def test_cannot_arm_when_gate_closed_or_killed(store: LiveStore) -> None:
    dry = trader(store, live=False)
    assert "Cannot arm" in dry.handle_command("/auto on") and not dry.armed
    t = trader(store)
    t.handle_command("/kill oops")
    assert store.kill_tripped() and not t.armed
    assert "Cannot arm" in t.handle_command("/auto on")
    assert "Not cleared" in t.handle_command("/unkill")
    assert store.kill_tripped()
    t.handle_command("/unkill confirm")
    assert not store.kill_tripped() and not t.armed  # clearing does not arm
    assert "ARMED" in t.handle_command("/auto on")


def test_kill_disarms(store: LiveStore) -> None:
    t = trader(store)
    t.handle_command("/auto on")
    out = t.handle_command("/kill")
    assert "KILL SWITCH TRIPPED" in out and not t.armed and store.kill_tripped()


def test_api_keys_never_accepted_via_telegram(store: LiveStore) -> None:
    t = trader(store)
    assert t.handle_command("/connect sk_live_abcdef123456") == KEY_WARNING
    assert t.handle_command("here is pk_live_abcdef123456") == KEY_WARNING


def test_status_and_balance_without_credentials(store: LiveStore) -> None:
    t = trader(store, live=False)
    status = t.handle_command("/auto_status")
    assert "disarmed" in status and "₦5,000" in status
    assert "not configured" in t.handle_command("/balance")


def test_cli_refuses_live_without_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_MODE", raising=False)
    monkeypatch.delenv("BAYSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("BAYSE_SECRET_KEY", raising=False)
    db = tmp_path / "live.db"
    assert (
        main(["live-auto", "--db", str(db), "--no-telegram", "--dry-run", "--duration", "0.1"]) == 0
    )
    monkeypatch.setenv("TRADING_MODE", "live")
    # live mode without the flag still dry-runs: no credentials, gate closed
    assert main(["live-auto", "--db", str(db), "--no-telegram", "--duration", "0.1"]) == 0


def test_cli_requires_telegram_config_unless_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    assert main(["live-auto", "--db", str(tmp_path / "l.db"), "--dry-run"]) == 2


# --- 10-trade block step-up and 5-loss auto-stop -------------------------------


def _settle_n(store: LiveStore, pnls: list[str]) -> list[Any]:
    events: list[Any] = []
    for p in pnls:
        events += store.record_block_settlement(Decimal(p))
    return events


def test_block_defaults(store: LiveStore) -> None:
    b = store.block_state()
    assert (b.block_number, b.block_stake_ngn, b.block_trades_settled) == (1, Decimal("200"), 0)
    assert not b.stepped_up


def test_profitable_block_steps_up_and_caps_at_500(store: LiveStore) -> None:
    ev = _settle_n(store, ["50"] * 10)
    assert [e.kind for e in ev] == ["step_up"]
    b = store.block_state()
    assert (b.block_number, b.block_stake_ngn, b.block_trades_settled) == (2, Decimal("250"), 0)
    assert b.block_pnl_ngn == 0 and b.stepped_up
    for expected in ("300", "350", "400", "450", "500", "500"):
        _settle_n(store, ["10"] * 10)
        assert store.block_state().block_stake_ngn == Decimal(expected)
    assert store.block_state().block_stake_ngn <= Decimal("500")


def test_unprofitable_block_returns_to_base(store: LiveStore) -> None:
    _settle_n(store, ["50"] * 10)  # block 2 at 250
    ev = _settle_n(store, ["-10", "20"] + ["-10"] * 8)
    assert ev[-1].kind == "new_block"
    b = store.block_state()
    assert b.block_number == 3 and b.block_stake_ngn == Decimal("200")
    # exactly break-even is not profit
    _settle_n(store, ["10", "-10"] + ["0"] * 8)
    assert store.block_state().block_stake_ngn == Decimal("200")


def test_five_losses_after_step_up_disarms_and_resets(store: LiveStore) -> None:
    from edgetrader.exec.live_runner import LiveAutoTrader

    _settle_n(store, ["50"] * 10)
    assert store.block_state().block_stake_ngn == Decimal("250")
    ev = _settle_n(store, ["-250"] * 4)
    assert ev == []
    ev = _settle_n(store, ["-250"])
    assert [e.kind for e in ev] == ["auto_stop"]
    b = store.block_state()
    assert b.block_stake_ngn == Decimal("200") and b.consecutive_losses == 0
    t = LiveAutoTrader(store=store, live_allowed=True)
    assert t.current_stake == Decimal("200")


def test_five_losses_at_base_does_not_stop(store: LiveStore) -> None:
    ev = _settle_n(store, ["-200"] * 5)
    assert ev == []
    b = store.block_state()
    assert b.consecutive_losses == 5 and b.block_stake_ngn == Decimal("200")


def test_win_resets_loss_streak(store: LiveStore) -> None:
    _settle_n(store, ["-10", "-10", "-10"])
    assert store.block_state().consecutive_losses == 3
    _settle_n(store, ["5"])
    assert store.block_state().consecutive_losses == 0


def test_block_state_persists_across_restart(tmp_path: Path) -> None:
    p = tmp_path / "live.db"
    s = LiveStore(p)
    _settle_n(s, ["50"] * 10)
    _settle_n(s, ["-1", "-1"])
    s.close()
    b = LiveStore(p).block_state()
    assert b.block_number == 2 and b.block_stake_ngn == Decimal("250")
    assert b.block_trades_settled == 2 and b.consecutive_losses == 2


def test_stepped_stake_used_and_daily_caps_block(store: LiveStore) -> None:
    from edgetrader.exec.live_runner import LiveAutoTrader

    _settle_n(store, ["50"] * 10)
    t = LiveAutoTrader(store=store, live_allowed=True)
    assert t.current_stake == Decimal("250")
    assert reasons(store, stake=Decimal("500")) == []
    assert "STAKE_ABOVE_CAP" in reasons(store, stake=Decimal("501"))
    # 10 trades of 200 = 2000 spent, still allowed under the 20-trade / 5000 cap
    s2 = LiveStore(store.path.parent / "ten.db")
    for i in range(10):
        add(s2, f"t{i}")
    assert reasons(s2) == []
    # spend cap: 4800 spent + 250 stake exceeds 5000
    now = to_iso(utc_now())
    store.record_trade(
        {
            "market_id": "big",
            "window_start_utc": now,
            "day_utc": "2026-12-18",
            "outcome_id": "o",
            "side": "UP",
            "stake_ngn": "4800",
            "limit_price": "0.3",
            "status": "filled",
            "created_utc": now,
            "updated_utc": now,
            "settled": 1,
        }
    )
    assert "DAILY_SPEND_CAP" in reasons(store, stake=Decimal("250"))


def test_status_receipt_shows_block(store: LiveStore) -> None:
    from edgetrader.exec.live_runner import LiveAutoTrader

    _settle_n(store, ["50"] * 10)
    t = LiveAutoTrader(store=store, live_allowed=True)
    status = t.handle_command("/auto_status")
    assert "Block   #2" in status and "₦250" in status
    assert t.last_receipt is not None
    t.last_receipt()
