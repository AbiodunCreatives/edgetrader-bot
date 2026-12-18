"""Command-line interface (BUILD_SPEC.md section 11).

Implemented: version, config, record (M2, read-only data recorder).
The other subcommands report "not implemented" until their milestone.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from edgetrader import __version__
from edgetrader.config import load_settings

_FUTURE_COMMANDS: dict[str, str] = {
    "paper": "M4",
    "backtest": "M7",
    "report": "M6",
    "calibrate": "M3",
    "kill": "M5",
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
