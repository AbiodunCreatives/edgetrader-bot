"""Command-line interface (BUILD_SPEC.md section 11).

M1 ships only ``edgetrader version`` and ``edgetrader config``. The other
subcommands are registered but report "not implemented" until their milestone.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from edgetrader import __version__
from edgetrader.config import load_settings

_FUTURE_COMMANDS: dict[str, str] = {
    "record": "M2",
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
    for name, milestone in _FUTURE_COMMANDS.items():
        sub.add_parser(name, help=f"not implemented yet ({milestone})")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args, _unknown = build_parser().parse_known_args(argv)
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
        return 0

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
