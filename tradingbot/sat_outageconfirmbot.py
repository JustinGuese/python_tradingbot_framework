"""SatOutageConfirmedBot — SatOutageBot with alerts that had to persist and a news veto."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.sat_outagebot import SatOutageBot
from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import outage_confirm

logger = logging.getLogger(__name__)


class SatOutageConfirmedBot(SatOutageBot):
    """Same positions as SatOutageBot, entered only on confirmed, un-vetoed alerts."""

    BOT_NAME: ClassVar[str] = "SatOutageConfirmedBot"
    _live: bool = False  # backtests call targetWeights directly and cannot replay news

    def makeOneIteration(self) -> int:
        self._live = True
        return super().makeOneIteration()

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        sites = outage_confirm.active_sites(data, as_of)
        if sites is None:
            return None
        if self._live:
            held = {sym for sym, qty in self.dbBot.portfolio.items() if sym != "USD" and qty}
            sites = {
                site: alert
                for site, alert in sites.items()
                if held & set(outage_confirm.site_legs(site)) or not outage_confirm.vetoed(site, alert)
            }
        return outage_confirm.weights_for(sites)


if __name__ == "__main__":
    run_bot(SatOutageConfirmedBot)
