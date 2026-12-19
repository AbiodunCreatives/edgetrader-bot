"""Multi-user Telegram UX & stateful in-memory onboarding for Kairos.

* Any Telegram user can interact with @kairos15_bot.
* Plaintext Bayse API keys exist ONLY in an ephemeral in-memory dict during
  onboarding (with automatic TTL expiry) and are never logged or written to disk.
* Incoming key messages are immediately deleted via Telegram deleteMessage.
* Every user only ever sees their own connection, balance, stake, and trades.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from edgetrader.exec import receipts
from edgetrader.exec.crypto import KeyCipher, KeyCipherError
from edgetrader.exec.live_auto import (
    LOSS_STREAK_STOP,
    MAX_USER_STAKE_NGN,
    MIN_USER_STAKE_NGN,
    LiveStore,
    UserRecord,
)
from edgetrader.telegram.cards import DIVIDER, pre
from edgetrader.venue.bayse_trading import (
    BayseCredentials,
    BayseTradingClient,
    BayseTradingError,
    provision_api_keys_via_login,
    redact_secrets,
)

log = logging.getLogger("edgetrader.multi_user")

DEFAULT_CHART_URL = "https://kairos-dashboard-dun.vercel.app/chart"
ONBOARDING_TTL_S = 600.0
STAKE_PRESETS = (200, 500, 1000, 2000, 5000)

_KEY_LIKE = re.compile(r"\b(?:pk|sk)_[A-Za-z0-9_]{6,}|\b[0-9a-fA-F]{40,}\b")


@dataclass
class OnboardingState:
    step: str
    # steps: awaiting_public_key | awaiting_secret_key | awaiting_custom_stake
    #        | awaiting_email | awaiting_password
    started_monotonic: float
    public_key: str | None = None
    email: str | None = None


@dataclass
class BotReply:
    text: str
    reply_markup: dict[str, Any] | None = None
    image: Callable[[], bytes] | None = None
    caption: str = ""
    callback_toast: str = ""


ClientFactory = Callable[[BayseCredentials], BayseTradingClient]
LoginProvisioner = Callable[[str, str], BayseCredentials]

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def connect_choice_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "📧 Sign in with Bayse (Recommended)", "callback_data": "connect:login"}],
            [{"text": "🔑 Paste API Keys (Advanced)", "callback_data": "connect:keys"}],
            [{"text": "⬅️ Back", "callback_data": "menu"}],
        ]
    }


def _fmt_ngn(val: Decimal | float | int | None, signed: bool = False) -> str:
    if val is None:
        return "n/a"
    d = Decimal(str(val))
    if signed:
        sign = "+" if d > 0 else ("-" if d < 0 else "")
        return f"{sign}₦{abs(d):,.0f}"
    return f"₦{d:,.0f}"


def _fmt_ngn2(val: Decimal | None) -> str:
    if val is None:
        return "n/a"
    return f"₦{val:,.2f}"


def _parse_stake(raw: str) -> Decimal | None:
    cleaned = raw.strip().replace("₦", "").replace("NGN", "").replace("ngn", "")
    cleaned = cleaned.replace(",", "").replace(" ", "")
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not val.is_finite() or math.isnan(float(val)) or math.isinf(float(val)):
        return None
    return val


def _chart_url() -> str:
    return (os.environ.get("KAIROS_CHART_URL") or DEFAULT_CHART_URL).strip() or DEFAULT_CHART_URL


def main_menu_keyboard(user: UserRecord) -> dict[str, Any]:
    chart_btn: dict[str, Any] = {"text": "📈 15m Chart", "url": _chart_url()}
    if not user.is_connected:
        return {
            "inline_keyboard": [
                [{"text": "🔑 Connect Bayse", "callback_data": "connect"}],
                [
                    {"text": "💰 Set Stake", "callback_data": "stake"},
                    chart_btn,
                ],
            ]
        }
    toggle_btn = (
        {"text": "⏸ Pause", "callback_data": "trading:pause"}
        if user.enabled
        else {"text": "▶️ Start Trading", "callback_data": "trading:start"}
    )
    return {
        "inline_keyboard": [
            [toggle_btn, {"text": "💰 Set Stake", "callback_data": "stake"}],
            [
                {"text": "📊 Status", "callback_data": "status"},
                chart_btn,
            ],
            [
                {"text": "🔑 Update Keys", "callback_data": "connect"},
                {"text": "🗑 Disconnect", "callback_data": "disconnect"},
            ],
        ]
    }


def stake_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "₦200", "callback_data": "stake:200"},
                {"text": "₦500", "callback_data": "stake:500"},
                {"text": "₦1,000", "callback_data": "stake:1000"},
            ],
            [
                {"text": "₦2,000", "callback_data": "stake:2000"},
                {"text": "₦5,000", "callback_data": "stake:5000"},
            ],
            [
                {"text": "✏️ Custom Amount", "callback_data": "stake:custom"},
                {"text": "⬅️ Menu", "callback_data": "menu"},
            ],
        ]
    }


class MultiUserBot:
    """Handles Telegram commands, callbacks, and onboarding for all users."""

    def __init__(
        self,
        *,
        store: LiveStore,
        cipher: KeyCipher | None,
        admin_chat_ids: frozenset[int] = frozenset(),
        env_client: BayseTradingClient | None = None,
        client_factory: ClientFactory | None = None,
        login_provisioner: LoginProvisioner | None = None,
        live_allowed: bool = True,
        on_admin_arm: Callable[[bool], None] | None = None,
        on_admin_kill: Callable[[str], str] | None = None,
        on_admin_unkill: Callable[[], str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.cipher = cipher
        self.admin_chat_ids = admin_chat_ids
        self.env_client = env_client
        self.client_factory: ClientFactory = client_factory or (
            lambda creds: BayseTradingClient(creds)
        )
        self.login_provisioner: LoginProvisioner = login_provisioner or provision_api_keys_via_login
        self.live_allowed = live_allowed
        self._on_admin_arm = on_admin_arm
        self._on_admin_kill = on_admin_kill
        self._on_admin_unkill = on_admin_unkill
        self._clock = clock
        self.onboarding: dict[int, OnboardingState] = {}

    def is_admin(self, chat_id: int) -> bool:
        return chat_id in self.admin_chat_ids

    def client_for_user(self, user: UserRecord) -> BayseTradingClient | None:
        """Build an authenticated Bayse client in memory for user."""
        if user.use_env_keys:
            return self.env_client
        if not (user.encrypted_public_key and user.encrypted_secret_key):
            return None
        if self.cipher is None:
            raise KeyCipherError("KAIROS_ENCRYPTION_KEY is not configured")
        pub = self.cipher.decrypt(user.encrypted_public_key)
        sec = self.cipher.decrypt(user.encrypted_secret_key)
        return self.client_factory(BayseCredentials(pub, sec))

    def _live_balance(self, user: UserRecord) -> Decimal | None:
        if not user.is_connected:
            return None
        try:
            client = self.client_for_user(user)
            if client is None:
                return None
            return client.balances().get("NGN")
        except (BayseTradingError, KeyCipherError):
            return None

    def _prune_onboarding(self, chat_id: int) -> OnboardingState | None:
        state = self.onboarding.get(chat_id)
        if state is None:
            return None
        if self._clock() - state.started_monotonic > ONBOARDING_TTL_S:
            self.onboarding.pop(chat_id, None)
            return None
        return state

    def _welcome_reply(self, user: UserRecord, header: str = "KAIROS · 15M BTC AGENT") -> BotReply:
        bal = self._live_balance(user) if user.is_connected else None
        wins, losses, total_pnl, _ = self.store.user_stats(user.chat_id)
        conn_txt = "Connected ✅" if user.is_connected else "Not connected"
        state_txt = "ACTIVE 🟢" if (user.enabled and user.is_connected) else "PAUSED ⏸"
        lines = [
            header,
            DIVIDER,
            f"Bayse   {conn_txt}",
        ]
        if user.is_connected:
            lines.append(f"Balance {_fmt_ngn2(bal)}")
        lines += [
            f"Stake   {_fmt_ngn(user.stake_ngn)} / trade",
            f"Trading {state_txt}",
            f"Record  {wins}W / {losses}L · {_fmt_ngn(total_pnl, signed=True)}",
        ]
        if not user.is_connected:
            lines += ["", "Connect your Bayse API keys to start."]
        return BotReply(text=pre("\n".join(lines)), reply_markup=main_menu_keyboard(user))

    def _status_reply(self, user: UserRecord) -> BotReply:
        bal = self._live_balance(user) if user.is_connected else None
        wins, losses, total_pnl, _ = self.store.user_stats(user.chat_id)
        open_t = self.store.open_trades(chat_id=user.chat_id)
        pos_txt = (
            f"{open_t[0]['side']} {_fmt_ngn(Decimal(str(open_t[0]['stake_ngn'])))} "
            f"({open_t[0]['status']})"
            if open_t
            else "none"
        )
        conn_txt = "Connected" if user.is_connected else "Not connected"
        if self.store.kill_tripped():
            badge, tone, state_txt = "Killed", "red", "KILLED 🔴"
        elif user.enabled and user.is_connected:
            badge, tone, state_txt = "Active", "green", "ACTIVE 🟢"
        else:
            badge, tone, state_txt = "Paused", "slate", "PAUSED ⏸"

        lines = [
            "KAIROS · YOUR STATUS",
            DIVIDER,
            f"Bayse   {conn_txt}",
            f"Balance {_fmt_ngn2(bal)}" if user.is_connected else "Balance connect Bayse first",
            f"Stake   {_fmt_ngn(user.stake_ngn)} / trade",
            f"Trading {state_txt}",
            f"Open    {pos_txt}",
            f"Record  {wins}W / {losses}L · {_fmt_ngn(total_pnl, signed=True)}",
            f"Streak  {user.consecutive_losses}/{LOSS_STREAK_STOP} losses (auto-pause)",
            f"Day Cap {_fmt_ngn(user.daily_loss_cap_ngn)} daily loss max",
        ]
        rows = [
            ("Bayse", conn_txt),
            ("Balance", _fmt_ngn2(bal) if user.is_connected else "not connected"),
            ("Stake", f"{_fmt_ngn(user.stake_ngn)} / trade"),
            ("Open Trade", pos_txt),
            ("Record", f"{wins}W / {losses}L, {_fmt_ngn(total_pnl, signed=True)}"),
            ("Auto-Pause", f"{user.consecutive_losses}/{LOSS_STREAK_STOP} consecutive losses"),
        ]

        def img() -> bytes:
            return receipts.action_receipt(
                title="Account Status", badge=badge, tone=tone, rows=rows
            )

        return BotReply(
            text=pre("\n".join(lines)),
            reply_markup=main_menu_keyboard(user),
            image=img,
            caption="📊 Kairos account status",
        )

    def _start_connect(self, chat_id: int) -> BotReply:
        if self.cipher is None:
            return BotReply(
                text=pre(
                    "⚠️ KEY ENCRYPTION NOT READY\n"
                    "Server encryption key is not configured yet. Please try again later."
                )
            )
        self.onboarding.pop(chat_id, None)
        return BotReply(
            text=pre(
                "🔗 CONNECT YOUR BAYSE ACCOUNT\n"
                + DIVIDER
                + "\n📧 Sign in with Bayse: just use your Bayse email\n"
                "and password. Kairos creates its own API key for you.\n\n"
                "🔑 Paste API Keys: for advanced users who already\n"
                "have Bayse API keys."
            ),
            reply_markup=connect_choice_keyboard(),
        )

    def _start_login_connect(self, chat_id: int) -> BotReply:
        if self.cipher is None:
            return BotReply(text=pre("⚠️ Server encryption key is not configured."))
        self.onboarding[chat_id] = OnboardingState(
            step="awaiting_email", started_monotonic=self._clock()
        )
        return BotReply(
            text=pre(
                "📧 SIGN IN WITH BAYSE (1/2)\n" + DIVIDER + "\nType your Bayse email address.\n\n"
                "Your email and password messages are deleted\n"
                "immediately and never stored.\n"
                "Send /cancel anytime."
            )
        )

    def _start_key_connect(self, chat_id: int) -> BotReply:
        if self.cipher is None:
            return BotReply(
                text=pre(
                    "⚠️ KEY ENCRYPTION NOT READY\n"
                    "Server encryption key is not configured yet. Please try again later."
                )
            )
        self.onboarding[chat_id] = OnboardingState(
            step="awaiting_public_key", started_monotonic=self._clock()
        )
        return BotReply(
            text=pre(
                "🔑 CONNECT BAYSE ACCOUNT (1/2)\n"
                + DIVIDER
                + "\nPaste your Bayse PUBLIC KEY now.\n\n"
                "Your message will be deleted immediately\n"
                "for privacy. Send /cancel anytime."
            )
        )

    def _handle_onboarding_input(
        self,
        user: UserRecord,
        text: str,
        *,
        message_id: int | None,
        delete_message: Callable[[int, int], bool] | None,
    ) -> BotReply:
        state = self.onboarding.get(user.chat_id)
        assert state is not None
        stripped = text.strip()

        if state.step == "awaiting_email":
            if message_id is not None and delete_message is not None:
                delete_message(user.chat_id, message_id)
            if not _EMAIL_RE.match(stripped) or len(stripped) > 254:
                return BotReply(
                    text=pre(
                        "That doesn't look like an email address.\n"
                        "Type your Bayse email (e.g. name@example.com), or /cancel."
                    )
                )
            state.email = stripped
            state.step = "awaiting_password"
            state.started_monotonic = self._clock()
            return BotReply(
                text=pre(
                    "📧 SIGN IN WITH BAYSE (2/2)\n"
                    + DIVIDER
                    + "\nEmail received (message deleted).\n\n"
                    "Now type your Bayse password.\n"
                    "It will be deleted immediately and never stored.\n\n"
                    "Signed up with Google or Apple? Set a password\n"
                    'first with "Forgot Password" in the Bayse app.\n'
                    "Send /cancel anytime."
                )
            )

        if state.step == "awaiting_password":
            return self._finish_login(user, text.strip("\r\n"), message_id, delete_message)

        if state.step == "awaiting_public_key":
            if message_id is not None and delete_message is not None:
                delete_message(user.chat_id, message_id)
            if not stripped or " " in stripped or len(stripped) < 8:
                return BotReply(
                    text=pre(
                        "That doesn't look like a Bayse Public Key.\n"
                        "Paste your PUBLIC KEY (no spaces), or /cancel."
                    )
                )
            state.public_key = stripped
            state.step = "awaiting_secret_key"
            state.started_monotonic = self._clock()
            return BotReply(
                text=pre(
                    "🔑 CONNECT BAYSE ACCOUNT (2/2)\n"
                    + DIVIDER
                    + "\nPublic key received (message deleted).\n\n"
                    "Now paste your Bayse SECRET KEY.\n"
                    "It will also be deleted immediately.\n"
                    "Send /cancel anytime."
                )
            )

        if state.step == "awaiting_secret_key":
            if message_id is not None and delete_message is not None:
                delete_message(user.chat_id, message_id)
            pub = state.public_key or ""
            sec = stripped
            # Always clear plaintext keys from memory immediately.
            self.onboarding.pop(user.chat_id, None)
            if not sec or " " in sec or len(sec) < 8:
                return BotReply(
                    text=pre("Invalid secret key format. Tap Connect Bayse to try again."),
                    reply_markup=main_menu_keyboard(user),
                )
            if self.cipher is None:
                return BotReply(text=pre("⚠️ Server encryption key is not configured."))
            # Live credential verification against Bayse API before persisting.
            try:
                client = self.client_factory(BayseCredentials(pub, sec))
                balances = client.balances()
            except BayseTradingError as exc:
                reason = redact_secrets(str(exc))[:140]
                return BotReply(
                    text=pre(
                        "❌ BAYSE KEY VERIFICATION FAILED\n"
                        + DIVIDER
                        + f"\n{reason}\n\nKeys were NOT saved. Tap Connect Bayse to retry."
                    ),
                    reply_markup=main_menu_keyboard(user),
                )
            except Exception:
                return BotReply(
                    text=pre(
                        "❌ BAYSE KEY VERIFICATION FAILED\n"
                        "Could not verify credentials with Bayse. Keys were NOT saved."
                    ),
                    reply_markup=main_menu_keyboard(user),
                )
            updated = self._save_credentials(user.chat_id, BayseCredentials(pub, sec))
            ngn_bal = balances.get("NGN")
            return BotReply(
                text=pre(
                    "✅ BAYSE CONNECTED\n"
                    + DIVIDER
                    + f"\nBalance {_fmt_ngn2(ngn_bal)}"
                    + f"\nStake   {_fmt_ngn(updated.stake_ngn)} / trade"
                    + "\nTrading PAUSED (tap Start Trading when ready)"
                ),
                reply_markup=main_menu_keyboard(updated),
            )

        if state.step == "awaiting_custom_stake":
            self.onboarding.pop(user.chat_id, None)
            return self._apply_stake(user, stripped)

        self.onboarding.pop(user.chat_id, None)
        return self._welcome_reply(user)

    def _save_credentials(self, chat_id: int, creds: BayseCredentials) -> UserRecord:
        assert self.cipher is not None
        return self.store.set_user_keys(
            chat_id,
            self.cipher.encrypt(creds.public_key),
            self.cipher.encrypt(creds.secret_key),
        )

    def _finish_login(
        self,
        user: UserRecord,
        password: str,
        message_id: int | None,
        delete_message: Callable[[int, int], bool] | None,
    ) -> BotReply:
        # Delete the password message BEFORE any network call.
        if message_id is not None and delete_message is not None:
            delete_message(user.chat_id, message_id)
        state = self.onboarding.get(user.chat_id)
        email = (state.email if state is not None else None) or ""
        try:
            if not password or not email:
                return BotReply(
                    text=pre("Password was empty. Tap Connect Bayse to try again."),
                    reply_markup=main_menu_keyboard(user),
                )
            if self.cipher is None:
                return BotReply(text=pre("⚠️ Server encryption key is not configured."))
            try:
                creds = self.login_provisioner(email, password)
            except BayseTradingError as exc:
                return BotReply(
                    text=pre(
                        "❌ BAYSE SIGN-IN FAILED\n"
                        + DIVIDER
                        + f"\n{redact_secrets(str(exc))[:260]}"
                        + "\n\nNothing was saved. Tap Connect Bayse to retry."
                    ),
                    reply_markup=connect_choice_keyboard(),
                )
            except Exception:
                return BotReply(
                    text=pre(
                        "❌ BAYSE SIGN-IN FAILED\nCould not sign in to Bayse right now.\n"
                        "Nothing was saved. Tap Connect Bayse to retry."
                    ),
                    reply_markup=connect_choice_keyboard(),
                )
            try:
                balances = self.client_factory(creds).balances()
            except Exception:
                return BotReply(
                    text=pre(
                        "❌ BAYSE VERIFICATION FAILED\n"
                        "The new Kairos key could not read your balance.\n"
                        "Nothing was saved. Tap Connect Bayse to retry."
                    ),
                    reply_markup=connect_choice_keyboard(),
                )
            updated = self._save_credentials(user.chat_id, creds)
            return BotReply(
                text=pre(
                    "✅ BAYSE CONNECTED\n"
                    + DIVIDER
                    + f"\nBalance {_fmt_ngn2(balances.get('NGN'))}"
                    + f"\nStake   {_fmt_ngn(updated.stake_ngn)} / trade"
                    + "\nTrading PAUSED (tap Start Trading when ready)"
                ),
                reply_markup=main_menu_keyboard(updated),
            )
        finally:
            # Email + password never linger in memory, even on error.
            self.onboarding.pop(user.chat_id, None)
            email = ""
            password = ""

    def _apply_stake(self, user: UserRecord, raw: str) -> BotReply:
        val = _parse_stake(raw)
        if val is None or val < MIN_USER_STAKE_NGN or val > MAX_USER_STAKE_NGN:
            return BotReply(
                text=pre(
                    f"Invalid stake. Enter a number between "
                    f"{_fmt_ngn(MIN_USER_STAKE_NGN)} and {_fmt_ngn(MAX_USER_STAKE_NGN)}."
                ),
                reply_markup=stake_keyboard(),
            )
        updated = self.store.set_user_stake(user.chat_id, val)
        return BotReply(
            text=pre(
                "✅ STAKE UPDATED\n"
                + DIVIDER
                + f"\nStake   {_fmt_ngn(updated.stake_ngn)} / trade"
                + f"\nDay Cap {_fmt_ngn(updated.daily_loss_cap_ngn)} daily loss max"
            ),
            reply_markup=main_menu_keyboard(updated),
            callback_toast=f"Stake set to {_fmt_ngn(updated.stake_ngn)}",
        )

    def _start_trading(self, user: UserRecord) -> BotReply:
        if not user.is_connected:
            return BotReply(
                text=pre("Connect your Bayse account first before starting trading."),
                reply_markup=main_menu_keyboard(user),
                callback_toast="Connect Bayse first",
            )
        if self.store.kill_tripped():
            return BotReply(
                text=pre("🔴 Trading is currently halted by the global kill switch."),
                reply_markup=main_menu_keyboard(user),
            )
        if not self.live_allowed:
            return BotReply(
                text=pre("⚠️ Live trading gate is currently closed on the server."),
                reply_markup=main_menu_keyboard(user),
            )
        updated = self.store.set_user_enabled(user.chat_id, True)
        if self.is_admin(user.chat_id) and self._on_admin_arm is not None:
            self._on_admin_arm(True)
        return BotReply(
            text=pre(
                "🟢 TRADING ACTIVE\n"
                + DIVIDER
                + f"\nStake      {_fmt_ngn(updated.stake_ngn)} / trade"
                + "\nMax Open   1 trade at a time"
                + f"\nAuto-Pause {LOSS_STREAK_STOP} consecutive losses"
                + f"\nDaily Cap  {_fmt_ngn(updated.daily_loss_cap_ngn)} max daily loss"
                + "\nSizing     Fixed (no martingale)"
            ),
            reply_markup=main_menu_keyboard(updated),
            callback_toast="Trading started",
        )

    def _pause_trading(self, user: UserRecord) -> BotReply:
        updated = self.store.set_user_enabled(user.chat_id, False)
        if self.is_admin(user.chat_id) and self._on_admin_arm is not None:
            self._on_admin_arm(False)
        return BotReply(
            text=pre("⏸ TRADING PAUSED\nNo new orders will be placed for your account."),
            reply_markup=main_menu_keyboard(updated),
            callback_toast="Trading paused",
        )

    def _disconnect(self, user: UserRecord) -> BotReply:
        self.onboarding.pop(user.chat_id, None)
        updated = self.store.clear_user_keys(user.chat_id)
        if self.is_admin(user.chat_id) and self._on_admin_arm is not None:
            self._on_admin_arm(False)
        return BotReply(
            text=pre(
                "🗑 BAYSE DISCONNECTED\n"
                "Your encrypted API keys have been wiped and trading is paused."
            ),
            reply_markup=main_menu_keyboard(updated),
            callback_toast="Keys wiped",
        )

    def handle_message(
        self,
        chat_id: int,
        text: str,
        *,
        username: str | None = None,
        first_name: str | None = None,
        message_id: int | None = None,
        delete_message: Callable[[int, int], bool] | None = None,
    ) -> BotReply:
        user = self.store.upsert_user(chat_id, username=username, first_name=first_name)
        stripped = text.strip()
        if not stripped:
            return self._welcome_reply(user)

        lower_first = stripped.split()[0].lower().split("@", 1)[0]
        if lower_first == "/cancel":
            self.onboarding.pop(chat_id, None)
            return BotReply(
                text=pre("Cancelled."),
                reply_markup=main_menu_keyboard(user),
            )

        # Active onboarding step takes precedence unless user issued a slash command.
        active = self._prune_onboarding(chat_id)
        if active is not None and not stripped.startswith("/"):
            return self._handle_onboarding_input(
                user, stripped, message_id=message_id, delete_message=delete_message
            )

        # Scrub stray API keys pasted outside /connect onboarding.
        if not stripped.startswith("/") and _KEY_LIKE.search(stripped):
            if message_id is not None and delete_message is not None:
                delete_message(chat_id, message_id)
            return BotReply(
                text=pre(
                    "For your security, that message was deleted.\n"
                    "Tap 🔑 Connect Bayse (or send /connect) to link your keys safely."
                ),
                reply_markup=main_menu_keyboard(user),
            )

        parts = stripped.split()
        cmd = parts[0].lower().split("@", 1)[0]
        args = [a.lower() for a in parts[1:]]

        if cmd in ("/start", "/menu", "/help"):
            self.onboarding.pop(chat_id, None)
            return self._welcome_reply(user)

        if cmd == "/connect":
            return self._start_connect(chat_id)

        if cmd == "/stake":
            self.onboarding.pop(chat_id, None)
            if len(parts) >= 2:
                return self._apply_stake(user, " ".join(parts[1:]))
            return BotReply(
                text=pre(
                    f"💰 SET STAKE PER TRADE\n{DIVIDER}\n"
                    f"Current: {_fmt_ngn(user.stake_ngn)}\n"
                    f"Range: {_fmt_ngn(MIN_USER_STAKE_NGN)} – {_fmt_ngn(MAX_USER_STAKE_NGN)}\n\n"
                    "Pick a preset or tap Custom Amount:"
                ),
                reply_markup=stake_keyboard(),
            )

        if cmd in ("/start_trading", "/resume"):
            return self._start_trading(user)

        if cmd in ("/pause", "/stop_trading"):
            return self._pause_trading(user)

        if cmd in ("/status", "/auto_status", "/balance"):
            return self._status_reply(user)

        if cmd == "/disconnect":
            return self._disconnect(user)

        # Admin-only legacy commands
        if cmd == "/auto":
            if not self.is_admin(chat_id):
                return BotReply(
                    text=pre("Use /start_trading or /pause to control your account."),
                    reply_markup=main_menu_keyboard(user),
                )
            if args == ["on"]:
                return self._start_trading(user)
            if args == ["off"]:
                return self._pause_trading(user)
            return self._status_reply(user)

        if cmd == "/kill":
            if not self.is_admin(chat_id):
                return BotReply(text=pre("Admin only command."))
            reason = " ".join(parts[1:]) or "manual kill from Telegram"
            if self._on_admin_kill is not None:
                return BotReply(text=pre(self._on_admin_kill(reason)))
            self.store.trip_kill(reason)
            return BotReply(text=pre(f"🔴 KILL SWITCH TRIPPED\nReason: {reason}"))

        if cmd == "/unkill":
            if not self.is_admin(chat_id):
                return BotReply(text=pre("Admin only command."))
            if args != ["confirm"]:
                return BotReply(text=pre("Not cleared. Send exactly:\n/unkill confirm"))
            if self._on_admin_unkill is not None:
                return BotReply(text=pre(self._on_admin_unkill()))
            self.store.clear_kill()
            return BotReply(text=pre("🟢 KILL SWITCH CLEAR"))

        return self._welcome_reply(user, header="Unknown command · KAIROS MENU")

    def handle_callback(
        self,
        chat_id: int,
        data: str,
        *,
        username: str | None = None,
        first_name: str | None = None,
    ) -> BotReply:
        user = self.store.upsert_user(chat_id, username=username, first_name=first_name)
        if data == "menu":
            self.onboarding.pop(chat_id, None)
            return self._welcome_reply(user)
        if data == "connect":
            return self._start_connect(chat_id)
        if data == "connect:login":
            return self._start_login_connect(chat_id)
        if data == "connect:keys":
            return self._start_key_connect(chat_id)
        if data == "stake":
            self.onboarding.pop(chat_id, None)
            return BotReply(
                text=pre(
                    f"💰 SET STAKE PER TRADE\n{DIVIDER}\n"
                    f"Current: {_fmt_ngn(user.stake_ngn)}\n"
                    f"Range: {_fmt_ngn(MIN_USER_STAKE_NGN)} – {_fmt_ngn(MAX_USER_STAKE_NGN)}"
                ),
                reply_markup=stake_keyboard(),
            )
        if data == "stake:custom":
            self.onboarding[chat_id] = OnboardingState(
                step="awaiting_custom_stake", started_monotonic=self._clock()
            )
            return BotReply(
                text=pre(
                    f"✏️ CUSTOM STAKE\n"
                    f"Type any NGN amount between {_fmt_ngn(MIN_USER_STAKE_NGN)} "
                    f"and {_fmt_ngn(MAX_USER_STAKE_NGN)} (or /cancel)."
                )
            )
        if data.startswith("stake:"):
            return self._apply_stake(user, data.split(":", 1)[1])
        if data == "trading:start":
            return self._start_trading(user)
        if data == "trading:pause":
            return self._pause_trading(user)
        if data == "status":
            return self._status_reply(user)
        if data == "disconnect":
            return self._disconnect(user)
        return self._welcome_reply(user)
