"""Tests for calibration metrics, recalibration, dataset building and CLI (M3)."""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from edgetrader.cli import main
from edgetrader.model import calibration as cal
from edgetrader.model.dataset import DatasetConfig, build_dataset, consensus_series
from edgetrader.store import db
from edgetrader.timeutil import to_iso

SMOKE_DB = Path("/workspace/edgetrader-smoke/smoke.db")


def synthetic(n: int = 1500, scale: float = 1.0, seed: int = 1) -> tuple[list[float], list[int]]:
    rng = np.random.default_rng(seed)
    true = rng.uniform(0.05, 0.95, n)
    y = (rng.uniform(size=n) < true).astype(int)
    logits = np.log(true / (1 - true)) * scale
    p = 1 / (1 + np.exp(-logits))
    return [float(v) for v in p], [int(v) for v in y]


# --- metrics -----------------------------------------------------------------


def test_brier_and_log_loss_known_values() -> None:
    assert cal.brier_score([0.5, 0.5], [1, 0]) == pytest.approx(0.25)
    assert cal.log_loss([0.5, 0.5], [1, 0]) == pytest.approx(math.log(2))
    assert cal.brier_score([1.0, 0.0], [1, 0]) == pytest.approx(0.0, abs=1e-9)
    assert cal.brier_score([0.8], [1]) == pytest.approx(0.04)
    assert cal.NAIVE_BRIER == 0.25
    assert pytest.approx(0.6931, abs=1e-4) == cal.NAIVE_LOG_LOSS


def test_metric_input_validation() -> None:
    with pytest.raises(ValueError):
        cal.brier_score([], [])
    with pytest.raises(ValueError):
        cal.brier_score([0.5], [1, 0])
    with pytest.raises(ValueError):
        cal.brier_score([0.5], [2])


def test_reliability_bins_5_percent() -> None:
    probs = [0.02, 0.04, 0.07, 0.99, 1.0]
    outcomes = [0, 1, 0, 1, 1]
    table = cal.reliability_table(probs, outcomes)
    assert len(table) == 20
    assert table[0].count == 2
    assert table[0].mean_predicted == pytest.approx(0.03)
    assert table[0].empirical_up_frequency == pytest.approx(0.5)
    assert table[0].gap == pytest.approx(0.47)
    assert table[1].count == 1
    assert table[-1].count == 2  # 1.0 falls in the last bin
    assert table[-1].upper == 1.0
    assert table[5].count == 0 and table[5].gap is None


def test_calibration_slope_detects_overconfidence() -> None:
    p, y = synthetic(4000, scale=2.0)
    intercept, slope = cal.calibration_slope_intercept(p, y)
    assert slope is not None and intercept is not None
    assert slope == pytest.approx(0.5, abs=0.1)
    p2, y2 = synthetic(4000, scale=1.0)
    _, slope2 = cal.calibration_slope_intercept(p2, y2)
    assert slope2 == pytest.approx(1.0, abs=0.12)
    assert cal.calibration_slope_intercept([0.3, 0.6, 0.7], [1, 1, 1]) == (None, None)


def test_platt_and_isotonic_improve_overconfident_forecasts() -> None:
    p, y = synthetic(3000, scale=2.0)
    platt = cal.fit_platt(p[:2000], y[:2000])
    iso = cal.fit_isotonic(p[:2000], y[:2000])
    raw = cal.brier_score(p[2000:], y[2000:])
    assert cal.brier_score(platt.apply(p[2000:]), y[2000:]) < raw
    assert cal.brier_score(iso.apply(p[2000:]), y[2000:]) < raw
    assert platt.slope == pytest.approx(0.5, abs=0.12)


def test_isotonic_is_monotone() -> None:
    p, y = synthetic(800, scale=1.5)
    iso = cal.fit_isotonic(p, y)
    grid = [i / 50 for i in range(51)]
    out = iso.apply(grid)
    assert all(a <= b + 1e-12 for a, b in zip(out, out[1:], strict=False))


def test_platt_needs_both_classes() -> None:
    with pytest.raises(ValueError):
        cal.fit_platt([0.2, 0.8], [1, 1])


# --- chronological split / no lookahead ---------------------------------------


def test_chronological_split_index() -> None:
    assert cal.chronological_split(100, 0.3) == 70
    with pytest.raises(ValueError):
        cal.chronological_split(100, 1.5)


def test_recalibration_fit_ignores_holdout_labels() -> None:
    """Changing only holdout outcomes must not change the fitted recalibrator."""
    p, y = synthetic(1000, scale=1.7)
    cut = cal.chronological_split(len(p), 0.3)
    flipped = list(y)
    for i in range(cut, len(y)):
        flipped[i] = 1 - flipped[i]
    for method in ("platt", "isotonic"):
        a = cal.evaluate(p, y, recalibrate=method, holdout_frac=0.3)
        b = cal.evaluate(p, flipped, recalibrate=method, holdout_frac=0.3)
        assert a.recalibrator_params == b.recalibrator_params
        assert a.n_train == cut and a.n_holdout == len(p) - cut


def test_evaluate_sorts_by_time_before_splitting() -> None:
    p, y = synthetic(200, scale=1.5)
    times = [float(i) for i in range(200)]
    forward = cal.evaluate(p, y, times=times, recalibrate="platt")
    reverse = cal.evaluate(p[::-1], y[::-1], times=times[::-1], recalibrate="platt")
    assert forward.recalibrator_params == pytest.approx(reverse.recalibrator_params)


def test_small_sample_verdict_is_honest() -> None:
    p, y = synthetic(20)
    report = cal.evaluate(p, y, min_samples=100)
    assert "too small" in report.verdict
    assert report.sigma_p_empirical is None


def test_large_sample_verdict_and_sigma_p() -> None:
    p, y = synthetic(3000, scale=1.0)
    report = cal.evaluate(p, y, min_samples=100)
    assert "lower than the naive" in report.verdict
    assert report.sigma_p_empirical is not None
    assert report.raw_holdout.brier is not None
    assert report.sigma_p_empirical == pytest.approx(math.sqrt(report.raw_holdout.brier))
    worse = [1 - v for v in p]
    assert "WORSE" in cal.evaluate(worse, y, min_samples=100).verdict


def test_invalid_recalibrate_rejected() -> None:
    with pytest.raises(ValueError):
        cal.evaluate([0.5], [1], recalibrate="magic")


# --- dataset from SQLite --------------------------------------------------------

BASE = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def make_db(path: Path, n_windows: int = 12, seed: int = 3) -> None:
    """Synthetic recorder DB: random-walk BTC ticks every 5 s, one market per 15 min."""
    rng = np.random.default_rng(seed)
    conn = db.connect(path)
    price = 45000.0
    prices: dict[int, float] = {}
    total_seconds = n_windows * 900 + 900
    for sec in range(0, total_seconds + 5, 5):
        price *= math.exp(rng.normal(0, 0.0004))
        prices[sec] = price
        for source, bump in (("coinbase", 1.0), ("kraken", 1.00002)):
            ts = to_iso(BASE + timedelta(seconds=sec))
            db.insert_btc_tick(
                conn,
                {
                    "source": source,
                    "price": repr(price * bump),
                    "venue_ts_utc": None,
                    "received_ts_utc": ts,
                    "raw_json": None,
                },
            )
    for w in range(n_windows):
        start_s = 900 + w * 900  # leave 15 min of history before the first window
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
        decision = start + timedelta(seconds=600)
        for label, bid, ask in (("Up", "0.48", "0.52"), ("Down", "0.48", "0.52")):
            db.insert_book_snapshot(
                conn,
                {
                    "market_id": mid,
                    "outcome_id": f"{mid}-{label}",
                    "outcome_label": label,
                    "venue_ts_utc": None,
                    "received_ts_utc": to_iso(decision - timedelta(seconds=2)),
                    "best_bid": bid,
                    "best_ask": ask,
                    "bid_depth_json": None,
                    "ask_depth_json": None,
                    "last_traded_price": None,
                    "raw_json": None,
                },
            )
        # A later snapshot that must NOT be used (after the decision time).
        db.insert_book_snapshot(
            conn,
            {
                "market_id": mid,
                "outcome_id": f"{mid}-Up",
                "outcome_label": "Up",
                "venue_ts_utc": None,
                "received_ts_utc": to_iso(decision + timedelta(seconds=30)),
                "best_bid": "0.95",
                "best_ask": "0.97",
                "bid_depth_json": None,
                "ask_depth_json": None,
                "last_traded_price": None,
                "raw_json": None,
            },
        )
    conn.commit()
    conn.close()


def test_dataset_builds_one_forecast_per_resolved_market(tmp_path: Path) -> None:
    path = tmp_path / "syn.db"
    make_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    data = build_dataset(conn)
    conn.close()
    assert data.resolved_markets == 12
    assert len(data.rows) == 12
    for row in data.rows:
        assert 0 < row.p_hat < 1
        assert row.p_market == pytest.approx(0.5)  # later 0.96 snapshot ignored
        assert row.features["tau_seconds"] == pytest.approx(300.0)


def test_dataset_does_not_look_ahead(tmp_path: Path) -> None:
    """Ticks after the decision time must not change the forecast."""
    path = tmp_path / "syn.db"
    make_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    before = {r.market_id: r.p_hat for r in build_dataset(conn).rows}
    conn.close()

    # Rewrite every tick after each market's decision time to an absurd price.
    conn = db.connect(path)
    rows = conn.execute("SELECT market_id, window_end_utc FROM markets").fetchall()
    from edgetrader.timeutil import parse_iso

    for r in rows:
        decision = (
            parse_iso(r["window_end_utc"]) + timedelta(milliseconds=1) - timedelta(seconds=300)
        )
        conn.execute(
            "UPDATE btc_ticks SET price = '99999' WHERE received_ts_utc > ? "
            "AND received_ts_utc <= ?",
            (to_iso(decision), to_iso(decision + timedelta(seconds=299))),
        )
    conn.commit()
    conn.close()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    after = {r.market_id: r.p_hat for r in build_dataset(conn).rows}
    conn.close()
    # Only ticks strictly after a market's own decision and inside its window were
    # changed; later markets' histories include earlier windows, so compare the first.
    assert after["m0"] == pytest.approx(before["m0"])


def test_dataset_inside_final_minute(tmp_path: Path) -> None:
    path = tmp_path / "syn.db"
    make_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    data = build_dataset(conn, DatasetConfig(decision_offset_seconds=30.0))
    conn.close()
    assert len(data.rows) == 12
    assert all(r.features["twap_case"] == "inside_final_window" for r in data.rows)
    assert all(r.features["observed_avg_is_fallback_to_spot"] is False for r in data.rows)


def test_consensus_series_averages_sources() -> None:
    from edgetrader.model.dataset import _Tick

    ticks = [_Tick(BASE, "coinbase", 100.0), _Tick(BASE, "kraken", 102.0)]
    series = consensus_series(ticks)
    assert len(series) == 1 and series[0].price == pytest.approx(101.0)


# --- model_runs + CLI -------------------------------------------------------------


def test_model_runs_persistence(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "r.db")
    assert db.count_model_runs(conn, "baseline") == 0
    run_id = db.insert_model_run(conn, "baseline", "recalibrate=none", "{}", "{}", "n")
    assert run_id == 1
    db.insert_model_run(conn, "baseline", "recalibrate=platt", "{}", "{}")
    assert db.count_model_runs(conn, "baseline") == 2
    row = conn.execute("SELECT run_ts_utc FROM model_runs WHERE id = 1").fetchone()
    assert row[0].endswith("+00:00")
    conn.close()


def test_cli_calibrate_on_synthetic_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "syn.db"
    make_db(path, n_windows=12)
    assert main(["calibrate", "--db", str(path), "--min-samples", "100"]) == 0
    out = capsys.readouterr().out
    assert "resolved markets usable for the model: 12" in out
    assert "naive 50% baseline" in out and "Verdict:" in out
    assert "too small" in out  # 12 forecasts is far below a meaningful sample
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM model_runs").fetchone()[0] == 0
    conn.close()


def test_cli_calibrate_logs_model_run_only_when_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "syn.db"
    make_db(path)
    assert main(["calibrate", "--db", str(path), "--recalibrate", "platt", "--log-run"]) == 0
    assert "Logged model_runs row" in capsys.readouterr().out
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM model_runs").fetchone()[0] == 1
    conn.close()


def test_cli_calibrate_missing_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["calibrate", "--db", str(tmp_path / "nope.db")]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_calibrate_read_only_on_smoke_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if not SMOKE_DB.exists():
        pytest.skip("smoke DB not present")
    copy = tmp_path / "smoke.db"
    src = sqlite3.connect(f"file:{SMOKE_DB}?mode=ro", uri=True)
    dst = sqlite3.connect(copy)
    src.backup(dst)
    dst.close()
    src.close()
    before = copy.read_bytes()
    assert main(["calibrate", "--db", str(copy)]) == 0
    out = capsys.readouterr().out
    assert "usable for the model: 0" in out
    assert "Not enough data to calibrate yet" in out
    assert copy.read_bytes() == before
