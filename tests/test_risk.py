"""Tests for hard risk limits, circuit breakers, kill switch and tick preload (M5)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from edgetrader.cli import main
from edgetrader.risk.kill_switch import KillSwitch
from edgetrader.risk.limits import RiskLimits
from edgetrader.risk.manager import RiskManager, SettledResult, stake_after_losses
from edgetrader.store import db
from edgetrader.venue.base import OrderRequest
from edgetrader.venue.paper import PaperBroker, PaperOrderError

NOW = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
BANK = Decimal("1000")


def evaluate(mgr: RiskManager, **kw: Any) -> Any:
    args: dict[str, Any] = {
        "now": NOW,
        "bankroll": BANK,
        "proposed_stake": Decimal("10"),
        "market_exposure": Decimal(0),
        "correlated_exposure": Decimal(0),
        "total_exposure": Decimal(0),
        "settled": [],
        "feed_ok": True,
    }
    args.update(kw)
    return mgr.evaluate(**args)


def loss(minutes_ago: int, amount: str = "10") -> SettledResult:
    return SettledResult(NOW - timedelta(minutes=minutes_ago), -Decimal(amount))


def win(minutes_ago: int, amount: str = "10") -> SettledResult:
    return SettledResult(NOW - timedelta(minutes=minutes_ago), Decimal(amount))


# --- limits --------------------------------------------------------------------


def test_limits_cannot_be_loosened_beyond_hard_ceilings() -> None:
    with pytest.raises(ValueError):
        RiskLimits(max_stake_fraction=Decimal("0.06"))
    with pytest.raises(ValueError):
        RiskLimits(daily_loss_fraction=Decimal("0.2"))
    with pytest.raises(ValueError):
        RiskLimits(max_consecutive_losses=4)
    tighter = RiskLimits().tightened(max_stake_fraction="0.5", daily_loss_fraction="0.01")
    assert tighter.max_stake_fraction == Decimal("0.05")  # clamped to ceiling
    assert tighter.daily_loss_fraction == Decimal("0.01")  # stricter allowed


def test_clean_state_allows_entry() -> None:
    v = evaluate(RiskManager())
    assert v.allowed and v.reason_codes == ()
    assert v.max_stake == Decimal("50")


def test_stake_cap_blocks_oversized_order() -> None:
    v = evaluate(RiskManager(), proposed_stake=Decimal("51"))
    assert not v.allowed and "RISK_STAKE_CAP" in v.reason_codes


def test_market_already_open_blocks_averaging_down() -> None:
    v = evaluate(RiskManager(), market_exposure=Decimal("5"))
    assert "RISK_MARKET_ALREADY_OPEN" in v.reason_codes


def test_correlated_and_total_exposure_caps() -> None:
    v = evaluate(RiskManager(), correlated_exposure=Decimal("45"))
    assert "RISK_CORRELATED_CAP" in v.reason_codes
    assert v.max_stake == Decimal("5")
    t = evaluate(RiskManager(), total_exposure=Decimal("195"), correlated_exposure=Decimal("0"))
    assert "RISK_TOTAL_EXPOSURE_CAP" in t.reason_codes


def test_daily_loss_limit_trips() -> None:
    v = evaluate(RiskManager(), settled=[loss(30, "25"), loss(20, "25")])
    assert "DAILY_LOSS_LIMIT" in v.reason_codes
    assert v.trip_kill_switch is not None
    # Losses on a previous UTC day do not count toward today.
    old = SettledResult(NOW - timedelta(days=1), Decimal("-60"))
    v2 = evaluate(RiskManager(), settled=[old])
    assert "DAILY_LOSS_LIMIT" not in v2.reason_codes


def test_drawdown_limit_trips() -> None:
    # Peak after wins, then losses: drawdown >= 10% of bankroll.
    settled = [
        win(60 * 50, "40"),
        SettledResult(NOW - timedelta(days=2), Decimal("-70")),
        SettledResult(NOW - timedelta(days=1, hours=1), Decimal("-75")),
    ]
    v = evaluate(RiskManager(), settled=settled)
    assert "DRAWDOWN_LIMIT" in v.reason_codes
    assert v.trip_kill_switch is not None


def test_consecutive_loss_cooldown_and_expiry() -> None:
    three = [loss(30, "5"), loss(20, "5"), loss(10, "5")]
    v = evaluate(RiskManager(), settled=three)
    assert "CONSECUTIVE_LOSS_COOLDOWN" in v.reason_codes
    # After the cooldown passes, entries are allowed again.
    later = evaluate(RiskManager(), settled=three, now=NOW + timedelta(minutes=61))
    assert "CONSECUTIVE_LOSS_COOLDOWN" not in later.reason_codes
    # A win breaks the streak.
    broken = evaluate(RiskManager(), settled=[loss(30, "5"), loss(20, "5"), win(15), loss(5)])
    assert "CONSECUTIVE_LOSS_COOLDOWN" not in broken.reason_codes


def test_feed_halt() -> None:
    v = evaluate(RiskManager(), feed_ok=False)
    assert not v.allowed and "RISK_FEED_HALT" in v.reason_codes


def test_api_error_burst_halt_and_window_expiry() -> None:
    mgr = RiskManager()
    for i in range(5):
        mgr.record_api_error(NOW - timedelta(minutes=i))
    assert "API_ERROR_BURST" in evaluate(mgr).reason_codes
    assert "API_ERROR_BURST" not in evaluate(mgr, now=NOW + timedelta(minutes=30)).reason_codes


def test_model_error_rate_breaker() -> None:
    bad = [
        SettledResult(
            NOW - timedelta(minutes=100 - i),
            Decimal("-1"),
            forecast_p_up=0.9,
            outcome_up=0,
        )
        for i in range(25)
    ]
    # Spread losses so the daily-loss and streak limits are not the only cause.
    v = evaluate(RiskManager(), settled=bad, bankroll=Decimal("100000"))
    assert "MODEL_ERROR_RATE" in v.reason_codes
    good = [
        SettledResult(
            NOW - timedelta(minutes=100 - i), Decimal("1"), forecast_p_up=0.9, outcome_up=1
        )
        for i in range(25)
    ]
    assert "MODEL_ERROR_RATE" not in evaluate(RiskManager(), settled=good).reason_codes
    few = bad[:5]
    assert (
        "MODEL_ERROR_RATE"
        not in evaluate(RiskManager(), settled=few, bankroll=Decimal("100000")).reason_codes
    )


def test_no_martingale_stake_never_grows_after_losses() -> None:
    base = Decimal("10")
    stakes = [stake_after_losses(base, n) for n in range(0, 6)]
    assert all(s == base for s in stakes)
    assert all(b <= a for a, b in zip(stakes, stakes[1:], strict=False))


# --- kill switch -------------------------------------------------------------------


def test_kill_switch_db_trip_persists_and_clears(tmp_path: Path) -> None:
    path = tmp_path / "k.db"
    conn = db.connect(path)
    ks = KillSwitch(conn, tmp_path / "flag")
    assert not ks.is_tripped()
    st = ks.trip("manual")
    assert st.tripped and st.source == "db" and st.reason == "manual" and st.tripped_at_utc
    conn.close()
    conn = db.connect(path)  # restart
    ks = KillSwitch(conn, tmp_path / "flag")
    assert ks.is_tripped()
    assert not ks.clear().tripped
    conn.close()


def test_kill_switch_file_flag(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "k.db")
    flag = tmp_path / "flag"
    ks = KillSwitch(conn, flag)
    flag.write_text("stop")
    st = ks.state()
    assert st.tripped and st.source == "file"
    ks.clear()
    assert not flag.exists() and not ks.is_tripped()
    conn.close()


def test_kill_switch_blocks_risk_manager(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "k.db")
    ks = KillSwitch(conn, tmp_path / "flag")
    ks.trip("test")
    v = evaluate(RiskManager(kill_switch=ks))
    assert "KILL_SWITCH_TRIPPED" in v.reason_codes
    conn.close()


def test_cli_kill_on_status_off(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(tmp_path / "k.db")
    assert main(["kill", "status", "--db", path]) == 0
    assert "clear" in capsys.readouterr().out
    assert main(["kill", "on", "--db", path, "--reason", "cli"]) == 0
    capsys.readouterr()
    assert main(["kill", "status", "--db", path]) == 0
    assert "TRIPPED" in capsys.readouterr().out
    assert main(["kill", "off", "--db", path]) == 0
    capsys.readouterr()
    assert main(["kill", "status", "--db", path]) == 0
    assert "clear" in capsys.readouterr().out


def test_paper_broker_refuses_orders_and_cancels_all_when_killed() -> None:
    from tests.test_paper_broker import FakeProvider

    tripped = {"on": False}
    broker = PaperBroker(provider=FakeProvider(), latency_ms=0)
    broker.kill_check = lambda: tripped["on"]
    broker.submit(OrderRequest("m1", "up", "BUY", Decimal("0.4"), Decimal("5")), now=NOW)
    assert len(broker.get_open_orders()) == 1
    tripped["on"] = True
    with pytest.raises(PaperOrderError):
        broker.submit(OrderRequest("m1", "up", "BUY", Decimal("0.4"), Decimal("5")), now=NOW)
    assert len(broker.cancel_all()) == 1
    assert broker.get_open_orders() == []
