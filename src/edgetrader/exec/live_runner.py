"""Live NGN 200 auto-trader runner with Telegram controls.

Starts DISARMED. Places a real order only when ALL of these hold:
TRADING_MODE=live, --i-understand-real-money, Bayse credentials present, armed
via /auto on, kill switch clear, and every hard limit in exec/live_auto.py.
Without the live gate it runs in dry-run: signals are logged, nothing is sent
to Bayse's order endpoints.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from edgetrader.data.btc_feeds import check_disagreement, default_feeds
from edgetrader.exec import receipts
from edgetrader.exec.crypto import KeyCipher, KeyCipherError
from edgetrader.exec.live_auto import (
    BASE_STAKE_NGN,
    HARD_MAX_STAKE_NGN,
    HARD_DAILY_MAX_TRADES,
    HARD_DAILY_SPEND_NGN,
    LOSS_STREAK_STOP,
    BlockEvent,
    Candidate,
    LiveStore,
    UserRecord,
    capped_limit_price,
    check_live_gate,
    choose_candidate,
    clamp_stake,
    risk_block_reasons,
    stake_ngn,
    user_risk_block_reasons,
    window_close,
)
from edgetrader.exec.multi_user import ClientFactory, MultiUserBot
from edgetrader.math.fees import bayse_taker_fee
from edgetrader.model.baseline import (
    PricePoint,
    baseline_probability,
    ewma_sigma_per_sqrt_second,
)
from edgetrader.telegram.bot import TelegramClient, TelegramConfig, redact
from edgetrader.telegram.cards import DIVIDER, pre
from edgetrader.timeutil import parse_iso, to_iso, utc_now
from edgetrader.venue.bayse import BaysePublicClient
from edgetrader.venue.bayse_trading import (
    BayseCredentials,
    BayseTradingClient,
    BayseTradingError,
    build_limit_buy,
    extract_order_id,
    filled_shares_of,
    redact_secrets,
    unwrap_order,
)

log = logging.getLogger("edgetrader.live_auto")

RECORDER_DB = Path("/workspace/edgetrader-data/bayse_btc15m.db")
DEFAULT_LIVE_DB = Path("/workspace/edgetrader-data/kairos_live_auto.db")
POLL_S = 5.0
VOL_LOOKBACK_S = 1800
# Daily session: stop trading at 05:00 UTC (06:00 WAT). Target 10 trades per session.
DAILY_CUTOFF_HOUR_UTC = 5   # 06:00 WAT = 05:00 UTC
DAILY_TRADE_TARGET = 10
# Max ask allowed under quota pressure (still +EV: EV > 0 for p=0.486, ask≤0.437)
QUOTA_MAX_ASK = Decimal("0.437")
ORDER_EXPIRY_BEFORE_CLOSE_S = 90
# Bayse rejects GTD orders whose expiresAt is < 2 min ahead (HTTP 400); add 10s buffer.
MIN_GTD_EXPIRY_LEAD_S = 130
ORDER_MATCH_WINDOW_S = 120  # Bayse order createdAt must be within 2 min of our record
UNMATCHED_GRACE_S = 300  # close an order-less trade 5 min after its window closes
CLOSED_UNFILLED = ("cancelled", "expired", "rejected")

_KEY_LIKE = re.compile(r"\b(?:pk|sk)_[A-Za-z0-9_]{6,}|\b[0-9a-fA-F]{40,}\b")

KEY_WARNING = (
    "Please do not paste API keys or secrets in Telegram. "
    "Delete that message, rotate the key if it was real, and store Bayse keys "
    "only in the Grok Bot Vault."
)

HELP = "\n".join(
    [
        "KAIROS · LIVE AUTO (₦200)",
        DIVIDER,
        "/auto on      arm (live gate required)",
        "/auto off     disarm",
        "/kill         emergency stop (persistent)",
        "/balance      Bayse NGN/USD balance",
        "/auto_status  state, daily spend, limits",
        "/help         this list",
        "",
        "Never send API keys here.",
    ]
)


def naira(x: object) -> str:
    return "n/a" if x is None else f"₦{Decimal(str(x)):,.0f}"


def cents(x: object) -> str:
    if x is None:
        return "n/a"
    return f"{Decimal(str(x)) * 100:.1f}".rstrip("0").rstrip(".") + "¢"


def ngn2(x: object, symbol: str) -> str:
    return "n/a" if x is None else f"{symbol}{Decimal(str(x)):,.2f}"


def pct(x: object, signed: bool = False) -> str:
    if x is None:
        return "n/a"
    v = float(str(x)) * 100
    return f"{v:+.1f}%" if signed else f"{v:.1f}%"


def order_card(t: Mapping[str, Any], dry: bool) -> str:
    head = "🧪 DRY RUN · WOULD BUY" if dry else "🔵 LIVE ORDER PLACED"
    return "\n".join(
        [
            f"{head} {t['side']}",
            "KAIROS · BTC 15m · ₦ auto",
            "",
            f"Stake  {naira(t['stake_ngn'])}",
            f"Limit  {cents(t['limit_price'])} (max)",
            f"Model  {pct(t.get('model_p'))}",
            f"Edge   {pct(t.get('edge'), signed=True)} net",
            "",
            DIVIDER,
            f"Order  {str(t.get('order_id') or 'n/a')[:8]}",
            f"Status {t.get('status')}",
            "Limit capped below model %",
        ]
    )


def settle_card(t: Mapping[str, Any]) -> str:
    pnl = t.get("pnl_ngn")
    won = pnl is not None and Decimal(str(pnl)) >= 0
    sign = "+" if won else "-"
    head = f"{'🟢 SETTLED WIN' if won else '🔴 SETTLED LOSS'} · {t['side']}"
    pnl_txt = "n/a" if pnl is None else f"{sign}₦{abs(Decimal(str(pnl))):,.0f}"
    return "\n".join(
        [
            head,
            "KAIROS · BTC 15m · ₦ auto",
            "",
            f"Stake  {naira(t['stake_ngn'])}",
            f"Payout {naira(t.get('payout_ngn'))}",
            f"P&L    {pnl_txt}",
        ]
    )


class Notice:
    """An outbox item: the existing text card plus an optional PNG receipt renderer."""

    def __init__(
        self,
        text: str,
        image: Callable[[], bytes] | None,
        caption: str,
        *,
        chat_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        self.text = text
        self.image = image
        self.caption = caption
        self.chat_id = chat_id
        self.reply_markup = reply_markup


def _render(fn: Callable[[], bytes]) -> bytes | None:
    try:
        return fn()
    except Exception as exc:  # never let a drawing error block a notification
        log.warning("receipt render failed: %s", type(exc).__name__)
        return None


def send_receipt(
    tg: Any,
    chat_id: int,
    text: str,
    image: Callable[[], bytes] | None,
    caption: str,
    token: str | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    """Send the PNG receipt when possible, otherwise fall back to the text message."""
    png = _render(image) if image is not None else None
    send_photo = getattr(tg, "send_photo", None)
    if png is not None and callable(send_photo):
        try:
            if reply_markup is not None:
                send_photo(chat_id, png, caption, reply_markup=reply_markup)
            else:
                send_photo(chat_id, png, caption)
            return
        except Exception as exc:
            log.warning("sendPhoto failed, falling back to text: %s", redact(str(exc), token))
    if reply_markup is not None:
        tg.send_message(chat_id, text, reply_markup=reply_markup)
    else:
        tg.send_message(chat_id, text)


def _order_notice(row: Mapping[str, Any], dry: bool) -> Notice:
    def image() -> bytes:
        return receipts.buy_receipt(
            side=str(row["side"]),
            limit_price=row["limit_price"],
            stake_ngn=row["stake_ngn"],
            model_p=row.get("model_p"),
            edge=row.get("edge"),
            order_id=row.get("order_id"),
            status=row.get("status"),
            dry_run=dry,
            created=row.get("created_utc"),
        )

    head = "🧪 Kairos dry run · would buy" if dry else "🔵 Kairos buy order placed"
    return Notice(order_card(row, dry), image, f"{head} · {row['side']}")


def _settle_notice(
    t: Mapping[str, Any],
    *,
    filled_shares: Decimal,
    spent: Decimal,
    winner: str | None,
    settled_at: datetime,
) -> Notice:
    pnl = Decimal(str(t.get("pnl_ngn") or 0))
    won = pnl >= 0
    avg = spent / filled_shares / Decimal(100) if filled_shares > 0 else t.get("limit_price")

    def image() -> bytes:
        return receipts.settlement_receipt(
            side=str(t["side"]),
            won=won,
            avg_price=avg,
            shares=filled_shares,
            cost_ngn=spent,
            payout_ngn=t.get("payout_ngn"),
            pnl_ngn=pnl,
            event_outcome=("Yes" if str(winner).upper() == "UP" else "No") if winner else None,
            order_id=t.get("order_id"),
            settled_at=settled_at,
        )

    cap = f"{'🟢 Kairos settled · Won' if won else '🔴 Kairos settled · Lost'} · {t['side']}"
    return Notice(settle_card(t), image, cap)


def _block_notice(ev: BlockEvent) -> Notice:
    pnl = ev.completed_pnl_ngn
    pnl_txt = ("+" if pnl >= 0 else "-") + naira(abs(pnl))
    record = f"{ev.completed_wins}W / {ev.completed_losses}L · {pnl_txt}"
    if ev.kind == "auto_stop":
        title, badge, tone = "5-Loss Auto-Stop", "Auto-Stopped", "red"
        rows = [
            ("Reason", f"{LOSS_STREAK_STOP} losses in a row after step-up"),
            ("Status", "Auto-disarmed · paused"),
            ("Stake", f"{naira(ev.old_stake_ngn)} → {naira(ev.new_stake_ngn)}"),
            ("Block", f"#{ev.completed_block} · {record}"),
            ("Re-arm", "Send /auto on (₦200 stake)"),
        ]
        text = (
            f"🛑 5-LOSS AUTO-STOP\n{LOSS_STREAK_STOP} consecutive losses after stepping up. "
            f"Auto-trading paused; stake back to {naira(ev.new_stake_ngn)}. "
            "Send /auto on to re-arm."
        )
        caption = "🛑 Kairos auto-stopped after 5 losses in a row"
    elif ev.kind == "step_up":
        title, badge, tone = "Step-Up · New Block", "Step-Up", "green"
        stake_txt = f"{naira(ev.old_stake_ngn)} → {naira(ev.new_stake_ngn)}"
        rows = [
            (f"Block #{ev.completed_block} Result", record),
            ("New Block", f"#{ev.new_block} · 0 / 10 settled"),
            ("Stake", stake_txt + (" (max)" if ev.at_ceiling else "")),
            ("Stop Rule", f"{LOSS_STREAK_STOP} losses in a row → pause"),
        ]
        text = f"🟢 STEP-UP\nBlock #{ev.completed_block} profitable ({record}). "
        text += f"Block #{ev.new_block} starts at {naira(ev.new_stake_ngn)} per trade."
        caption = f"🟢 Kairos step-up · Block #{ev.new_block} at {naira(ev.new_stake_ngn)}/trade"
    else:
        title, badge, tone = "New Block", "New Block", "slate"
        rows = [
            (f"Block #{ev.completed_block} Result", record),
            ("New Block", f"#{ev.new_block} · 0 / 10 settled"),
            ("Stake", f"Stays at {naira(ev.new_stake_ngn)}"),
        ]
        text = f"NEW BLOCK\nBlock #{ev.completed_block} finished {record}. "
        text += f"Block #{ev.new_block} starts at {naira(ev.new_stake_ngn)} per trade."
        caption = f"Kairos · Block #{ev.new_block} at {naira(ev.new_stake_ngn)}/trade"
    stamp = utc_now()

    def image() -> bytes:
        return receipts.action_receipt(
            title=title, badge=badge, tone=tone, rows=rows, timestamp=stamp
        )

    return Notice(text, image, caption)


class LiveAutoTrader:
    def __init__(
        self,
        *,
        store: LiveStore,
        live_allowed: bool,
        gate_reasons: tuple[str, ...] = (),
        trading: BayseTradingClient | None = None,
        public: Any = None,
        feeds: list[Any] | None = None,
        stake: Decimal = Decimal("200"),
        min_ask: Decimal = Decimal("0.05"),
        max_ask: Decimal = Decimal("0.35"),
        recorder_db: Path = RECORDER_DB,
        cipher: KeyCipher | None = None,
        admin_chat_ids: frozenset[int] = frozenset(),
        client_factory: ClientFactory | None = None,
        multi_user: bool = False,
    ) -> None:
        self.store = store
        self.live_allowed = live_allowed
        self.gate_reasons = gate_reasons
        self.trading = trading if self.live_allowed else None
        self.read_client = trading  # read-only balance even when gate closed, if creds exist
        self.public = public
        self.feeds = feeds or []
        self.stake = min(stake, HARD_MAX_STAKE_NGN)
        self.min_ask = min_ask
        self.max_ask = max_ask
        self.recorder_db = recorder_db
        self.armed = False  # always disarmed at startup
        self.history: list[PricePoint] = []
        self.outbox: list[Notice] = []
        self.last_receipt: Callable[[], bytes] | None = None
        self.last_caption = ""
        self.last_skip = ""
        self.dry_windows: set[str] = set()
        self.multi_user = multi_user
        self.bot: MultiUserBot | None = (
            MultiUserBot(
                store=store,
                cipher=cipher,
                admin_chat_ids=admin_chat_ids,
                env_client=trading,
                client_factory=client_factory,
                live_allowed=live_allowed,
                on_admin_arm=self._sync_admin_arm,
                on_admin_kill=self.kill,
                on_admin_unkill=self._admin_unkill,
            )
            if multi_user
            else None
        )

    def _sync_admin_arm(self, on: bool) -> None:
        self.armed = on and self.live_allowed and not self.store.kill_tripped()

    def _admin_unkill(self) -> str:
        self.store.clear_kill()
        return "🟢 KILL SWITCH CLEAR\nUsers can now resume trading."

    @property
    def current_stake(self) -> Decimal:
        """Stake for the next order.

        When the block stake is at base (no step-up active), pick a random
        amount between ₦200 and ₦800 rounded to the nearest ₦50.  Once a
        profitable block triggers a step-up the block stake takes over and
        grows deterministically via clamp_stake.
        """
        import random
        block = clamp_stake(self.store.block_state().block_stake_ngn)
        if block <= BASE_STAKE_NGN:
            # Random stake ₦200–₦800 in ₦50 increments (13 possible values)
            steps = random.randint(0, 12)  # 0×50=₦200 … 12×50=₦800
            return Decimal(200 + steps * 50)
        return block

    def _block_rows(self) -> list[tuple[str, str]]:
        b = self.store.block_state()
        pnl = b.block_pnl_ngn
        pnl_txt = ("+" if pnl >= 0 else "-") + naira(abs(pnl))
        rows = [
            ("Block & Stake", f"Block #{b.block_number} · {naira(self.current_stake)}/trade"),
            (
                "Block Progress",
                f"{b.block_trades_settled} / 10 settled · Block P&L {pnl_txt}",
            ),
        ]
        if b.stepped_up:
            rows.append(("Loss Streak", f"{b.consecutive_losses} / {LOSS_STREAK_STOP}"))
        return rows

    # --- state -------------------------------------------------------------

    def arm(self) -> str:
        if not self.live_allowed:
            why = "; ".join(self.gate_reasons) or "live gate closed"
            return f"Cannot arm: live gate closed ({why}). Dry-run only."
        if self.store.kill_tripped():
            return (
                "Cannot arm: kill switch is tripped "
                f"({self.store.kill_reason() or 'no reason'}).\n"
                "Send /unkill confirm, then /auto on."
            )
        self.armed = True
        self._set_action_receipt(
            "Auto-Trading Armed",
            "Armed",
            "green",
            [
                ("Status", f"Armed · placing {naira(self.current_stake)} orders"),
                *self._block_rows(),
                (
                    "Daily Cap",
                    f"{naira(self.store.day_spend(self._day()))} / {naira(HARD_DAILY_SPEND_NGN)}",
                ),
                ("Filter", f"{cents(self.min_ask)}–{cents(self.max_ask)} ask · >+1% net edge"),
                ("Mode", "Live"),
            ],
            "🟢 Kairos auto-trading armed",
        )
        b = self.store.block_state()
        return (
            "🟢 AUTO-TRADING ARMED\n"
            f"Block #{b.block_number} · {naira(self.current_stake)} per trade · "
            f"{naira(HARD_DAILY_SPEND_NGN)}/day cap"
        )

    def disarm(self) -> str:
        self.armed = False
        self._set_action_receipt(
            "Auto-Trading Paused",
            "Paused",
            "amber",
            [
                ("Status", "Disarmed · no new live orders"),
                ("Spent Today", self._spent_txt()),
                ("Trades Today", self._trades_txt()),
                ("Open Position", self._position_txt()),
            ],
            "⚪ Kairos auto-trading paused",
        )
        return "⚪ AUTO-TRADING DISARMED\nNo new live orders."

    def kill(self, reason: str) -> str:
        self.armed = False
        self.store.trip_kill(reason)
        cancelled = self._cancel_open_orders()
        self._set_action_receipt(
            "Kill Switch",
            "Kill Switch",
            "red",
            [
                ("Status", "Halted & Locked"),
                ("Cancelled Open Orders", str(cancelled)),
                ("Spent Today", self._spent_txt()),
                ("Recovery", "Send /unkill confirm"),
            ],
            "🔴 Kairos kill switch tripped",
        )
        return (
            "🔴 KILL SWITCH TRIPPED\n"
            "Auto-trading disarmed and halted.\n"
            f"Open live orders cancelled: {cancelled}\n"
            "Stays tripped across restarts."
        )

    def _cancel_open_orders(self) -> int:
        if self.trading is None:
            return 0
        n = 0
        for t in self.store.open_trades():
            if t["order_id"] and t["status"] in ("open", "pending", "partial_filled"):
                try:
                    self.trading.cancel_order(str(t["order_id"]))
                    self.store.update_trade(int(t["id"]), status="cancelled")
                    n += 1
                except BayseTradingError as exc:
                    log.warning("cancel failed: %s", exc)
        return n

    def balance_text(self) -> str:
        if self.read_client is None:
            return "Bayse credentials not configured."
        try:
            bal = self.read_client.balances()
        except BayseTradingError as exc:
            return f"Balance unavailable: {exc}"
        lines = ["KAIROS · BAYSE BALANCE", DIVIDER]
        for sym in ("NGN", "USD"):
            v = bal.get(sym)
            lines.append(f"{sym:<4} {'n/a' if v is None else f'{v:,.2f}'}")
        return "\n".join(lines)

    def status_text(self) -> str:
        day = utc_now().strftime("%Y-%m-%d")
        opens = self.store.open_trades()
        pos = "none"
        if opens:
            o = opens[0]
            pos = f"{o['side']} {naira(o['stake_ngn'])} ({o['status']})"
        kill = "TRIPPED" if self.store.kill_tripped() else "clear"
        return "\n".join(
            [
                "KAIROS · AUTO STATUS",
                DIVIDER,
                f"Mode    {'LIVE' if self.live_allowed else 'dry-run (gate closed)'}",
                f"Auto    {'ARMED' if self.armed else 'disarmed'}",
                f"Kill    {kill}",
                f"Spent   {naira(self.store.day_spend(day))} / {naira(HARD_DAILY_SPEND_NGN)}",
                f"Trades  {self.store.day_trades(day)} today (max {HARD_DAILY_MAX_TRADES})",
                f"Stake   {naira(self.current_stake)} per trade",
                f"Block   #{self.store.block_state().block_number} · "
                f"{self.store.block_state().block_trades_settled}/10 settled · "
                f"P&L {self.store.block_state().block_pnl_ngn:+,.0f}",
                f"Losses  {self.store.block_state().consecutive_losses} in a row",
                f"Daily   max {HARD_DAILY_MAX_TRADES} trades",
                f"Open    {pos}",
                f"Ask     {cents(self.min_ask)}–{cents(self.max_ask)} cheap filter",
            ]
        )

    # --- receipts ------------------------------------------------------------

    @staticmethod
    def _day() -> str:
        return utc_now().strftime("%Y-%m-%d")

    def _spent_txt(self) -> str:
        return f"{naira(self.store.day_spend(self._day()))} / {naira(HARD_DAILY_SPEND_NGN)}"

    def _trades_txt(self) -> str:
        return f"{self.store.day_trades(self._day())} (max {HARD_DAILY_MAX_TRADES})"

    def _position_txt(self) -> str:
        opens = self.store.open_trades()
        if not opens:
            return "none"
        o = opens[0]
        return f"{o['side']} {naira(o['stake_ngn'])} ({o['status']})"

    def _set_action_receipt(
        self,
        title: str,
        badge: str,
        tone: str,
        rows: list[tuple[str, str]],
        caption: str,
    ) -> None:
        stamp = utc_now()
        self.last_receipt = lambda: receipts.action_receipt(
            title=title, badge=badge, tone=tone, rows=rows, timestamp=stamp
        )
        self.last_caption = caption

    def _balance_snapshot(self) -> tuple[str, Callable[[], bytes] | None]:
        text = self.balance_text()
        if self.read_client is None:
            return text, None
        try:
            bal = self.read_client.balances()
        except BayseTradingError:
            return text, None
        spent = self.store.day_spend(self._day())
        remaining = max(Decimal(0), HARD_DAILY_SPEND_NGN - spent)
        rows = [
            ("NGN Available", ngn2(bal.get("NGN"), "₦")),
            ("USD Available", ngn2(bal.get("USD"), "$")),
            ("Spent Today", self._spent_txt()),
            ("Remaining Daily Budget", naira(remaining)),
        ]
        self._set_action_receipt("Balance Snapshot", "Balance", "blue", rows, "💰 Kairos balance")
        return text, self.last_receipt

    def _status_receipt(self) -> None:
        killed = self.store.kill_tripped()
        if killed:
            badge, tone = "Killed", "red"
        elif self.armed:
            badge, tone = "Armed", "green"
        else:
            badge, tone = "Disarmed", "slate"
        rows = [
            ("Status", f"{badge} · {'Live' if self.live_allowed else 'dry-run'}"),
        ]
        if self.read_client is not None:
            try:
                bal = self.read_client.balances()
                rows.append(("NGN Balance", ngn2(bal.get("NGN"), "₦")))
            except BayseTradingError:
                pass
        rows += [
            ("Daily Spend", self._spent_txt()),
            ("Trades Today", self._trades_txt()),
            ("Open Position", self._position_txt()),
            *self._block_rows(),
            ("Daily Caps", f"{HARD_DAILY_MAX_TRADES} trades · {naira(HARD_DAILY_SPEND_NGN)}"),
            ("Filter", f"{cents(self.min_ask)}–{cents(self.max_ask)} ask"),
        ]
        self._set_action_receipt("Auto-Trader Status", badge, tone, rows, "📊 Kairos auto status")

    # --- telegram ------------------------------------------------------------

    def handle_command(self, text: str) -> str:
        self.last_receipt = None
        self.last_caption = ""
        stripped = text.strip()
        if stripped.lower().startswith("/connect") or _KEY_LIKE.search(stripped):
            return KEY_WARNING
        parts = stripped.split()
        if not parts:
            return pre(HELP)
        cmd = parts[0].lower().split("@", 1)[0]
        args = [a.lower() for a in parts[1:]]
        if cmd in ("/start", "/help"):
            return pre(HELP)
        if cmd == "/auto":
            if args == ["on"]:
                return pre(self.arm())
            if args == ["off"]:
                return pre(self.disarm())
            self._status_receipt()
            return pre(self.status_text())
        if cmd == "/auto_status":
            self._status_receipt()
            return pre(self.status_text())
        if cmd == "/kill":
            return pre(self.kill(" ".join(parts[1:]) or "manual kill from Telegram"))
        if cmd == "/unkill":
            if args != ["confirm"]:
                return pre("Not cleared. Send exactly:\n/unkill confirm")
            self.store.clear_kill()
            self._set_action_receipt(
                "Kill Switch Cleared",
                "Unlocked",
                "blue",
                [
                    ("Status", "Cleared · Disarmed"),
                    ("Next Step", "Send /auto on to arm"),
                ],
                "🔵 Kairos kill switch cleared",
            )
            return pre("🟢 KILL SWITCH CLEAR\nStill disarmed. Send /auto on to arm.")
        if cmd == "/balance":
            text_bal, _ = self._balance_snapshot()
            return pre(text_bal)
        return pre("Unknown command.\n\n" + HELP)

    # --- market loop ---------------------------------------------------------

    def preload(self) -> int:
        import sqlite3

        from edgetrader.timeutil import parse_iso

        if not self.recorder_db.exists():
            return 0
        now = utc_now()
        try:
            conn = sqlite3.connect(
                self.recorder_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5
            )
            try:
                rows = conn.execute(
                    "SELECT source, price, received_ts_utc FROM btc_ticks "
                    "WHERE received_ts_utc >= ? ORDER BY received_ts_utc",
                    (to_iso(now - timedelta(seconds=VOL_LOOKBACK_S)),),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.DatabaseError:
            return 0
        latest: dict[str, float] = {}
        i = 0
        while i < len(rows):
            j = i
            while j < len(rows) and rows[j][2] == rows[i][2]:
                latest[str(rows[j][0])] = float(rows[j][1])
                j += 1
            self.history.append(
                PricePoint(parse_iso(rows[i][2]), sum(latest.values()) / len(latest))
            )
            i = j
        return len(self.history)

    def cycle(self, now: datetime | None = None) -> dict[str, Any] | None:
        now = now or utc_now()
        if self.store.kill_tripped():
            self.armed = False

        # ── Daily cutoff: stop at 05:00 UTC (06:00 WAT) ──────────────────────
        if now.hour >= DAILY_CUTOFF_HOUR_UTC and now.hour < 20:
            # Between 05:00–20:00 UTC is outside the overnight session window.
            # Silently skip — the bot stays armed for the next session.
            return None

        # ── Quota pressure: widen ask cap if we're behind on 10-trade target ─
        day = now.strftime("%Y-%m-%d")
        trades_today = self.store.day_trades(day)
        trades_needed = DAILY_TRADE_TARGET - trades_today
        # Seconds until 05:00 UTC today (or tomorrow if already past)
        from datetime import timezone as _tz
        cutoff_today = now.replace(hour=DAILY_CUTOFF_HOUR_UTC, minute=0, second=0, microsecond=0)
        if cutoff_today <= now:
            cutoff_today = cutoff_today.replace(day=cutoff_today.day + 1)
        secs_to_cutoff = (cutoff_today - now).total_seconds()
        windows_remaining = max(1, int(secs_to_cutoff // 900))
        # If we must enter to have any chance of hitting 10, widen the ask gate
        quota_pressure = trades_needed > 0 and trades_needed >= windows_remaining
        effective_max_ask = QUOTA_MAX_ASK if quota_pressure else self.max_ask

        self._refresh_orders(now)
        ticks = []
        for feed in self.feeds:
            try:
                ticks.append(feed.fetch())
            except Exception as exc:
                log.warning("feed error: %s", type(exc).__name__)
        check = check_disagreement(ticks, Decimal("20"))
        if not ticks:
            return None
        spot = float(sum(t.price for t in ticks) / len(ticks))
        self.history.append(PricePoint(now, spot))
        cutoff = now - timedelta(seconds=VOL_LOOKBACK_S)
        self.history = [p for p in self.history if p.ts >= cutoff]
        markets = self.public.get_markets()
        active = [m for m in markets if m.window_start <= now < window_close(m.window_end)]
        if not active:
            return None
        market = active[0]
        close = window_close(market.window_end)
        left = (close - now).total_seconds()
        sigma = ewma_sigma_per_sqrt_second(self.history)
        beat = market.price_to_beat
        est = baseline_probability(float(beat) if beat is not None else None, spot, left, sigma)
        if est.p_hat is None:
            self.last_skip = "model unavailable"
            return None
        books = {b.outcome_id: b for b in self.public.get_book(market.outcome_ids)}
        fee_rate = market.fee_rate or Decimal("0.10")
        sides: list[Candidate] = []
        for side, oid in (("UP", market.up_outcome_id), ("DOWN", market.down_outcome_id)):
            book = books.get(oid or "")
            if book is None or book.best_ask is None:
                continue
            ask = book.best_ask
            bid = book.best_bid
            # p_side is set to 0.5 (fair coin) — we make no directional prediction.
            # Edge is purely structural: buying below 0.50 on a ~50/50 market.
            p_side = Decimal("0.50")
            fee = bayse_taker_fee(Decimal(1), ask, fee_rate)
            # Limit price = ask itself (willing to pay up to the current ask, no less)
            limit = ask if (CENT <= ask <= Decimal("0.99")) else None
            sides.append(
                Candidate(
                    side=side,
                    outcome_id=str(oid),
                    ask=ask,
                    bid=bid,
                    spread=(ask - bid) if bid is not None else None,
                    fee=fee,
                    p_side=p_side,
                    edge=p_side - ask - fee,
                    limit_price=limit,
                )
            )
        gap = None if check.disagreement else check.max_diff_bps
        best, note = choose_candidate(sides, left, gap, self.min_ask, effective_max_ask)
        if best is None:
            self.last_skip = note
            return None
        if self.multi_user:
            return self._dispatch_multi_user(market, best, close, now, day)
        blocks = risk_block_reasons(
            self.store,
            armed=self.armed,
            live_allowed=self.live_allowed,
            market_id=market.market_id,
            stake=self.current_stake,
            day_utc=day,
        )
        dry = not self.live_allowed
        if not dry and self.read_client is not None:
            try:
                avail = self.read_client.balances().get("NGN")
            except BayseTradingError:
                avail = None  # unreadable: let Bayse reject cleanly if short
            if avail is not None and avail < self.current_stake:
                blocks.append("INSUFFICIENT_NGN_BALANCE")
        if dry:
            blocks = [b for b in blocks if b not in ("LIVE_GATE_CLOSED", "DISARMED")]
        if dry and market.market_id in self.dry_windows:
            blocks.append("WINDOW_ALREADY_TRADED")
        if blocks:
            self.last_skip = ",".join(blocks)
            log.info("signal blocked: %s", self.last_skip)
            return None
        assert best.limit_price is not None
        return self._execute(market, best, close, now, day, dry)

    def _dispatch_multi_user(
        self, market: Any, best: Candidate, close: datetime, now: datetime, day: str
    ) -> dict[str, Any] | None:
        assert self.bot is not None and best.limit_price is not None
        expires = close - timedelta(seconds=ORDER_EXPIRY_BEFORE_CLOSE_S)
        if (expires - now).total_seconds() < MIN_GTD_EXPIRY_LEAD_S:
            self.last_skip = "GTD_EXPIRY_TOO_CLOSE"
            log.info("signal blocked: %s", self.last_skip)
            return None
        active_users = self.store.list_active_users()
        if not active_users:
            self.last_skip = "NO_ACTIVE_USERS"
            return None
        last_row: dict[str, Any] | None = None
        for user in active_users:
            try:
                row = self._execute_for_user(user, market, best, expires, now, day)
                if row is not None:
                    last_row = row
            except Exception as exc:
                log.warning(
                    "multi-user dispatch error chat_id=%s: %s",
                    user.chat_id,
                    redact_secrets(f"{type(exc).__name__}: {exc}"),
                )
        return last_row

    def _execute_for_user(
        self,
        user: UserRecord,
        market: Any,
        best: Candidate,
        expires: datetime,
        now: datetime,
        day: str,
    ) -> dict[str, Any] | None:
        assert self.bot is not None and best.limit_price is not None
        blocks = user_risk_block_reasons(
            self.store,
            user=user,
            live_allowed=self.live_allowed,
            market_id=market.market_id,
            day_utc=day,
        )
        if blocks:
            log.info("user %s signal blocked: %s", user.chat_id, ",".join(blocks))
            return None
        try:
            client = self.bot.client_for_user(user)
        except KeyCipherError as exc:
            log.warning("user %s key decrypt failed: %s", user.chat_id, exc)
            return None
        if client is None:
            return None
        try:
            avail = client.balances().get("NGN")
        except BayseTradingError:
            avail = None
        if avail is not None and avail < user.stake_ngn:
            log.info("user %s signal blocked: INSUFFICIENT_NGN_BALANCE", user.chat_id)
            return None
        # Compute randomised stake for this trade (₦200–₦800 when at base block)
        trade_stake = self.current_stake
        if avail is not None and avail < trade_stake:
            trade_stake = max(user.stake_ngn, self.current_stake.quantize(Decimal("1")))
        row: dict[str, Any] = {
            "market_id": market.market_id,
            "window_start_utc": to_iso(market.window_start),
            "day_utc": day,
            "outcome_id": best.outcome_id,
            "side": best.side,
            "stake_ngn": str(trade_stake),
            "limit_price": str(best.limit_price),
            "model_p": str(best.p_side),
            "edge": str(best.edge),
            "order_id": None,
            "status": "submitting",
            "created_utc": to_iso(now),
            "updated_utc": to_iso(now),
            "chat_id": user.chat_id,
        }
        body = build_limit_buy(
            best.outcome_id,
            trade_stake,
            best.limit_price,
            time_in_force="GTD",
            expires_at=expires.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        trade_id = self.store.record_trade(row)
        try:
            resp = client.place_limit_buy(market.event_id, market.market_id, body)
            order = unwrap_order(resp)
            order_id = extract_order_id(resp)
            status = str(order.get("status") or "pending")
            self.store.update_trade(
                trade_id, order_id=order_id, status=status, updated_utc=to_iso(utc_now())
            )
            row.update(order_id=order_id, status=status)
        except BayseTradingError as exc:
            self.store.update_trade(trade_id, status="failed", updated_utc=to_iso(utc_now()))
            row.update(status="failed")
            self.outbox.append(
                Notice(
                    pre(f"⚠️ LIVE ORDER FAILED\n{redact_secrets(str(exc))[:200]}"),
                    None,
                    "",
                    chat_id=user.chat_id,
                )
            )
            return row
        notice = _order_notice(row, dry=False)
        notice.chat_id = user.chat_id
        self.outbox.append(notice)
        return row

    def _execute(
        self, market: Any, best: Candidate, close: datetime, now: datetime, day: str, dry: bool
    ) -> dict[str, Any] | None:
        row: dict[str, Any] = {
            "market_id": market.market_id,
            "window_start_utc": to_iso(market.window_start),
            "day_utc": day,
            "outcome_id": best.outcome_id,
            "side": best.side,
            "stake_ngn": str(self.current_stake),
            "limit_price": str(best.limit_price),
            "model_p": str(best.p_side),
            "edge": str(best.edge),
            "order_id": None,
            "status": "dry_run" if dry else "submitting",
            "created_utc": to_iso(now),
            "updated_utc": to_iso(now),
        }
        if dry:
            self.dry_windows.add(market.market_id)
            self.store.record_trade(row)
            self.outbox.append(_order_notice(row, dry=True))
            return row
        assert self.trading is not None and best.limit_price is not None
        expires = close - timedelta(seconds=ORDER_EXPIRY_BEFORE_CLOSE_S)
        if (expires - now).total_seconds() < MIN_GTD_EXPIRY_LEAD_S:
            # Too late in the window: Bayse would reject with HTTP 400. Skip before
            # recording so no trade row, no failed-order alert, and the window stays open.
            self.last_skip = "GTD_EXPIRY_TOO_CLOSE"
            log.info("signal blocked: %s", self.last_skip)
            return None
        body = build_limit_buy(
            best.outcome_id,
            Decimal(str(row["stake_ngn"])),
            best.limit_price,
            time_in_force="GTD",
            expires_at=expires.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        trade_id = self.store.record_trade(row)  # counted before sending: fail closed
        try:
            resp = self.trading.place_limit_buy(market.event_id, market.market_id, body)
            order = unwrap_order(resp)
            order_id = extract_order_id(resp)
            status = str(order.get("status") or "pending")
            if order_id is None:
                log.warning(
                    "place order response had no order id; keys=%s",
                    sorted(resp) if isinstance(resp, dict) else type(resp).__name__,
                )
            self.store.update_trade(
                trade_id, order_id=order_id, status=status, updated_utc=to_iso(utc_now())
            )
            row.update(order_id=order_id, status=status)
        except BayseTradingError as exc:
            self.store.update_trade(trade_id, status="failed", updated_utc=to_iso(utc_now()))
            row.update(status="failed")
            self.outbox.append(
                Notice(
                    pre(f"⚠️ LIVE ORDER FAILED\n{redact_secrets(str(exc))[:200]}"),
                    None,
                    "",
                )
            )
            return row
        self.outbox.append(_order_notice(row, dry=False))
        return row

    def _market_for(self, t: Any) -> Any:
        try:
            start = parse_iso(str(t["window_start_utc"]))
            market = self.public.get_market_for_window(start)
        except Exception:
            return None
        if market is not None and market.market_id != t["market_id"]:
            return None
        return market

    def _find_order_on_bayse(
        self, t: Any, *, client: BayseTradingClient | None = None
    ) -> dict[str, Any] | None:
        """Match an unsettled trade without order_id to a Bayse NGN BUY order."""
        client = client or self.read_client
        lister = getattr(client, "list_ngn_orders", None)
        if not callable(lister):
            return None
        try:
            orders = lister()
        except BayseTradingError as exc:
            log.warning("order list failed: %s", exc)
            return None
        created = parse_iso(str(t["created_utc"]))
        known = self.store.known_order_ids()
        best: tuple[float, dict[str, Any]] | None = None
        for o in orders:
            oid = extract_order_id(o)
            if not oid or oid in known:
                continue
            if str(o.get("marketId") or "") != str(t["market_id"]):
                continue
            if str(o.get("side") or "BUY").upper() != "BUY":
                continue
            if o.get("outcomeId") and str(o["outcomeId"]) != str(t["outcome_id"]):
                continue
            label = str(o.get("outcomeLabel") or "")
            if label and label.upper() != str(t["side"]).upper():
                continue
            try:
                ts = parse_iso(str(o.get("createdAt") or "").replace("Z", "+00:00"))
            except Exception:
                continue
            gap = abs((ts - created).total_seconds())
            if gap > ORDER_MATCH_WINDOW_S:
                continue
            if best is None or gap < best[0]:
                best = (gap, o)
        return best[1] if best else None

    def _close_unfilled(self, t: Any, status: str, now: datetime) -> None:
        self.store.update_trade(
            int(t["id"]),
            settled=1,
            status=status,
            payout_ngn="0",
            pnl_ngn="0",
            filled_ngn="0",
            updated_utc=to_iso(now),
        )
        log.info("trade %s closed unfilled (%s)", t["id"], status)

    def _client_for_trade(self, t: Any) -> BayseTradingClient | None:
        if not self.multi_user or self.bot is None:
            return self.read_client
        cid = dict(t).get("chat_id")
        if cid is not None:
            user = self.store.get_user(int(cid))
            if user is not None:
                return self.bot.client_for_user(user)
        return self.read_client

    def _refresh_orders(self, now: datetime) -> None:
        if not self.multi_user and self.read_client is None:
            return
        for t in self.store.unsettled_trades():
            try:
                self._refresh_one_trade(t, now)
            except Exception as exc:
                log.warning(
                    "refresh trade %s failed: %s",
                    t["id"],
                    redact_secrets(f"{type(exc).__name__}: {exc}"),
                )

    def _refresh_one_trade(self, t: Any, now: datetime) -> None:
        client = self._client_for_trade(t)
        if client is None:
            return
        order_id = t["order_id"]
        if not order_id:
            found = self._find_order_on_bayse(t, client=client)
            if found is not None:
                order_id = extract_order_id(found)
                self.store.update_trade(int(t["id"]), order_id=order_id, updated_utc=to_iso(now))
                log.info("trade %s backfilled order id %s", t["id"], order_id)
                t = self.store.conn.execute(
                    "SELECT * FROM trades WHERE id = ?", (int(t["id"]),)
                ).fetchone()
        order: dict[str, Any] | None = None
        if order_id:
            try:
                order = client.get_order(str(order_id))
            except BayseTradingError:
                order = None
        if order is not None:
            status = str(order.get("status") or t["status"])
            if status != t["status"]:
                self.store.update_trade(int(t["id"]), status=status, updated_utc=to_iso(now))
            if status in CLOSED_UNFILLED and filled_shares_of(order) == 0:
                self._close_unfilled(t, status, now)
                return
        market = self._market_for(t)
        resolved = market is not None and bool(getattr(market, "resolved_outcome", None))
        if order is not None:
            if resolved:
                self._settle(t, order, market, now)
            return
        # No order on Bayse for this trade.
        close = parse_iso(str(t["window_start_utc"])) + timedelta(minutes=15)
        if (resolved or now >= close) and now >= close + timedelta(seconds=UNMATCHED_GRACE_S):
            self._close_unfilled(t, "unmatched", now)

    def _settle(self, t: Any, order: Mapping[str, Any], market: Any, now: datetime) -> None:
        from edgetrader.data.recorder import winner_label_from_resolved

        winner = winner_label_from_resolved(market.resolved_outcome)
        filled_shares = filled_shares_of(order)
        spent = Decimal(str(order.get("amount") or t["stake_ngn"]))
        if str(order.get("status")) in ("cancelled", "expired", "rejected") and filled_shares == 0:
            spent = Decimal(0)
        won = winner is not None and winner.upper() == str(t["side"]).upper()
        payout = filled_shares * Decimal(100) if won else Decimal(0)  # NGN 100 per winning share
        pnl = payout - spent if filled_shares > 0 else Decimal(0)
        self.store.update_trade(
            int(t["id"]),
            settled=1,
            payout_ngn=str(payout),
            pnl_ngn=str(pnl),
            filled_ngn=str(spent),
            updated_utc=to_iso(now),
        )
        if filled_shares > 0:
            cid = int(dict(t)["chat_id"]) if dict(t).get("chat_id") is not None else None
            s_notice = _settle_notice(
                {**dict(t), "payout_ngn": payout, "pnl_ngn": pnl},
                filled_shares=filled_shares,
                spent=spent,
                winner=winner,
                settled_at=now,
            )
            s_notice.chat_id = cid if self.multi_user else None
            self.outbox.append(s_notice)
            if self.multi_user and cid is not None:
                auto_paused, events = self.store.record_user_settlement(
                    cid, pnl, now.strftime("%Y-%m-%d")
                )
                if auto_paused:
                    self.outbox.append(
                        Notice(
                            pre(
                                "⏸ AUTO-PAUSED (5 CONSECUTIVE LOSSES)\n"
                                "Your trading has been paused automatically for protection.\n"
                                "Send /start_trading or tap Start Trading whenever ready."
                            ),
                            None,
                            "",
                            chat_id=cid,
                        )
                    )
                for ev in events:
                    if ev.kind == "auto_stop":
                        self.armed = False
                    bn = _block_notice(ev)
                    bn.chat_id = cid
                    self.outbox.append(bn)
            else:
                for ev in self.store.record_block_settlement(pnl):
                    if ev.kind == "auto_stop":
                        self.armed = False
                    self.outbox.append(_block_notice(ev))


def run(
    trader: LiveAutoTrader,
    tg: TelegramClient | None,
    config: TelegramConfig,
    *,
    duration_s: float | None = None,
    max_cycles: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    offset: int | None = None
    started = time.monotonic()
    cycles = 0
    chats = sorted(config.allowed_chat_ids)

    def broadcast(notice: Notice | str) -> None:
        if tg is None:
            return
        if isinstance(notice, str):
            notice = Notice(notice, None, "")
        text = notice.text if notice.text.startswith("<pre>") else pre(notice.text)
        targets = [notice.chat_id] if notice.chat_id is not None else chats
        for chat in targets:
            try:
                send_receipt(
                    tg,
                    chat,
                    text,
                    notice.image,
                    notice.caption,
                    config.token,
                    reply_markup=notice.reply_markup,
                )
            except Exception as exc:
                log.warning("send failed: %s", redact(str(exc), config.token))

    while True:
        cycles += 1
        if tg is not None:
            try:
                if trader.multi_user:
                    updates = tg.get_updates(
                        offset, timeout=1, allowed_updates=["message", "callback_query"]
                    )
                else:
                    updates = tg.get_updates(offset, timeout=1)
            except RuntimeError as exc:
                updates = []
                log.warning("poll failed: %s", redact(str(exc), config.token))
            for u in updates:
                uid = u.get("update_id")
                if isinstance(uid, int):
                    offset = uid + 1
                if trader.multi_user and trader.bot is not None:
                    cb = u.get("callback_query")
                    if isinstance(cb, Mapping):
                        cb_id = str(cb.get("id") or "")
                        cb_msg = cb.get("message")
                        cb_chat = cb_msg.get("chat") if isinstance(cb_msg, Mapping) else None
                        cb_chat_id = cb_chat.get("id") if isinstance(cb_chat, Mapping) else None
                        raw_cb_from = cb.get("from")
                        cb_from: Mapping[str, Any] = (
                            raw_cb_from if isinstance(raw_cb_from, Mapping) else {}
                        )
                        cb_data = cb.get("data")
                        if cb_chat_id is not None and isinstance(cb_data, str):
                            try:
                                bot_reply = trader.bot.handle_callback(
                                    int(str(cb_chat_id)),
                                    cb_data,
                                    username=(
                                        str(cb_from["username"])
                                        if cb_from.get("username")
                                        else None
                                    ),
                                    first_name=(
                                        str(cb_from["first_name"])
                                        if cb_from.get("first_name")
                                        else None
                                    ),
                                )
                                if cb_id:
                                    tg.answer_callback_query(cb_id, bot_reply.callback_toast)
                                send_receipt(
                                    tg,
                                    int(str(cb_chat_id)),
                                    bot_reply.text,
                                    bot_reply.image,
                                    bot_reply.caption,
                                    config.token,
                                    reply_markup=bot_reply.reply_markup,
                                )
                            except Exception as exc:
                                log.warning("callback failed: %s", redact(str(exc), config.token))
                        continue
                    msg = u.get("message")
                    if not isinstance(msg, Mapping) or not isinstance(msg.get("text"), str):
                        continue
                    chat = msg.get("chat")
                    chat_id = chat.get("id") if isinstance(chat, Mapping) else None
                    if chat_id is None:
                        continue
                    raw_sender = msg.get("from")
                    sender: Mapping[str, Any] = (
                        raw_sender if isinstance(raw_sender, Mapping) else {}
                    )
                    msg_id = msg.get("message_id")
                    try:
                        bot_reply = trader.bot.handle_message(
                            int(str(chat_id)),
                            str(msg["text"]),
                            username=str(sender["username"]) if sender.get("username") else None,
                            first_name=(
                                str(sender["first_name"]) if sender.get("first_name") else None
                            ),
                            message_id=int(msg_id) if isinstance(msg_id, int) else None,
                            delete_message=tg.delete_message,
                        )
                        send_receipt(
                            tg,
                            int(str(chat_id)),
                            bot_reply.text,
                            bot_reply.image,
                            bot_reply.caption,
                            config.token,
                            reply_markup=bot_reply.reply_markup,
                        )
                    except Exception as exc:
                        log.warning("reply failed: %s", redact(str(exc), config.token))
                    continue

                msg = u.get("message")
                if not isinstance(msg, Mapping):
                    continue
                chat = msg.get("chat")
                chat_id = chat.get("id") if isinstance(chat, Mapping) else None
                if not config.is_allowed(chat_id) or not isinstance(msg.get("text"), str):
                    log.warning("ignored message from unauthorized chat")
                    continue
                reply = trader.handle_command(str(msg["text"]))
                try:
                    send_receipt(
                        tg,
                        int(str(chat_id)),
                        reply,
                        trader.last_receipt,
                        trader.last_caption,
                        config.token,
                    )
                except Exception as exc:
                    log.warning("reply failed: %s", redact(str(exc), config.token))
        try:
            trader.cycle()
        except Exception as exc:
            log.warning("cycle error: %s", redact_secrets(f"{type(exc).__name__}: {exc}"))
        for notice in trader.outbox:
            broadcast(notice)
        trader.outbox.clear()
        if max_cycles is not None and cycles >= max_cycles:
            return
        if duration_s is not None and time.monotonic() - started >= duration_s:
            return
        sleep(POLL_S)


def build_from_env(
    *,
    understand_flag: bool,
    db_path: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[LiveAutoTrader, TelegramConfig]:
    env = os.environ if env is None else env
    tg_config = TelegramConfig.from_env(env)
    creds = BayseCredentials.from_env(env)
    gate = check_live_gate(env.get("TRADING_MODE", "paper"), understand_flag, creds is not None)
    trading = BayseTradingClient(creds) if creds is not None else None
    store = LiveStore(db_path, admin_chat_id=tg_config.admin_chat_id)
    cipher = KeyCipher.from_env(env)
    trader = LiveAutoTrader(
        store=store,
        live_allowed=gate.allowed,
        gate_reasons=gate.reasons,
        trading=trading,
        public=BaysePublicClient(),
        feeds=default_feeds(),
        stake=stake_ngn(env.get("LIVE_STAKE_NGN")),
        max_ask=Decimal(env.get("LIVE_MAX_ASK", "0.35")),
        cipher=cipher,
        admin_chat_ids=tg_config.allowed_chat_ids,
        multi_user=True,
    )
    return trader, tg_config
