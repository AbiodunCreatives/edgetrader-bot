"""Live NGN 200 auto-trader: hard limits, persistent state, signal and price cap.

Everything that protects real money is enforced here in code. Telegram can arm
or disarm trading but cannot change any limit.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any

# Hard ceilings (code, not configurable upward from env or Telegram).
HARD_MAX_STAKE_NGN = Decimal("200")  # base stake ceiling (env can only lower it)
BASE_STAKE_NGN = Decimal("200")
STEP_UP_NGN = Decimal("50")
MAX_STEP_UP_STAKE_NGN = Decimal("500")  # absolute per-trade ceiling after step-ups
BLOCK_SIZE = 10  # settled filled trades per block
LOSS_STREAK_STOP = 5  # consecutive losses that auto-stop after a step-up
HARD_DAILY_SPEND_NGN = Decimal("5000")
HARD_DAILY_MAX_TRADES = 20
HARD_MAX_TRADES_PER_WINDOW = 1
HARD_MAX_OPEN_POSITIONS = 1
MIN_ORDER_NGN = Decimal("100")  # Bayse NGN minimum order

MIN_LEFT_S, MAX_LEFT_S = 120.0, 780.0
MAX_GAP_BPS = Decimal("20")
DEFAULT_MIN_ASK, DEFAULT_MAX_ASK = Decimal("0.05"), Decimal("0.35")
MAX_SPREAD = Decimal("0.10")
MIN_NET_EDGE = Decimal("0.01")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class LiveGate:
    allowed: bool
    reasons: tuple[str, ...]


def check_live_gate(trading_mode: str, understand_flag: bool, creds_present: bool) -> LiveGate:
    """Live execution needs TRADING_MODE=live AND --i-understand-real-money AND creds."""
    reasons = []
    if trading_mode.strip().lower() != "live":
        reasons.append("TRADING_MODE is not 'live'")
    if not understand_flag:
        reasons.append("--i-understand-real-money not given")
    if not creds_present:
        reasons.append("BAYSE_PUBLIC_KEY / BAYSE_SECRET_KEY not set")
    return LiveGate(not reasons, tuple(reasons))


def stake_ngn(env_value: str | None) -> Decimal:
    """Stake is NGN 200 unless env lowers it; never above the hard ceiling."""
    stake = HARD_MAX_STAKE_NGN
    if env_value:
        try:
            stake = min(Decimal(env_value), HARD_MAX_STAKE_NGN)
        except Exception:
            stake = HARD_MAX_STAKE_NGN
    return max(stake, MIN_ORDER_NGN)


def floor_to_cent(x: Decimal) -> Decimal:
    return (x / CENT).to_integral_value(rounding=ROUND_FLOOR) * CENT


def capped_limit_price(
    best_ask: Decimal, model_prob: Decimal, fee_per_share: Decimal, min_edge: Decimal = MIN_NET_EDGE
) -> Decimal | None:
    """Limit price that never pays more than the ask and keeps the net edge.

    limit = min(best_ask, floor_to_cent(model_prob - fee - min_edge)), and the
    result must be <= model_prob - fee and within Bayse's 0.01-0.99 range.
    """
    ceiling = model_prob - fee_per_share
    limit = min(best_ask, floor_to_cent(ceiling - min_edge))
    if limit > ceiling or limit < CENT or limit > Decimal("0.99"):
        return None
    return limit


@dataclass(frozen=True)
class Candidate:
    side: str  # UP / DOWN
    outcome_id: str
    ask: Decimal
    bid: Decimal | None
    spread: Decimal | None
    fee: Decimal
    p_side: Decimal
    edge: Decimal
    limit_price: Decimal | None


def choose_candidate(
    sides: list[Candidate],
    seconds_left: float,
    gap_bps: Decimal | None,
    min_ask: Decimal = DEFAULT_MIN_ASK,
    max_ask: Decimal = DEFAULT_MAX_ASK,
) -> tuple[Candidate | None, str]:
    if not (MIN_LEFT_S <= seconds_left <= MAX_LEFT_S):
        return None, f"time left {seconds_left:.0f}s outside 120-780s"
    if gap_bps is None or gap_bps >= MAX_GAP_BPS:
        return None, "BTC feeds missing or gap >= 20 bps"
    best: Candidate | None = None
    notes = []
    for c in sides:
        notes.append(f"{c.side} ask {c.ask} edge {c.edge:+.3f}")
        if not (min_ask <= c.ask <= max_ask):
            continue
        if c.spread is None or c.spread > MAX_SPREAD:
            continue
        if c.edge <= MIN_NET_EDGE or c.limit_price is None:
            continue
        if best is None or c.edge > best.edge:
            best = c
    return best, "; ".join(notes) or "no asks"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trades (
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
"""


class LiveStore:
    """Dedicated SQLite state for the live auto-trader (never the paper/recorder DBs)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=5)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _get(self, key: str, default: str) -> str:
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row is not None else default

    def _set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    # Armed state is deliberately NOT persisted: every start is disarmed.

    def kill_tripped(self) -> bool:
        return self._get("kill", "0") == "1"

    def kill_reason(self) -> str:
        return self._get("kill_reason", "")

    def trip_kill(self, reason: str) -> None:
        self._set("kill", "1")
        self._set("kill_reason", reason[:200])

    def clear_kill(self) -> None:
        self._set("kill", "0")
        self._set("kill_reason", "")

    def record_trade(self, row: dict[str, Any]) -> int:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self.conn.execute(f"INSERT INTO trades ({cols}) VALUES ({marks})", list(row.values()))
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def update_trade(self, trade_id: int, **fields: Any) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE trades SET {sets} WHERE id = ?", [*fields.values(), trade_id])
        self.conn.commit()

    def day_spend(self, day_utc: str) -> Decimal:
        rows = self.conn.execute(
            "SELECT stake_ngn, status FROM trades WHERE day_utc = ?", (day_utc,)
        ).fetchall()
        return sum(
            (Decimal(r[0]) for r in rows if r[1] not in ("rejected", "failed", "dry_run")),
            Decimal(0),
        )

    def day_trades(self, day_utc: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM trades WHERE day_utc = ? "
            "AND status NOT IN ('rejected', 'failed', 'dry_run')",
            (day_utc,),
        ).fetchone()
        return int(row[0])

    def window_traded(self, market_id: str) -> bool:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM trades WHERE market_id = ? "
            "AND status NOT IN ('rejected', 'failed', 'dry_run')",
            (market_id,),
        ).fetchone()
        return int(row[0]) > 0

    def open_trades(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM trades WHERE settled = 0 "
                "AND status NOT IN ('rejected', 'failed', 'dry_run')"
            )
        )

    def unsettled_trades(self) -> list[sqlite3.Row]:
        """Every unsettled live trade, including ones whose order_id was never saved."""
        return list(
            self.conn.execute(
                "SELECT * FROM trades WHERE settled = 0 AND status != 'dry_run' ORDER BY id"
            )
        )

    def known_order_ids(self) -> set[str]:
        rows = self.conn.execute(
            "SELECT order_id FROM trades WHERE order_id IS NOT NULL"
        ).fetchall()
        return {str(r[0]) for r in rows}

    def unsettled_with_orders(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM trades WHERE settled = 0 AND order_id IS NOT NULL")
        )

    # --- 10-trade block / step-up state (persisted) ---------------------------

    def block_state(self) -> BlockState:
        stake = clamp_stake(Decimal(self._get("block_stake_ngn", str(BASE_STAKE_NGN))))
        return BlockState(
            block_number=int(self._get("block_number", "1")),
            block_stake_ngn=stake,
            block_trades_settled=int(self._get("block_trades_settled", "0")),
            block_pnl_ngn=Decimal(self._get("block_pnl_ngn", "0")),
            consecutive_losses=int(self._get("consecutive_losses", "0")),
        )

    def save_block_state(self, b: BlockState) -> None:
        self._set("block_number", str(b.block_number))
        self._set("block_stake_ngn", str(clamp_stake(b.block_stake_ngn)))
        self._set("block_trades_settled", str(b.block_trades_settled))
        self._set("block_pnl_ngn", str(b.block_pnl_ngn))
        self._set("consecutive_losses", str(b.consecutive_losses))

    def _block_record(self) -> tuple[int, int]:
        return int(self._get("block_wins", "0")), int(self._get("block_losses", "0"))

    def record_block_settlement(self, pnl: Decimal) -> list[BlockEvent]:
        """Apply one settled, filled trade to the block state; returns events to announce."""
        b = self.block_state()
        wins, losses = self._block_record()
        trades = b.block_trades_settled + 1
        block_pnl = b.block_pnl_ngn + pnl
        streak = b.consecutive_losses
        if pnl > 0:
            wins += 1
            streak = 0
        elif pnl < 0:
            losses += 1
            streak += 1
        events: list[BlockEvent] = []
        stake = b.block_stake_ngn
        number = b.block_number
        stopped = False
        if stake > BASE_STAKE_NGN and streak >= LOSS_STREAK_STOP:
            events.append(
                BlockEvent(
                    "auto_stop", number, block_pnl, wins, losses, number, stake, BASE_STAKE_NGN
                )
            )
            stake = BASE_STAKE_NGN
            streak = 0
            stopped = True
        if trades >= BLOCK_SIZE:
            if block_pnl > 0 and not stopped:
                new_stake = clamp_stake(stake + STEP_UP_NGN)
                kind = "step_up"
            elif block_pnl > 0:
                new_stake, kind = stake, "new_block"  # auto-stopped: stay at base
            else:
                new_stake, kind = BASE_STAKE_NGN, "new_block"
            events.append(
                BlockEvent(
                    kind,
                    number,
                    block_pnl,
                    wins,
                    losses,
                    number + 1,
                    stake,
                    new_stake,
                    at_ceiling=kind == "step_up" and new_stake == stake,
                )
            )
            number, stake, trades, block_pnl, streak = (
                number + 1,
                new_stake,
                0,
                Decimal(0),
                0,
            )
            wins = losses = 0
        self.save_block_state(BlockState(number, stake, trades, block_pnl, streak))
        self._set("block_wins", str(wins))
        self._set("block_losses", str(losses))
        return events


def risk_block_reasons(
    store: LiveStore,
    *,
    armed: bool,
    live_allowed: bool,
    market_id: str,
    stake: Decimal,
    day_utc: str,
) -> list[str]:
    reasons: list[str] = []
    if not live_allowed:
        reasons.append("LIVE_GATE_CLOSED")
    if store.kill_tripped():
        reasons.append("KILL_SWITCH")
    if not armed:
        reasons.append("DISARMED")
    if stake > MAX_STEP_UP_STAKE_NGN:
        reasons.append("STAKE_ABOVE_CAP")
    if store.window_traded(market_id):
        reasons.append("WINDOW_ALREADY_TRADED")
    if len(store.open_trades()) >= HARD_MAX_OPEN_POSITIONS:
        reasons.append("OPEN_POSITION_EXISTS")
    if store.day_trades(day_utc) >= HARD_DAILY_MAX_TRADES:
        reasons.append("DAILY_TRADE_COUNT_CAP")
    if store.day_spend(day_utc) + stake > HARD_DAILY_SPEND_NGN:
        reasons.append("DAILY_SPEND_CAP")
    return reasons


def window_close(end: datetime) -> datetime:
    return end + timedelta(milliseconds=1) if end.microsecond >= 999_000 else end


@dataclass(frozen=True)
class BlockState:
    block_number: int
    block_stake_ngn: Decimal
    block_trades_settled: int
    block_pnl_ngn: Decimal
    consecutive_losses: int

    @property
    def stepped_up(self) -> bool:
        return self.block_stake_ngn > BASE_STAKE_NGN


@dataclass(frozen=True)
class BlockEvent:
    kind: str  # "step_up" | "new_block" | "auto_stop"
    completed_block: int
    completed_pnl_ngn: Decimal
    completed_wins: int
    completed_losses: int
    new_block: int
    old_stake_ngn: Decimal
    new_stake_ngn: Decimal
    at_ceiling: bool = False


def clamp_stake(stake: Decimal) -> Decimal:
    """Per-trade stake is never above the NGN 500 step-up ceiling."""
    return max(MIN_ORDER_NGN, min(stake, MAX_STEP_UP_STAKE_NGN))
