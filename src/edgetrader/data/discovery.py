"""Find the active and next BTC Up/Down 15-minute markets (BUILD_SPEC.md section 4.1)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from edgetrader.timeutil import utc_now
from edgetrader.venue.base import MarketInfo
from edgetrader.venue.bayse import WINDOW, BaysePublicClient, window_start_for

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Discovery:
    active: MarketInfo | None
    upcoming: MarketInfo | None
    checked_ts: datetime

    @property
    def markets(self) -> list[MarketInfo]:
        return [m for m in (self.active, self.upcoming) if m is not None]


def discover(client: BaysePublicClient, now: datetime | None = None) -> Discovery:
    """Return the market for the window containing now, and the next window's market.

    The window start is derived from the clock (15-minute aligned, UTC) and the
    observed slug pattern btc-up-or-down-15m-<start epoch ms>. A missing market
    (HTTP 404) is returned as None rather than guessed.
    """
    moment = now or utc_now()
    start = window_start_for(moment)
    active = client.get_market_for_window(start)
    upcoming = client.get_market_for_window(start + WINDOW)
    if active is None:
        log.warning("active BTC 15m market not found", extra={"window_start": start.isoformat()})
    return Discovery(active=active, upcoming=upcoming, checked_ts=moment)


def next_window_start(moment: datetime) -> datetime:
    return window_start_for(moment) + timedelta(minutes=15)
