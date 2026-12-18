"""Tests for the chronological replay backtester, CLV and edge report (M6)."""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from edgetrader.backtest.replay import BacktestConfig, run_backtest
from edgetrader.cli import main
from edgetrader.report.metrics import (
    bootstrap_mean_ci,
    clv,
    clv_verdict,
    max_drawdown,
    summarize_trades,
)
from edgetrader.store import db
from edgetrader.timeutil import to_iso

BASE = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def _levels(levels: list[tuple[float, float]]) -> str:
    return json.dumps([{"price": p, "quantity": q, "total": p * q} for p, q in levels])


def make_db(
    path: Path,
    n_windows: int = 6,
    up_ask: float = 0.50,
    seed: int = 5,
) -> None:
    """Synthetic recorder DB.

    BTC random walk every 5 s. Each 15-minute window has book snapshots every
    5 s. ``up_ask`` sets the Up ask; the Down ask is symmetric.
    """
    rng = np.random.default_rng(seed)
    conn = db.connect(path)
    price = 45000.0
    prices: dict[int, float] = {}
    total = (n_windows + 1) * 900 + 300
    for sec in range(0, total + 5, 5):
        price *= math.exp(rng.normal(0, 0.0003))
        prices[sec] = price
        for source, bump in (("coinbase", 1.0), ("kraken", 1.00002)):
            db.insert_btc_tick(
                conn,
                {
                    "source": source,
                    "price": repr(price * bump),
                    "venue_ts_utc": None,
                    "received_ts_utc": to_iso(BASE + timedelta(seconds=sec)),
                    "raw_json": None,
                },
            )
    for w in range(n_windows):
        start_s = 900 + w * 900
        end_s = start_s + 900
        s0 = prices[start_s]
        up = prices[end_s] >= s0
        mid = f"m{w}"
        start = BASE + timedelta(seconds=start_s)
        db.upsert_market(
            conn,
            {
                "market_id": mid,
                "event_id": f"e{w}",
                "slug": f"btc-up-or-down-15m-{w}",
                "venue": "bayse",
                "window_start_utc": to_iso(start),
                "window_end_utc": to_iso(start + timedelta(seconds=899, milliseconds=999)),
                "price_to_beat": repr(s0),
                "up_outcome_id": f"{mid}-up",
                "down_outcome_id": f"{mid}-down",
                "fee_rate": "0.10",
                "min_order": "1",
                "status": "resolved",
            },
        )
        db.upsert_outcome(
            conn,
            {
                "market_id": mid,
                "resolved_outcome": "YES" if up else "NO",
                "winner_label": "Up" if up else "Down",
                "price_to_beat": repr(s0),
            },
        )
        for off in range(5, 900, 5):
            ts = to_iso(start + timedelta(seconds=off))
            for label, ask in (("up", up_ask), ("down", round(1.02 - up_ask, 2))):
                bid = round(ask - 0.02, 2)
                db.insert_book_snapshot(
                    conn,
                    {
                        "market_id": mid,
                        "outcome_id": f"{mid}-{label}",
                        "outcome_label": label.capitalize(),
                        "venue_ts_utc": None,
                        "received_ts_utc": ts,
                        "best_bid": str(bid),
                        "best_ask": str(ask),
                        "bid_depth_json": _levels([(bid, 500.0)]),
                        "ask_depth_json": _levels([(ask, 500.0), (round(ask + 0.01, 2), 500.0)]),
                        "last_traded_price": None,
                        "raw_json": None,
                    },
                )
    conn.commit()
    conn.close()


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# --- replay ---------------------------------------------------------------------


def test_replay_runs_and_journals_decisions(tmp_path: Path) -> None:
    path = tmp_path / "syn.db"
    make_db(path, n_windows=4)
    result = run_backtest(_ro(path))
    assert result.markets_resolved == 4
    assert result.markets_replayed == 4
    assert len(result.decisions) > 100
    assert result.lookahead_violations == 0


def test_replay_does_not_write_to_database(tmp_path: Path) -> None:
    path = tmp_path / "syn.db"
    make_db(path, n_windows=2)
    before = path.read_bytes()
    run_backtest(_ro(path))
    assert path.read_bytes() == before


def test_no_lookahead_future_ticks_do_not_change_earlier_decisions(tmp_path: Path) -> None:
    """Changing ticks after time T must not change decisions made at or before T."""
    path = tmp_path / "syn.db"
    make_db(path, n_windows=3)
    base = run_backtest(_ro(path))
    cutoff = BASE + timedelta(seconds=900 + 900 + 300)  # inside the second window

    conn = db.connect(path)
    conn.execute(
        "UPDATE btc_ticks SET price = '99000' WHERE received_ts_utc > ?", (to_iso(cutoff),)
    )
    conn.commit()
    conn.close()
    changed = run_backtest(_ro(path))

    def key(d: object) -> tuple[object, ...]:
        return (d.market_id, d.ts, d.action, d.side, d.reasons, d.p_up)  # type: ignore[attr-defined]

    before_a = [key(d) for d in base.decisions if d.ts <= cutoff]
    before_b = [key(d) for d in changed.decisions if d.ts <= cutoff]
    assert before_a == before_b
    assert before_a  # sanity: there were decisions before the cutoff


def test_no_lookahead_future_books_do_not_change_earlier_decisions(tmp_path: Path) -> None:
    path = tmp_path / "syn.db"
    make_db(path, n_windows=3)
    base = run_backtest(_ro(path))
    cutoff = BASE + timedelta(seconds=900 + 400)
    conn = db.connect(path)
    conn.execute(
        "UPDATE book_snapshots SET best_ask = '0.9', ask_depth_json = ? WHERE received_ts_utc > ?",
        (_levels([(0.9, 500.0)]), to_iso(cutoff)),
    )
    conn.commit()
    conn.close()
    changed = run_backtest(_ro(path))
    a = [(d.market_id, d.ts, d.action, d.reasons) for d in base.decisions if d.ts <= cutoff]
    b = [(d.market_id, d.ts, d.action, d.reasons) for d in changed.decisions if d.ts <= cutoff]
    assert a == b


def test_outcome_is_not_visible_before_settlement(tmp_path: Path) -> None:
    """Flipping a market's outcome must not change that market's decisions."""
    path = tmp_path / "syn.db"
    make_db(path, n_windows=3)
    base = run_backtest(_ro(path))
    conn = db.connect(path)
    conn.execute(
        "UPDATE outcomes SET winner_label = CASE winner_label WHEN 'Up' THEN 'Down' "
        "ELSE 'Up' END WHERE market_id = 'm0'"
    )
    conn.commit()
    conn.close()
    flipped = run_backtest(_ro(path))
    a = [(d.ts, d.action, d.reasons) for d in base.decisions if d.market_id == "m0"]
    b = [(d.ts, d.action, d.reasons) for d in flipped.decisions if d.market_id == "m0"]
    assert a == b


def test_fee_accounting_in_replay(tmp_path: Path) -> None:
    """A cheap Up ask gives the model an edge: trades happen and fees are charged."""
    path = tmp_path / "syn.db"
    make_db(path, n_windows=6, up_ask=0.20)
    result = run_backtest(_ro(path))
    trades = result.trades
    assert trades, "expected at least one simulated trade"
    for t in trades:
        assert t.fee > 0  # taker fee charged
        assert t.shares < t.cost / t.entry_price  # fee deducted from shares
        if t.settled_at is not None:
            expected = (t.shares if t.won else Decimal(0)) - t.cost
            assert t.pnl == expected
            assert t.payout == (t.shares if t.won else Decimal(0))
    settled = [t for t in trades if t.settled_at is not None]
    assert settled
    total = sum((t.pnl for t in settled), Decimal(0))
    assert result.bankroll_end == result.bankroll_start + total


def test_depth_limits_fills(tmp_path: Path) -> None:
    """Depth at the ask below the order size blocks entry (INSUFFICIENT_DEPTH)."""
    path = tmp_path / "syn.db"
    make_db(path, n_windows=3, up_ask=0.20)
    conn = db.connect(path)
    conn.execute("UPDATE book_snapshots SET ask_depth_json = ?", (_levels([(0.2, 0.001)]),))
    conn.commit()
    conn.close()
    result = run_backtest(_ro(path))
    assert result.trades == []
    assert any("INSUFFICIENT_DEPTH" in d.reasons for d in result.decisions)


def test_clv_recorded_for_trades(tmp_path: Path) -> None:
    path = tmp_path / "syn.db"
    make_db(path, n_windows=6, up_ask=0.20)
    result = run_backtest(_ro(path))
    with_clv = [t for t in result.trades if t.clv is not None]
    assert with_clv
    for t in with_clv:
        assert t.close_mid is not None
        assert t.clv == pytest.approx(t.close_mid - float(t.entry_price))


def test_unresolved_markets_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "syn.db"
    make_db(path, n_windows=2)
    conn = db.connect(path)
    conn.execute("DELETE FROM outcomes WHERE market_id = 'm1'")
    conn.commit()
    conn.close()
    result = run_backtest(_ro(path))
    assert result.skipped.get("market not resolved") == 1
    assert result.markets_replayed == 1


def test_backtest_config_defaults() -> None:
    assert BacktestConfig().bankroll == Decimal("1000")


# --- metrics ------------------------------------------------------------------------


def test_clv_math() -> None:
    assert clv(0.60, 0.50) == pytest.approx(0.10)
    assert clv(0.45, 0.50) == pytest.approx(-0.05)


def test_max_drawdown() -> None:
    curve = [Decimal(x) for x in (100, 110, 90, 95, 120, 100)]
    assert max_drawdown(curve) == Decimal(20)
    assert max_drawdown([]) == 0


def test_bootstrap_ci_contains_mean_and_needs_two_values() -> None:
    ci = bootstrap_mean_ci([0.1, 0.2, 0.3, 0.0, 0.4])
    assert ci is not None and ci.low <= ci.mean <= ci.high
    assert ci.mean == pytest.approx(0.2)
    assert bootstrap_mean_ci([0.1]) is None


def _stats(returns: list[float], min_trades: int = 100) -> object:
    pnls = [Decimal(str(r)) for r in returns]
    costs = [Decimal(1)] * len(returns)
    equity = [Decimal(1000)]
    for p in pnls:
        equity.append(equity[-1] + p)
    return summarize_trades(
        pnls=pnls,
        costs=costs,
        fees=[Decimal("0.01")] * len(returns),
        wins=[r > 0 for r in returns],
        edges=[0.05] * len(returns),
        clvs=[0.01] * len(returns),
        equity_curve=equity,
        min_trades=min_trades,
    )


def test_small_sample_refuses_verdict() -> None:
    s = _stats([0.5] * 10)
    assert "Insufficient sample" in s.verdict  # type: ignore[attr-defined]
    assert "No performance claim" in s.verdict  # type: ignore[attr-defined]
    empty = _stats([])
    assert "No simulated trades" in empty.verdict  # type: ignore[attr-defined]


def test_positive_zero_and_negative_edge_scenarios() -> None:
    rng = np.random.default_rng(1)
    pos = [float(x) for x in rng.normal(0.10, 0.5, 400)]
    zero = [float(x) for x in rng.normal(0.0, 0.5, 400)]
    neg = [float(x) for x in rng.normal(-0.10, 0.5, 400)]
    assert "positive" in _stats(pos).verdict  # type: ignore[attr-defined]
    assert "not distinguishable" in _stats(zero).verdict  # type: ignore[attr-defined]
    assert "negative" in _stats(neg).verdict  # type: ignore[attr-defined]


def test_gross_vs_fees_breakdown() -> None:
    s = _stats([0.2, -0.1])
    assert s.net_pnl == Decimal("0.1")  # type: ignore[attr-defined]
    assert s.fees == Decimal("0.02")  # type: ignore[attr-defined]
    assert s.gross_pnl == Decimal("0.12")  # type: ignore[attr-defined]


def test_clv_verdict_small_sample() -> None:
    assert "too small" in clv_verdict(5, bootstrap_mean_ci([0.01] * 5))


# --- CLI --------------------------------------------------------------------------------


def test_cli_backtest_and_report_text_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "syn.db"
    make_db(path, n_windows=3)
    assert main(["backtest", "--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "chronological replay" in out
    assert "Verdict:" in out
    assert "Lookahead violations detected: 0" in out
    assert main(["report", "--db", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["markets_replayed"] == 3
    assert "verdict" in payload


def test_cli_missing_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["report", "--db", str(tmp_path / "nope.db")]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_backtest_on_live_copy_if_present(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src_path = Path("/workspace/edgetrader-smoke/m6_copy.db")
    if not src_path.exists():
        pytest.skip("live copy not present")
    copy = tmp_path / "live.db"
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(copy)
    src.backup(dst)
    dst.close()
    src.close()
    assert main(["backtest", "--db", str(copy)]) == 0
    assert "No performance claim" in capsys.readouterr().out
