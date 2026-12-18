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
from edgetrader.exec.live_auto import (
    HARD_DAILY_SPEND_NGN,
    Candidate,
    LiveStore,
    capped_limit_price,
    check_live_gate,
    choose_candidate,
    risk_block_reasons,
    stake_ngn,
    window_close,
)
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
    redact_secrets,
)

log = logging.getLogger("edgetrader.live_auto")

RECORDER_DB = Path("/workspace/edgetrader-data/bayse_btc15m.db")
DEFAULT_LIVE_DB = Path("/workspace/edgetrader-data/kairos_live_auto.db")
POLL_S = 5.0
VOL_LOOKBACK_S = 1800
ORDER_EXPIRY_BEFORE_CLOSE_S = 90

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
    ) -> None:
        self.store = store
        self.live_allowed = live_allowed
        self.gate_reasons = gate_reasons
        self.trading = trading if self.live_allowed else None
        self.read_client = trading  # read-only balance even when gate closed, if creds exist
        self.public = public
        self.feeds = feeds or []
        self.stake = min(stake, Decimal("200"))
        self.min_ask = min_ask
        self.max_ask = max_ask
        self.recorder_db = recorder_db
        self.armed = False  # always disarmed at startup
        self.history: list[PricePoint] = []
        self.outbox: list[str] = []
        self.last_skip = ""
        self.dry_windows: set[str] = set()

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
        return "🟢 AUTO-TRADING ARMED\n₦200 per trade · ₦2,000/day cap"

    def disarm(self) -> str:
        self.armed = False
        return "⚪ AUTO-TRADING DISARMED\nNo new live orders."

    def kill(self, reason: str) -> str:
        self.armed = False
        self.store.trip_kill(reason)
        cancelled = self._cancel_open_orders()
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
                f"Trades  {self.store.day_trades(day)} today (max 10)",
                f"Stake   {naira(self.stake)} per trade",
                f"Open    {pos}",
                f"Ask     {cents(self.min_ask)}–{cents(self.max_ask)} cheap filter",
            ]
        )

    # --- telegram ------------------------------------------------------------

    def handle_command(self, text: str) -> str:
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
            return pre(self.status_text())
        if cmd == "/auto_status":
            return pre(self.status_text())
        if cmd == "/kill":
            return pre(self.kill(" ".join(parts[1:]) or "manual kill from Telegram"))
        if cmd == "/unkill":
            if args != ["confirm"]:
                return pre("Not cleared. Send exactly:\n/unkill confirm")
            self.store.clear_kill()
            return pre("🟢 KILL SWITCH CLEAR\nStill disarmed. Send /auto on to arm.")
        if cmd == "/balance":
            return pre(self.balance_text())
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
            p_side = Decimal(str(est.p_hat if side == "UP" else 1 - est.p_hat))
            fee = bayse_taker_fee(Decimal(1), ask, fee_rate)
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
                    limit_price=capped_limit_price(ask, p_side, fee),
                )
            )
        gap = None if check.disagreement else check.max_diff_bps
        best, note = choose_candidate(sides, left, gap, self.min_ask, self.max_ask)
        if best is None:
            self.last_skip = note
            return None
        day = now.strftime("%Y-%m-%d")
        blocks = risk_block_reasons(
            self.store,
            armed=self.armed,
            live_allowed=self.live_allowed,
            market_id=market.market_id,
            stake=self.stake,
            day_utc=day,
        )
        dry = not self.live_allowed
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

    def _execute(
        self, market: Any, best: Candidate, close: datetime, now: datetime, day: str, dry: bool
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "market_id": market.market_id,
            "window_start_utc": to_iso(market.window_start),
            "day_utc": day,
            "outcome_id": best.outcome_id,
            "side": best.side,
            "stake_ngn": str(self.stake),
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
            self.outbox.append(order_card(row, dry=True))
            return row
        assert self.trading is not None and best.limit_price is not None
        expires = close - timedelta(seconds=ORDER_EXPIRY_BEFORE_CLOSE_S)
        body = build_limit_buy(
            best.outcome_id,
            self.stake,
            best.limit_price,
            time_in_force="GTD",
            expires_at=expires.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        trade_id = self.store.record_trade(row)  # counted before sending: fail closed
        try:
            resp = self.trading.place_limit_buy(market.event_id, market.market_id, body)
            inner = resp.get("order")
            order: dict[str, Any] = inner if isinstance(inner, dict) else resp
            order_id = str(order.get("id") or "") or None
            status = str(order.get("status") or "pending")
            self.store.update_trade(
                trade_id, order_id=order_id, status=status, updated_utc=to_iso(utc_now())
            )
            row.update(order_id=order_id, status=status)
        except BayseTradingError as exc:
            self.store.update_trade(trade_id, status="failed", updated_utc=to_iso(utc_now()))
            row.update(status="failed")
            self.outbox.append(pre(f"⚠️ LIVE ORDER FAILED\n{redact_secrets(str(exc))[:200]}"))
            return row
        self.outbox.append(order_card(row, dry=False))
        return row

    def _refresh_orders(self, now: datetime) -> None:
        if self.trading is None:
            return
        for t in self.store.unsettled_with_orders():
            try:
                order = self.trading.get_order(str(t["order_id"]))
            except BayseTradingError:
                continue
            status = str(order.get("status") or t["status"])
            if status != t["status"]:
                self.store.update_trade(int(t["id"]), status=status, updated_utc=to_iso(now))
            market = None
            try:
                start = parse_iso(str(t["window_start_utc"]))
                market = self.public.get_market_for_window(start)
            except Exception:
                market = None
            if market is not None and market.market_id != t["market_id"]:
                market = None
            if market is None or not getattr(market, "resolved_outcome", None):
                continue
            self._settle(t, order, market, now)

    def _settle(self, t: Any, order: Mapping[str, Any], market: Any, now: datetime) -> None:
        from edgetrader.data.recorder import winner_label_from_resolved

        winner = winner_label_from_resolved(market.resolved_outcome)
        filled_shares = Decimal(str(order.get("quantity") or 0))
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
            self.outbox.append(settle_card({**dict(t), "payout_ngn": payout, "pnl_ngn": pnl}))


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

    def broadcast(text: str) -> None:
        if tg is None:
            return
        for chat in chats:
            try:
                tg.send_message(chat, text if text.startswith("<pre>") else pre(text))
            except RuntimeError as exc:
                log.warning("send failed: %s", redact(str(exc), config.token))

    while True:
        cycles += 1
        if tg is not None:
            try:
                updates = tg.get_updates(offset, timeout=1)
            except RuntimeError as exc:
                updates = []
                log.warning("poll failed: %s", redact(str(exc), config.token))
            for u in updates:
                uid = u.get("update_id")
                if isinstance(uid, int):
                    offset = uid + 1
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
                    tg.send_message(int(str(chat_id)), reply)
                except RuntimeError as exc:
                    log.warning("reply failed: %s", redact(str(exc), config.token))
        try:
            trader.cycle()
        except Exception as exc:
            log.warning("cycle error: %s", redact_secrets(f"{type(exc).__name__}: {exc}"))
        for text in trader.outbox:
            broadcast(text)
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
    creds = BayseCredentials.from_env(env)
    gate = check_live_gate(env.get("TRADING_MODE", "paper"), understand_flag, creds is not None)
    trading = BayseTradingClient(creds) if creds is not None else None
    store = LiveStore(db_path)
    trader = LiveAutoTrader(
        store=store,
        live_allowed=gate.allowed,
        gate_reasons=gate.reasons,
        trading=trading,
        public=BaysePublicClient(),
        feeds=default_feeds(),
        stake=stake_ngn(env.get("LIVE_STAKE_NGN")),
        max_ask=Decimal(env.get("LIVE_MAX_ASK", "0.35")),
    )
    return trader, TelegramConfig.from_env(env)
