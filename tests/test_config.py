"""Tests for settings defaults and the CLI stub."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from edgetrader.cli import main
from edgetrader.config import Settings, TradingMode, Venue


def make_settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for key in ("TRADING_MODE", "VENUE", "ASSET", "MARKET_WINDOW_MINUTES", "KELLY_FRACTION"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # "_env_file" is a pydantic-settings init argument that mypy cannot see on the subclass.
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_defaults_are_paper_bayse_btc(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(monkeypatch)
    assert settings.trading_mode is TradingMode.PAPER
    assert settings.venue is Venue.BAYSE
    assert settings.asset == "BTC"
    assert settings.market_window_minutes == 15
    assert settings.kelly_fraction == Decimal("0.25")
    assert settings.is_paper


def test_bayse_url_defaults_to_verified_public_api(monkeypatch: pytest.MonkeyPatch) -> None:
    assert make_settings(monkeypatch).bayse_api_url == "https://relay.bayse.markets"


def test_live_mode_from_env_is_parsed_but_not_acted_on(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(monkeypatch, TRADING_MODE="live")
    assert settings.trading_mode is TradingMode.LIVE
    assert not settings.is_paper


def test_invalid_mode_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        make_settings(monkeypatch, TRADING_MODE="yolo")


def test_non_btc_asset_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        make_settings(monkeypatch, ASSET="ETH")


def test_non_15m_window_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        make_settings(monkeypatch, MARKET_WINDOW_MINUTES="5")


def test_kelly_fraction_above_half_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        make_settings(monkeypatch, KELLY_FRACTION="0.75")


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == 0
    assert "edgetrader" in capsys.readouterr().out


def test_cli_config_shows_paper(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TRADING_MODE", raising=False)
    assert main(["config"]) == 0
    assert "trading_mode=paper" in capsys.readouterr().out


def test_cli_future_commands_report_not_implemented(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("paper", "backtest", "report", "calibrate", "kill", "live"):
        assert main([command]) == 2
        assert "not implemented" in capsys.readouterr().err
