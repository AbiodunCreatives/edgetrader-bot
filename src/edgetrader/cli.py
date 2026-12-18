"""Command-line interface (BUILD_SPEC.md section 11).

Implemented: version, config, record (M2, read-only data recorder),
calibrate (M3, baseline model calibration report),
paper (M4, simulated paper trading; never places real orders),
backtest and report (M6, read-only chronological replay and edge report).
The other subcommands report "not implemented" until their milestone.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from edgetrader import __version__
from edgetrader.config import load_settings

_FUTURE_COMMANDS: dict[str, str] = {
    "live": "M8",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edgetrader",
        description="Paper-first decision engine for BTC Up/Down 15m markets on Bayse Market.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the version")
    sub.add_parser("config", help="print the effective non-secret configuration")

    record = sub.add_parser("record", help="record Bayse books, BTC ticks and outcomes (read-only)")
    record.add_argument("--db", type=Path, default=None, help="SQLite path (default from config)")
    record.add_argument("--interval", type=float, default=5.0, help="seconds between cycles")
    record.add_argument(
        "--duration", type=float, default=None, help="stop after this many seconds (default: run)"
    )
    record.add_argument(
        "--discovery-interval", type=float, default=60.0, help="seconds between discovery refreshes"
    )
    record.add_argument(
        "--outcomes-interval", type=float, default=60.0, help="seconds between outcome checks"
    )
    record.add_argument(
        "--disagreement-bps",
        type=Decimal,
        default=Decimal("20"),
        help="flag BTC feeds differing by more than this many bps",
    )
    record.add_argument("--depth", type=int, default=10, help="order book levels per side")

    cal = sub.add_parser("calibrate", help="baseline model calibration report from recorded data")
    cal.add_argument("--db", type=Path, default=None, help="SQLite path (default from config)")
    cal.add_argument(
        "--min-samples",
        type=int,
        default=100,
        help="minimum evaluated forecasts before judging the model (default 100)",
    )
    cal.add_argument(
        "--recalibrate",
        choices=("none", "platt", "isotonic"),
        default="none",
        help="optional recalibration fitted on the training split only",
    )
    cal.add_argument(
        "--holdout-frac", type=float, default=0.3, help="chronological holdout fraction"
    )
    cal.add_argument(
        "--decision-offset",
        type=float,
        default=300.0,
        help="seconds before window end at which each forecast is made",
    )
    cal.add_argument(
        "--log-run",
        action="store_true",
        help="append a model_runs row (writes to the database; off by default)",
    )

    paper = sub.add_parser("paper", help="paper-trade with simulated orders (never real orders)")
    paper.add_argument("--db", type=Path, default=None, help="SQLite path (default from config)")
    paper.add_argument("--interval", type=float, default=5.0, help="seconds between cycles")
    paper.add_argument("--duration", type=float, default=None, help="stop after N seconds")
    paper.add_argument("--bankroll", type=Decimal, default=Decimal("1000"), help="paper bankroll")
    paper.add_argument("--kelly-frac", type=Decimal, default=None, help="Kelly fraction (<= 0.5)")
    paper.add_argument(
        "--k-sigma", type=Decimal, default=Decimal("1.0"), help="edge gate multiplier"
    )
    paper.add_argument(
        "--slippage-bps", type=Decimal, default=Decimal("50"), help="slippage buffer in bps of $1"
    )

    bt = sub.add_parser("backtest", help="replay recorded data chronologically (read-only)")
    rp = sub.add_parser("report", help="edge report from a chronological replay (read-only)")
    for p_ in (bt, rp):
        p_.add_argument("--db", type=Path, required=True, help="recorded SQLite database")
        p_.add_argument("--bankroll", type=Decimal, default=Decimal("1000"))
        p_.add_argument(
            "--min-trades", type=int, default=100, help="minimum trades before any verdict"
        )
        p_.add_argument("--json", action="store_true", help="print JSON instead of text")

    kill = sub.add_parser("kill", help="kill switch: on | off | status")
    kill.add_argument("action", choices=("on", "off", "status"))
    kill.add_argument("--db", type=Path, default=None, help="SQLite path (default from config)")
    kill.add_argument("--reason", default="manual", help="reason recorded when turning on")

    tg = sub.add_parser("telegram", help="Kairos Telegram ops bot (paper-only)")
    tg.add_argument("--db", type=Path, default=None, help="SQLite path (default from config)")
    tg.add_argument(
        "--preview",
        "--dry-run",
        action="store_true",
        help="offline read-only preview of /last, /status, /positions and /report",
    )

    la = sub.add_parser("live-auto", help="live NGN 200 Bayse auto-trader (starts disarmed; gated)")
    la.add_argument("--db", type=Path, default=None, help="dedicated live state DB")
    la.add_argument(
        "--i-understand-real-money",
        action="store_true",
        help="required together with TRADING_MODE=live and Bayse credentials",
    )
    la.add_argument("--dry-run", action="store_true", help="never place orders")
    la.add_argument("--duration", type=float, default=None, help="stop after N seconds")
    la.add_argument("--no-telegram", action="store_true", help="do not poll Telegram")

    for name, milestone in _FUTURE_COMMANDS.items():
        sub.add_parser(name, help=f"not implemented yet ({milestone})")
    return parser


def _run_record(args: argparse.Namespace) -> int:
    from edgetrader.data.btc_feeds import default_feeds
    from edgetrader.data.recorder import Recorder
    from edgetrader.logging_setup import setup_logging
    from edgetrader.store import db
    from edgetrader.venue.bayse import BaysePublicClient

    settings = load_settings()
    setup_logging(settings.log_level)
    log = logging.getLogger("edgetrader.record")

    db_path = args.db or settings.journal_db_path
    client = BaysePublicClient(base_url=settings.bayse_api_url)
    availability = client.check_availability()
    log.info(
        "availability check",
        extra={"reachable": availability.reachable, "detail": availability.detail},
    )
    if not availability.reachable:
        log.error("Bayse is not reachable; recorder not started")
        client.close()
        return 1

    feeds = default_feeds()
    conn = db.connect(db_path)
    recorder = Recorder(
        client=client,
        feeds=feeds,
        conn=conn,
        interval_s=args.interval,
        discovery_interval_s=args.discovery_interval,
        outcomes_interval_s=args.outcomes_interval,
        disagreement_bps=args.disagreement_bps,
        book_depth=args.depth,
    )
    try:
        recorder.run(duration_s=args.duration)
    finally:
        summary = recorder.summary()
        summary_db = {
            "db_markets": db.count_rows(conn, "markets"),
            "db_book_snapshots": db.count_rows(conn, "book_snapshots"),
            "db_btc_ticks": db.count_rows(conn, "btc_ticks"),
            "db_feed_checks": db.count_rows(conn, "feed_checks"),
            "db_outcomes": db.count_rows(conn, "outcomes"),
        }
        log.info("recorder summary", extra={**summary, **summary_db, "db": str(db_path)})
        conn.close()
        client.close()
        for feed in feeds:
            feed.close()
    return 0


def _run_calibrate(args: argparse.Namespace) -> int:
    import json
    import sqlite3

    from edgetrader.model.calibration import NAIVE_BRIER, NAIVE_LOG_LOSS, ScoreSet, evaluate
    from edgetrader.model.dataset import DatasetConfig, build_dataset
    from edgetrader.store import db

    settings = load_settings()
    db_path = args.db or settings.journal_db_path
    if not Path(db_path).exists():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 1

    # Read-only open: calibration never changes recorded data. The only write is
    # the model_runs log, and only when --log-run is given.
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cfg = DatasetConfig(decision_offset_seconds=args.decision_offset)
        data = build_dataset(conn, cfg)
    except sqlite3.DatabaseError as exc:
        print(f"cannot read recorder database {db_path}: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print("edgetrader calibrate: baseline model (BTC 15m Up/Down, Bayse)")
    print(f"database: {db_path} (opened read-only)")
    print(
        f"decision point: {args.decision_offset:g}s before window end; "
        f"resolved markets with a recorded outcome: {data.resolved_markets}"
    )
    if data.tick_range[0]:
        print(f"BTC tick history: {data.tick_range[0]} to {data.tick_range[1]}")
    else:
        print("BTC tick history: none recorded")
    print(f"resolved markets usable for the model: {len(data.rows)}")
    for reason, count in sorted(data.skipped.items()):
        print(f"  skipped {count}: {reason}")

    if not data.rows:
        print(
            "\nNot enough data to calibrate yet. A usable market needs a recorded outcome, "
            "a price to beat, and BTC ticks recorded before its decision time (including "
            "enough history to estimate volatility). Markets that resolved before recording "
            "started have outcomes but no tick history. No scores are reported."
        )
        return 0

    rows = sorted(data.rows, key=lambda r: r.decision_ts)
    report = evaluate(
        [r.p_hat for r in rows],
        [r.outcome_up for r in rows],
        market_probs=[r.p_market for r in rows],
        recalibrate=args.recalibrate,
        holdout_frac=args.holdout_frac,
        min_samples=args.min_samples,
    )

    def fmt(value: float | None, digits: int = 4) -> str:
        return "n/a" if value is None else f"{value:.{digits}f}"

    def line(name: str, s: ScoreSet | None) -> str:
        if s is None:
            return f"  {name:<28} n/a"
        return (
            f"  {name:<28} n={s.n:<5} Brier={fmt(s.brier)}  log loss={fmt(s.log_loss)}  "
            f"slope={fmt(s.slope, 3)}  intercept={fmt(s.intercept, 3)}"
        )

    print(
        f"\nSplit (chronological): train={report.n_train}, holdout={report.n_holdout} "
        f"(holdout fraction {args.holdout_frac:g}); recalibration: {args.recalibrate}"
    )
    print("Scores (lower Brier / log loss is better):")
    print(line("baseline, all forecasts", report.raw_all))
    print(line("baseline, holdout", report.raw_holdout))
    if report.recalibrated_holdout is not None:
        print(line(f"{args.recalibrate} recalibrated, holdout", report.recalibrated_holdout))
    if report.market_holdout is not None:
        print(line("market mid, holdout", report.market_holdout))
    print(
        f"  {'naive 50% baseline':<28}        Brier={NAIVE_BRIER:.4f}  "
        f"log loss={NAIVE_LOG_LOSS:.4f}"
    )
    print("  slope/intercept: logistic calibration fit; 1 and 0 mean perfectly calibrated.")

    print("\nReliability table on the evaluated holdout (5% bins, non-empty only):")
    print("  bin          count  mean forecast  Up frequency  gap")
    for b in report.reliability:
        if b.count:
            print(
                f"  {b.lower:.2f}-{b.upper:.2f}    {b.count:>5}  {fmt(b.mean_predicted):>13}  "
                f"{fmt(b.empirical_up_frequency):>12}  {fmt(b.gap)}"
            )
    if report.sigma_p_empirical is None:
        print(
            "\nEmpirical sigma_p: not estimated (holdout smaller than --min-samples); "
            "the model keeps its conservative default."
        )
    else:
        print(f"\nEmpirical sigma_p (sqrt of holdout Brier): {report.sigma_p_empirical:.4f}")
    for note in report.notes:
        print(f"note: {note}")
    print(f"\nVerdict: {report.verdict}")
    print(
        "Note: forecasts use Coinbase/Kraken spot as a stand-in for the Chainlink 60s TWAP "
        "that settles these markets. No performance claim is made."
    )

    if args.log_run:
        wconn = db.connect(db_path)
        try:
            previous = db.count_model_runs(wconn, "baseline")
            metrics = {
                "n_total": report.n_total,
                "n_holdout": report.n_holdout,
                "brier_holdout": report.raw_holdout.brier,
                "log_loss_holdout": report.raw_holdout.log_loss,
                "brier_all": report.raw_all.brier,
                "log_loss_all": report.raw_all.log_loss,
                "recalibrated_brier_holdout": (
                    report.recalibrated_holdout.brier if report.recalibrated_holdout else None
                ),
                "sigma_p_empirical": report.sigma_p_empirical,
                "verdict": report.verdict,
            }
            params = {
                "decision_offset_seconds": args.decision_offset,
                "holdout_frac": args.holdout_frac,
                "min_samples": args.min_samples,
                "recalibrate": args.recalibrate,
                "recalibrator": report.recalibrator_params,
            }
            run_id = db.insert_model_run(
                wconn,
                "baseline",
                f"recalibrate={args.recalibrate}",
                json.dumps(params),
                json.dumps(metrics),
                f"run #{previous + 1} for this model; compare variants with care",
            )
        finally:
            wconn.close()
        print(f"\nLogged model_runs row id={run_id} (run #{previous + 1} for baseline).")
    return 0


def _run_paper(args: argparse.Namespace) -> int:
    from edgetrader.data.btc_feeds import default_feeds
    from edgetrader.exec.runner import PaperConfig, PaperRunner
    from edgetrader.logging_setup import setup_logging
    from edgetrader.store import db
    from edgetrader.strategy.engine import EngineConfig
    from edgetrader.venue.bayse import BaysePublicClient

    settings = load_settings()
    setup_logging(settings.log_level)
    log = logging.getLogger("edgetrader.paper")
    if not settings.is_paper:
        log.warning("TRADING_MODE is not paper, but the paper command only simulates orders")

    kelly_frac = args.kelly_frac if args.kelly_frac is not None else settings.kelly_fraction
    try:
        engine = EngineConfig(
            k_sigma=args.k_sigma,
            slippage_buffer=args.slippage_bps / Decimal(10000),
            kelly_fraction=kelly_frac,
        )
    except ValueError as exc:
        print(f"invalid paper settings: {exc}", file=sys.stderr)
        return 2
    if args.bankroll <= 0:
        print("--bankroll must be positive", file=sys.stderr)
        return 2

    db_path = args.db or settings.journal_db_path
    client = BaysePublicClient(base_url=settings.bayse_api_url)
    availability = client.check_availability()
    log.info(
        "availability check",
        extra={"reachable": availability.reachable, "detail": availability.detail},
    )
    if not availability.reachable:
        log.error("Bayse is not reachable; paper runner not started")
        client.close()
        return 1
    feeds = default_feeds()
    conn = db.connect(db_path)
    runner = PaperRunner(
        client,
        feeds,
        conn,
        PaperConfig(
            interval_s=args.interval,
            bankroll=args.bankroll,
            engine=engine,
            kill_switch_path=settings.kill_switch_path,
        ),
    )
    try:
        runner.run(duration_s=args.duration)
    finally:
        summary = runner.summary()
        summary.update(
            {
                f"db_{t}": db.count_rows(conn, t)
                for t in ("decisions", "orders", "fills", "positions")
            }
        )
        log.info("paper summary", extra={**summary, "db": str(db_path)})
        conn.close()
        client.close()
        for feed in feeds:
            feed.close()
    return 0


def _run_kill(args: argparse.Namespace) -> int:
    from edgetrader.risk.kill_switch import KillSwitch
    from edgetrader.store import db

    settings = load_settings()
    db_path = args.db or settings.journal_db_path
    conn = db.connect(db_path)
    try:
        switch = KillSwitch(conn, settings.kill_switch_path)
        if args.action == "on":
            state = switch.trip(args.reason)
        elif args.action == "off":
            state = switch.clear()
        else:
            state = switch.state()
    finally:
        conn.close()
    print(
        f"kill switch: {'TRIPPED' if state.tripped else 'clear'}"
        + (
            f" (source={state.source}, reason={state.reason}, at={state.tripped_at_utc})"
            if state.tripped
            else ""
        )
    )
    if args.action == "on":
        print("Open paper orders are cancelled on the runner's next cycle; new orders are blocked.")
    return 0


def _open_readonly(path: Path) -> Any:
    import sqlite3

    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _run_backtest_or_report(args: argparse.Namespace) -> int:
    import json
    import sqlite3
    from collections import Counter

    from edgetrader.backtest.replay import BacktestConfig, run_backtest
    from edgetrader.model.calibration import brier_score, log_loss
    from edgetrader.report.metrics import clv_verdict, summarize_trades

    if not args.db.exists():
        print(f"database not found: {args.db}", file=sys.stderr)
        return 1
    try:
        conn = _open_readonly(args.db)
        try:
            result = run_backtest(conn, BacktestConfig(bankroll=args.bankroll))
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        print(f"cannot read database {args.db}: {exc}", file=sys.stderr)
        return 1

    trades = [t for t in result.trades if t.settled_at is not None]
    stats = summarize_trades(
        pnls=[t.pnl for t in trades],
        costs=[t.cost for t in trades],
        fees=[t.fee for t in trades],
        wins=[bool(t.won) for t in trades],
        edges=[t.edge for t in trades],
        clvs=[t.clv for t in trades],
        equity_curve=[v for _, v in result.equity_curve] or [result.bankroll_start],
        min_trades=args.min_trades,
    )
    enters = sum(1 for d in result.decisions if d.action == "ENTER")
    reasons: Counter[str] = Counter()
    for d in result.decisions:
        if d.action == "PASS":
            reasons.update(d.reasons)

    # Calibration on one forecast per replayed market (first decision with a model estimate).
    first: dict[str, Any] = {}
    for d in result.decisions:
        if d.p_up is not None and d.outcome_up is not None and d.market_id not in first:
            first[d.market_id] = d
    cal_rows = list(first.values())
    model_brier = market_brier = None
    model_ll = None
    if cal_rows:
        model_brier = brier_score([d.p_up for d in cal_rows], [d.outcome_up for d in cal_rows])
        model_ll = log_loss([d.p_up for d in cal_rows], [d.outcome_up for d in cal_rows])
        mk = [d for d in cal_rows if d.market_p_up is not None]
        if mk:
            market_brier = brier_score([d.market_p_up for d in mk], [d.outcome_up for d in mk])

    def f(x: Any, n: int = 4) -> str:
        return "n/a" if x is None else f"{float(x):.{n}f}"

    payload = {
        "database": str(args.db),
        "markets_total": result.markets_total,
        "markets_resolved": result.markets_resolved,
        "markets_replayed": result.markets_replayed,
        "skipped": result.skipped,
        "decisions": len(result.decisions),
        "enter_decisions": enters,
        "pass_reasons": dict(reasons),
        "orders": len(result.orders),
        "trades_settled": stats.n_trades,
        "wins": stats.wins,
        "hit_rate": stats.hit_rate,
        "gross_pnl": str(stats.gross_pnl),
        "fees": str(stats.fees),
        "net_pnl": str(stats.net_pnl),
        "avg_net_return": stats.avg_net_return,
        "avg_edge_at_entry": stats.avg_edge,
        "max_drawdown": str(stats.max_drawdown),
        "bankroll_start": str(result.bankroll_start),
        "bankroll_end": str(result.bankroll_end),
        "return_ci_95": ([stats.return_ci.low, stats.return_ci.high] if stats.return_ci else None),
        "clv_trades": stats.n_clv,
        "avg_clv": stats.avg_clv,
        "clv_ci_95": [stats.clv_ci.low, stats.clv_ci.high] if stats.clv_ci else None,
        "clv_verdict": clv_verdict(stats.n_clv, stats.clv_ci),
        "calibration_markets": len(cal_rows),
        "model_brier": model_brier,
        "model_log_loss": model_ll,
        "market_brier": market_brier,
        "lookahead_violations": result.lookahead_violations,
        "verdict": stats.verdict,
    }
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0

    title = "backtest" if args.command == "backtest" else "report"
    print(f"edgetrader {title}: chronological replay (read-only)")
    print(f"database: {args.db}")
    print(
        f"markets: {result.markets_total} total, {result.markets_resolved} resolved, "
        f"{result.markets_replayed} replayed"
    )
    for reason, count in sorted(result.skipped.items()):
        print(f"  skipped {count}: {reason}")
    print(
        f"decisions: {len(result.decisions)} ({enters} ENTER, "
        f"{len(result.decisions) - enters} PASS); orders: {len(result.orders)}; "
        f"settled trades: {stats.n_trades}"
    )
    for reason, count in reasons.most_common(8):
        print(f"  PASS {reason}: {count}")
    print("\nTrades (net of Bayse fees):")
    print(f"  wins / trades:     {stats.wins} / {stats.n_trades}  hit rate {f(stats.hit_rate)}")
    print(f"  gross P&L:         {stats.gross_pnl:.4f}")
    print(f"  fees:              {stats.fees:.4f}")
    print(f"  net P&L:           {stats.net_pnl:.4f}")
    print(f"  avg net return:    {f(stats.avg_net_return)}")
    if stats.return_ci:
        print(f"  95% bootstrap CI:  [{stats.return_ci.low:.4f}, {stats.return_ci.high:.4f}]")
    print(f"  avg edge at entry: {f(stats.avg_edge)}")
    print(f"  max drawdown:      {stats.max_drawdown:.4f}")
    print(f"  bankroll:          {result.bankroll_start} -> {result.bankroll_end}")
    print("\nClosing-line value (closing mid of bought side minus entry price):")
    print(f"  trades with CLV:   {stats.n_clv}   avg CLV {f(stats.avg_clv)}")
    if stats.clv_ci:
        print(f"  95% bootstrap CI:  [{stats.clv_ci.low:.4f}, {stats.clv_ci.high:.4f}]")
    print(f"  {clv_verdict(stats.n_clv, stats.clv_ci)}")
    print("\nCalibration (first model forecast per replayed market):")
    print(
        f"  markets {len(cal_rows)}  model Brier {f(model_brier)}  "
        f"model log loss {f(model_ll)}  market Brier {f(market_brier)}  "
        "(naive 50%: Brier 0.25, log loss 0.6931)"
    )
    print(f"\nLookahead violations detected: {result.lookahead_violations}")
    print(f"Verdict: {stats.verdict}")
    return 0


def _run_telegram(args: argparse.Namespace) -> int:
    from edgetrader.logging_setup import setup_logging
    from edgetrader.telegram.alerts import AlertWatcher
    from edgetrader.telegram.bot import (
        CommandHandler,
        TelegramClient,
        TelegramConfig,
        preview,
        run_polling,
    )

    settings = load_settings()
    db_path = args.db or settings.journal_db_path
    if args.preview:
        if not db_path.exists():
            print(f"database not found: {db_path}", file=sys.stderr)
            return 1
        print(preview(db_path, settings.kill_switch_path))
        return 0
    config = TelegramConfig.from_env()
    if not config.token:
        print(
            "TELEGRAM_BOT_TOKEN is not set; use --preview for an offline preview", file=sys.stderr
        )
        return 2
    if not config.allowed_chat_ids:
        print(
            "TELEGRAM_ALLOWED_CHAT_IDS is empty; refusing to start (fail closed)",
            file=sys.stderr,
        )
        return 2
    setup_logging(settings.log_level)
    handler = CommandHandler(db_path, config, settings.kill_switch_path)
    client = TelegramClient(config.token)
    logging.getLogger("edgetrader.telegram").info(
        "kairos telegram bot started (paper-only)",
        extra={"allowed_chats": len(config.allowed_chat_ids)},
    )
    with contextlib.suppress(KeyboardInterrupt):
        run_polling(client, handler, watcher=AlertWatcher(db_path, settings.kill_switch_path))
    return 0


def _run_live_auto(args: argparse.Namespace) -> int:
    import os

    from edgetrader.exec.live_runner import DEFAULT_LIVE_DB, build_from_env, run
    from edgetrader.logging_setup import setup_logging
    from edgetrader.telegram.bot import TelegramClient

    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    trader, tg_config = build_from_env(
        understand_flag=args.i_understand_real_money and not args.dry_run,
        db_path=args.db or DEFAULT_LIVE_DB,
    )
    mode = "LIVE-CAPABLE (starts disarmed)" if trader.live_allowed else "DRY-RUN"
    print(f"live-auto: {mode}; gate: {', '.join(trader.gate_reasons) or 'open'}")
    tg = None
    if not args.no_telegram:
        if not tg_config.token or not tg_config.allowed_chat_ids:
            print(
                "Telegram token/allowlist not set; refusing to start without --no-telegram",
                file=sys.stderr,
            )
            return 2
        tg = TelegramClient(tg_config.token)
    trader.preload()
    try:
        run(trader, tg, tg_config, duration_s=args.duration)
    finally:
        trader.store.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command: str = args.command

    if command == "version":
        print(f"edgetrader {__version__}")
        return 0

    if command == "config":
        settings = load_settings()
        print(f"trading_mode={settings.trading_mode.value}")
        print(f"venue={settings.venue.value}")
        print(f"asset={settings.asset}")
        print(f"market_window_minutes={settings.market_window_minutes}")
        print(f"kelly_fraction={settings.kelly_fraction}")
        print(f"journal_db_path={settings.journal_db_path}")
        print(f"bayse_api_url={settings.bayse_api_url}")
        return 0

    if command == "record":
        return _run_record(args)

    if command == "calibrate":
        return _run_calibrate(args)

    if command == "paper":
        return _run_paper(args)

    if command == "kill":
        return _run_kill(args)

    if command == "live-auto":
        return _run_live_auto(args)

    if command == "telegram":
        return _run_telegram(args)

    if command in ("backtest", "report"):
        return _run_backtest_or_report(args)

    if command == "live":
        settings = load_settings()
        print(
            "live trading is not implemented (planned for M8, behind hard gates). "
            f"Current TRADING_MODE={settings.trading_mode.value}.",
            file=sys.stderr,
        )
        return 2

    if command in _FUTURE_COMMANDS:
        print(
            f"'{command}' is not implemented yet (planned for {_FUTURE_COMMANDS[command]}).",
            file=sys.stderr,
        )
        return 2

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
