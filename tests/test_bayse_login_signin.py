"""Email/password Bayse sign-in that mints a Kairos API key (no network)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from edgetrader.exec.crypto import KeyCipher
from edgetrader.exec.live_auto import LiveStore
from edgetrader.exec.multi_user import MultiUserBot
from edgetrader.venue.bayse_trading import (
    BayseCredentials,
    BayseTradingError,
    provision_api_keys_via_login,
)

EMAIL = "alice@example.com"
PASSWORD = "Sup3r Secret!pw"
TOKEN = "session-token-abcdef"
DEVICE = "device-123"
PK = "pk_live_minted_public"
SK = "sk_live_minted_secret"


class Recorder:
    def __init__(self, login: httpx.Response, create: httpx.Response | None = None) -> None:
        self.login = login
        self.create = create
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/v1/user/login":
            return self.login
        assert request.url.path == "/v1/user/me/api-keys"
        assert self.create is not None
        return self.create


def _provision(rec: Recorder) -> BayseCredentials:
    return provision_api_keys_via_login(EMAIL, PASSWORD, transport=httpx.MockTransport(rec))


@pytest.mark.parametrize("wrapped", [False, True])
def test_provision_success_top_level_and_wrapped(wrapped: bool) -> None:
    login_body: dict[str, Any] = {"token": TOKEN, "deviceId": DEVICE, "userId": "u1"}
    key_body: dict[str, Any] = {"id": "k1", "name": "n", "publicKey": PK, "secretKey": SK}
    if wrapped:
        login_body, key_body = {"data": login_body}, {"data": key_body}
    rec = Recorder(httpx.Response(200, json=login_body), httpx.Response(201, json=key_body))
    creds = _provision(rec)
    assert creds.public_key == PK and creds.secret_key == SK
    login_req, create_req = rec.requests
    assert json.loads(login_req.content) == {"email": EMAIL, "password": PASSWORD}
    assert create_req.headers["x-auth-token"] == TOKEN
    assert create_req.headers["x-device-id"] == DEVICE
    name = json.loads(create_req.content)["name"]
    assert name.startswith("Kairos Bot ") and len(name) > len("Kairos Bot ")


def test_provision_401_mentions_social_login_and_hides_secrets() -> None:
    rec = Recorder(httpx.Response(401, json={"message": f"bad {PASSWORD} {EMAIL}"}))
    with pytest.raises(BayseTradingError) as ei:
        _provision(rec)
    msg = str(ei.value)
    assert "Forgot Password" in msg and "Google or Apple" in msg
    assert PASSWORD not in msg and EMAIL not in msg
    assert len(rec.requests) == 1


def test_provision_429_mentions_two_minute_limit() -> None:
    rec = Recorder(httpx.Response(429, json={"message": "Too many"}))
    with pytest.raises(BayseTradingError, match="2 minutes"):
        _provision(rec)


@pytest.mark.parametrize("status", [500, 502])
def test_provision_5xx_is_safe(status: int) -> None:
    rec = Recorder(httpx.Response(status, text=f"oops {PASSWORD}"))
    with pytest.raises(BayseTradingError) as ei:
        _provision(rec)
    assert PASSWORD not in str(ei.value)


def test_provision_network_error_is_safe() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"down {PASSWORD}")

    with pytest.raises(BayseTradingError) as ei:
        provision_api_keys_via_login(EMAIL, PASSWORD, transport=httpx.MockTransport(boom))
    assert PASSWORD not in str(ei.value)


def test_provision_key_creation_failure_and_missing_fields() -> None:
    ok_login = httpx.Response(200, json={"token": TOKEN, "deviceId": DEVICE})
    rec = Recorder(ok_login, httpx.Response(403, json={"secretKey": SK}))
    with pytest.raises(BayseTradingError) as ei:
        _provision(rec)
    assert SK not in str(ei.value)
    rec2 = Recorder(ok_login, httpx.Response(200, json={"publicKey": PK}))
    with pytest.raises(BayseTradingError):
        _provision(rec2)
    rec3 = Recorder(httpx.Response(200, json={"token": TOKEN}))
    with pytest.raises(BayseTradingError):
        _provision(rec3)


# --- Telegram flow ---------------------------------------------------------

USER = 5550001


class FakeClient:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def balances(self) -> dict[str, Decimal]:
        if self.fail:
            raise BayseTradingError("HTTP 401")
        return {"NGN": Decimal("7500.25")}


def _bot(
    tmp_path: Path,
    provisioner: Any,
    *,
    verify_fail: bool = False,
) -> tuple[MultiUserBot, KeyCipher, LiveStore]:
    store = LiveStore(tmp_path / "live.db")
    cipher = KeyCipher(KeyCipher.generate_key())
    bot = MultiUserBot(
        store=store,
        cipher=cipher,
        client_factory=lambda creds: FakeClient(verify_fail),  # type: ignore[arg-type,return-value]
        login_provisioner=provisioner,
    )
    return bot, cipher, store


def _deleter(deleted: list[tuple[int, int]], events: list[str]) -> Any:
    def delete(c: int, m: int) -> bool:
        deleted.append((c, m))
        events.append(f"delete:{m}")
        return True

    return delete


def _buttons(reply: Any) -> list[str]:
    if reply.reply_markup is None:
        return []
    return [
        b.get("callback_data") or b["text"]
        for row in reply.reply_markup["inline_keyboard"]
        for b in row
    ]


def test_connect_shows_chooser(tmp_path: Path) -> None:
    bot, _, store = _bot(tmp_path, lambda e, p: BayseCredentials(PK, SK))
    r = bot.handle_message(USER, "/connect")
    assert _buttons(r) == ["connect:login", "connect:keys", "menu"]
    r2 = bot.handle_callback(USER, "connect")
    assert "connect:login" in _buttons(r2)
    keys = bot.handle_callback(USER, "connect:keys")
    assert "(1/2)" in keys.text and "PUBLIC KEY" in keys.text
    assert bot.onboarding[USER].step == "awaiting_public_key"
    store.close()


def test_login_flow_deletes_messages_and_saves_encrypted_keys(tmp_path: Path) -> None:
    deleted: list[tuple[int, int]] = []
    events: list[str] = []
    calls: list[tuple[str, str]] = []

    def provisioner(email: str, password: str) -> BayseCredentials:
        events.append("bayse")
        calls.append((email, password))
        return BayseCredentials(PK, SK)

    bot, cipher, store = _bot(tmp_path, provisioner)
    delete = _deleter(deleted, events)
    bot.handle_callback(USER, "connect:login")
    assert bot.onboarding[USER].step == "awaiting_email"

    bad = bot.handle_message(USER, "not-an-email", message_id=1, delete_message=delete)
    assert "doesn't look like an email" in bad.text
    assert bot.onboarding[USER].step == "awaiting_email"

    r_email = bot.handle_message(USER, EMAIL, message_id=2, delete_message=delete)
    assert "password" in r_email.text.lower()
    assert bot.onboarding[USER].step == "awaiting_password"

    done = bot.handle_message(USER, PASSWORD, message_id=3, delete_message=delete)
    assert (USER, 1) in deleted and (USER, 2) in deleted and (USER, 3) in deleted
    assert events.index("delete:3") < events.index("bayse")
    assert calls == [(EMAIL, PASSWORD)]
    assert USER not in bot.onboarding
    assert "BAYSE CONNECTED" in done.text and "₦7,500.25" in done.text
    btns = _buttons(done)
    assert "stake" in btns and "trading:start" in btns

    user = store.get_user(USER)
    assert user is not None and user.is_connected and not user.enabled
    assert user.encrypted_public_key is not None and PK not in user.encrypted_public_key
    assert cipher.decrypt(user.encrypted_public_key) == PK
    assert cipher.decrypt(str(user.encrypted_secret_key)) == SK
    dump = "\n".join(store.conn.iterdump())
    assert PASSWORD not in dump and EMAIL not in dump and PK not in dump
    store.close()


def test_login_failure_clears_state_and_saves_nothing(tmp_path: Path) -> None:
    deleted: list[tuple[int, int]] = []

    def provisioner(email: str, password: str) -> BayseCredentials:
        raise BayseTradingError("Bayse allows 1 sign-in per 2 minutes for each email.")

    bot, _, store = _bot(tmp_path, provisioner)
    delete = _deleter(deleted, [])
    bot.handle_callback(USER, "connect:login")
    bot.handle_message(USER, EMAIL, message_id=5, delete_message=delete)
    r = bot.handle_message(USER, PASSWORD, message_id=6, delete_message=delete)
    assert (USER, 6) in deleted
    assert "SIGN-IN FAILED" in r.text and "2 minutes" in r.text
    assert USER not in bot.onboarding
    user = store.get_user(USER)
    assert user is not None and not user.is_connected
    store.close()


def test_login_minted_key_failing_verification_is_not_saved(tmp_path: Path) -> None:
    bot, _, store = _bot(tmp_path, lambda e, p: BayseCredentials(PK, SK), verify_fail=True)
    bot.handle_callback(USER, "connect:login")
    bot.handle_message(USER, EMAIL)
    r = bot.handle_message(USER, PASSWORD)
    assert "VERIFICATION FAILED" in r.text
    assert USER not in bot.onboarding
    user = store.get_user(USER)
    assert user is not None and not user.is_connected
    store.close()


def test_cancel_during_login_clears_email(tmp_path: Path) -> None:
    bot, _, store = _bot(tmp_path, lambda e, p: BayseCredentials(PK, SK))
    bot.handle_callback(USER, "connect:login")
    bot.handle_message(USER, EMAIL)
    bot.handle_message(USER, "/cancel")
    assert USER not in bot.onboarding
    store.close()
