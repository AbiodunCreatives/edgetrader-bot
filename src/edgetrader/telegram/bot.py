"""Telegram Bot API client and paper-only ops command handling (M7).

* Credentials come only from the environment (``TELEGRAM_BOT_TOKEN``,
  ``TELEGRAM_ALLOWED_CHAT_IDS``); they are never hard-coded or logged.
* Strict chat-ID allowlist; an empty allowlist rejects everyone (fail closed).
* No command can place orders or change the trading mode. The only writes are
  the M5 kill switch (``/kill``, ``/unkill confirm``).
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, cast

from edgetrader.telegram.alerts import AlertWatcher
from edgetrader.telegram.cards import DIVIDER, kill_alert, pre
from edgetrader.telegram.views import latest_card, open_ro, positions_text, status_text

log = logging.getLogger("edgetrader.telegram")

_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{20,}")

HELP_TEXT = "\n".join(
    [
        "KAIROS · COMMANDS (PAPER)",
        DIVIDER,
        "/status     health, bankroll, kill",
        "/positions  open paper positions",
        "/last       latest Option 3 card",
        "/report     backtest / CLV verdict",
        "/kill <why> trip the kill switch",
        "/unkill confirm  clear kill switch",
        "/help       this list",
        "",
        "Paper only: no real orders and",
        "no switch to live trading.",
    ]
)


def redact(text: str, token: str | None = None) -> str:
    """Remove a bot token (and anything shaped like one) from text."""
    if token:
        text = text.replace(token, "[REDACTED]")
    return _TOKEN_RE.sub("[REDACTED]", text)


@dataclass(frozen=True)
class TelegramConfig:
    token: str | None
    allowed_chat_ids: frozenset[int]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> TelegramConfig:
        env = os.environ if env is None else env
        token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip() or None
        ids: list[int] = []
        raw_sources = [
            env.get("TELEGRAM_CHAT_ID") or "",
            env.get("TELEGRAM_ALLOWED_CHAT_IDS") or "",
        ]
        for raw in raw_sources:
            for part in raw.replace(";", ",").split(","):
                part = part.strip()
                if not part:
                    continue
                try:
                    val = int(part)
                except ValueError:
                    log.warning("ignoring a non-numeric entry in TELEGRAM_ALLOWED_CHAT_IDS")
                    continue
                if val not in ids:
                    ids.append(val)
        return cls(token=token, allowed_chat_ids=frozenset(ids))

    @property
    def admin_chat_id(self) -> int | None:
        return min(self.allowed_chat_ids) if self.allowed_chat_ids else None

    def is_allowed(self, chat_id: object) -> bool:
        if not self.allowed_chat_ids:
            return False
        try:
            return int(str(chat_id)) in self.allowed_chat_ids
        except (TypeError, ValueError):
            return False


class Transport(Protocol):
    def post(self, url: str, json: dict[str, Any], timeout: float) -> Any: ...


class TelegramClient:
    """Minimal Bot API client over httpx (inject a transport in tests)."""

    def __init__(self, token: str, transport: Transport | None = None) -> None:
        self._token = token
        if transport is None:
            import httpx

            self._transport: Transport = cast(Transport, httpx.Client())
        else:
            self._transport = transport

    def __repr__(self) -> str:
        return "TelegramClient(token=[REDACTED])"

    def _call(self, method: str, payload: dict[str, Any], timeout: float = 35.0) -> Any:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            response = self._transport.post(url, json=payload, timeout=timeout)
            data = response.json()
        except Exception as exc:  # network errors may embed the URL (and token)
            raise RuntimeError(
                redact(f"Telegram {method} failed: {type(exc).__name__}: {exc}", self._token)
            ) from None
        if not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description") if isinstance(data, dict) else "bad response"
            raise RuntimeError(redact(f"Telegram {method} error: {desc}", self._token))
        return data.get("result")

    def get_updates(
        self,
        offset: int | None,
        timeout: int = 25,
        allowed_updates: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": allowed_updates or ["message"],
        }
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload, timeout=timeout + 10)
        return list(result or [])

    def send_message(
        self,
        chat_id: int,
        text: str,
        html: bool = True,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if html:
            payload["parse_mode"] = "HTML"
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self._call("sendMessage", payload, timeout=20.0)

    def send_photo(
        self,
        chat_id: int,
        png: bytes,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """Upload a PNG receipt via multipart sendPhoto."""
        url = f"https://api.telegram.org/bot{self._token}/sendPhoto"
        data: dict[str, str] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1000]
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup, separators=(",", ":"))
        try:
            post: Any = self._transport.post  # multipart upload, outside the JSON protocol
            response = post(
                url, data=data, files={"photo": ("receipt.png", png, "image/png")}, timeout=30.0
            )
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(
                redact(f"Telegram sendPhoto failed: {type(exc).__name__}: {exc}", self._token)
            ) from None
        if not isinstance(payload, dict) or not payload.get("ok"):
            desc = payload.get("description") if isinstance(payload, dict) else "bad response"
            raise RuntimeError(redact(f"Telegram sendPhoto error: {desc}", self._token))

    def delete_message(self, chat_id: int, message_id: int) -> bool:
        """Best-effort deleteMessage (e.g. scrubbing pasted API keys from chat)."""
        try:
            self._call(
                "deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=10.0
            )
            return True
        except Exception:
            return False

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> bool:
        """Acknowledge an inline keyboard button tap."""
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        try:
            self._call("answerCallbackQuery", payload, timeout=10.0)
            return True
        except Exception:
            return False


ReportFn = Callable[[Path], str]


def report_text(db_path: Path, bankroll: Decimal = Decimal("1000"), min_trades: int = 100) -> str:
    """Concise M6 replay report; always keeps the honest small-sample verdict."""
    from edgetrader.backtest.replay import BacktestConfig, run_backtest
    from edgetrader.model.calibration import brier_score, log_loss
    from edgetrader.report.metrics import clv_verdict, summarize_trades

    conn = open_ro(db_path)
    try:
        result = run_backtest(conn, BacktestConfig(bankroll=bankroll))
    finally:
        conn.close()
    trades = [t for t in result.trades if t.settled_at is not None]
    stats = summarize_trades(
        pnls=[t.pnl for t in trades],
        costs=[t.cost for t in trades],
        fees=[t.fee for t in trades],
        wins=[bool(t.won) for t in trades],
        edges=[t.edge for t in trades],
        clvs=[t.clv for t in trades],
        equity_curve=[v for _, v in result.equity_curve] or [result.bankroll_start],
        min_trades=min_trades,
    )

    def f(x: Any, n: int = 4) -> str:
        return "n/a" if x is None else f"{float(x):.{n}f}"

    first: dict[str, Any] = {}
    for d in result.decisions:
        if d.p_up is not None and d.outcome_up is not None and d.market_id not in first:
            first[d.market_id] = d
    rows = list(first.values())
    if rows:
        mb = brier_score([d.p_up for d in rows], [d.outcome_up for d in rows])
        ml = log_loss([d.p_up for d in rows], [d.outcome_up for d in rows])
        mk = [d for d in rows if d.market_p_up is not None]
        kb = brier_score([d.market_p_up for d in mk], [d.outcome_up for d in mk]) if mk else None

    enters = sum(1 for d in result.decisions if d.action == "ENTER")

    def wrap_verdict(text: str, width: int = 36) -> list[str]:
        out: list[str] = []
        cur = ""
        for word in text.split():
            if cur and len(cur) + 1 + len(word) > width:
                out.append(cur)
                cur = word
            else:
                cur = f"{cur} {word}" if cur else word
        if cur:
            out.append(cur)
        return out

    lines = [
        "KAIROS · EDGE REPORT (PAPER)",
        "replay, read-only",
        DIVIDER,
        f"Mkts   {result.markets_total} total · {result.markets_resolved} resolved",
        f"       {result.markets_replayed} replayed",
        f"Decis  {len(result.decisions)} ({enters} ENTER)",
        f"Trades {stats.n_trades} settled · wins {stats.wins}",
        f"Hit    {f(stats.hit_rate)}",
        f"Net    {f(stats.net_pnl, 2)}",
        f"Gross  {f(stats.gross_pnl, 2)} · fees {f(stats.fees, 2)}",
        f"AvgRet {f(stats.avg_net_return)} · edge {f(stats.avg_edge)}",
        f"MaxDD  {f(stats.max_drawdown)}",
        f"CLV    {stats.n_clv} trades · avg {f(stats.avg_clv)}",
        *wrap_verdict(clv_verdict(stats.n_clv, stats.clv_ci)),
        "Calib",
    ]
    if rows:
        lines += [
            f" {len(rows)} mkts · Mod Brier {f(mb)}",
            f" log loss {f(ml)}",
            f" market Brier {f(kb)}",
        ]
    else:
        lines.append(" n/a")
    lines += [
        f"Lookahead {result.lookahead_violations} violations",
        DIVIDER,
        *wrap_verdict(f"Verdict: {stats.verdict}"),
    ]
    return "\n".join(lines)


class CommandHandler:
    def __init__(
        self,
        db_path: Path,
        config: TelegramConfig,
        kill_flag_path: Path,
        report_fn: ReportFn = report_text,
    ) -> None:
        self.db_path = db_path
        self.config = config
        self.kill_flag_path = kill_flag_path
        self.report_fn = report_fn

    def _read(self, fn: Callable[[sqlite3.Connection], str | None]) -> str:
        if not self.db_path.exists():
            return f"Database not found: {self.db_path.name}"
        conn = open_ro(self.db_path)
        try:
            return fn(conn) or "No decisions recorded yet."
        except sqlite3.DatabaseError as exc:
            return f"Cannot read database: {exc}"
        finally:
            conn.close()

    def _kill(self, reason: str) -> str:
        from edgetrader.risk.kill_switch import KillSwitch
        from edgetrader.store import db

        if not self.db_path.exists():
            return f"Database not found: {self.db_path.name}"
        conn = db.connect(self.db_path)
        try:
            state = KillSwitch(conn, self.kill_flag_path).trip(reason)
        finally:
            conn.close()
        return kill_alert(state.tripped, state.reason, state.tripped_at_utc, state.source)

    def _unkill(self, args: list[str]) -> str:
        from edgetrader.risk.kill_switch import KillSwitch
        from edgetrader.store import db

        if [a.lower() for a in args] != ["confirm"]:
            return "Not cleared. To clear the kill switch send exactly:\n/unkill confirm"
        if not self.db_path.exists():
            return f"Database not found: {self.db_path.name}"
        conn = db.connect(self.db_path)
        try:
            state = KillSwitch(conn, self.kill_flag_path).clear()
        finally:
            conn.close()
        return kill_alert(state.tripped, state.reason, state.tripped_at_utc, state.source)

    def handle_text(self, text: str) -> str:
        parts = text.strip().split()
        if not parts:
            return pre(HELP_TEXT)
        cmd = parts[0].lower().split("@", 1)[0]
        args = parts[1:]
        if cmd in ("/start", "/help"):
            return pre(HELP_TEXT)
        if cmd == "/status":
            return pre(self._read(lambda c: status_text(c, self.db_path, self.kill_flag_path)))
        if cmd == "/positions":
            return pre(self._read(positions_text))
        if cmd == "/last":
            return pre(self._read(lambda c: latest_card(c, self.kill_flag_path)))
        if cmd == "/report":
            if not self.db_path.exists():
                return pre(f"Database not found: {self.db_path.name}")
            try:
                return pre(self.report_fn(self.db_path))
            except sqlite3.DatabaseError as exc:
                return pre(f"Cannot read database: {exc}")
        if cmd == "/kill":
            reason = " ".join(args).strip() or "manual kill from Telegram"
            return pre(self._kill(reason[:200]))
        if cmd == "/unkill":
            return pre(self._unkill(args))
        return pre("Unknown command.\n\n" + HELP_TEXT)

    def handle_update(self, update: Mapping[str, Any]) -> tuple[int, str] | None:
        """Return (chat_id, reply) for an authorized message, else None (ignored)."""
        message = update.get("message")
        if not isinstance(message, Mapping):
            return None
        chat = message.get("chat")
        chat_id = chat.get("id") if isinstance(chat, Mapping) else None
        if not self.config.is_allowed(chat_id):
            log.warning("ignored message from unauthorized chat")
            return None
        text = message.get("text")
        if not isinstance(text, str):
            return None
        return int(str(chat_id)), self.handle_text(text)


def push_alerts(
    client: TelegramClient, watcher: AlertWatcher, allowed_chat_ids: frozenset[int]
) -> int:
    """Send new paper ENTER / settlement alerts to allowed chats. Returns sends."""
    try:
        alerts = watcher.poll()
    except Exception as exc:  # never let the watcher stop the bot
        log.warning("alert check failed: %s", type(exc).__name__)
        return 0
    if not allowed_chat_ids:
        return 0
    sent = 0
    for text in alerts:
        for chat_id in sorted(allowed_chat_ids):
            try:
                client.send_message(chat_id, pre(text))
                sent += 1
            except RuntimeError as exc:
                log.warning("alert send failed: %s", redact(str(exc)))
    return sent


def run_polling(
    client: TelegramClient,
    handler: CommandHandler,
    max_polls: int | None = None,
    stop: Callable[[], bool] | None = None,
    watcher: AlertWatcher | None = None,
) -> int:
    """Long-poll Telegram and answer authorized commands. Returns polls done."""
    offset: int | None = None
    polls = 0
    if watcher is not None:
        watcher.poll()  # set startup high-water marks; no alerts on restart
    while (max_polls is None or polls < max_polls) and not (stop and stop()):
        polls += 1
        try:
            updates = client.get_updates(offset)
        except RuntimeError as exc:
            log.warning("poll failed: %s", redact(str(exc), handler.config.token))
            continue
        if watcher is not None:
            push_alerts(client, watcher, handler.config.allowed_chat_ids)
        for update in updates:
            uid = update.get("update_id")
            if isinstance(uid, int):
                offset = uid + 1
            reply = handler.handle_update(update)
            if reply is None:
                continue
            try:
                client.send_message(reply[0], reply[1])
            except RuntimeError as exc:
                log.warning("send failed: %s", redact(str(exc), handler.config.token))
    return polls


def preview(db_path: Path, kill_flag_path: Path) -> str:
    """Offline preview: latest card, /status and /report, read-only."""
    handler = CommandHandler(db_path, TelegramConfig(None, frozenset()), kill_flag_path)
    blocks = []
    for cmd in ("/last", "/status", "/positions", "/report"):
        text = handler.handle_text(cmd)
        if text.startswith("<pre>") and text.endswith("</pre>"):
            text = html.unescape(text[5:-6])
        blocks.append(f"=== {cmd} ===\n{text}")
    return "\n\n".join(blocks)
