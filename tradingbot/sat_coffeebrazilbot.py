"""SatCoffeeBrazilBot — Brazil coffee weather-stress satellite signal on COFF.L."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.bot import SatelliteBot


class SatCoffeeBrazilBot(SatelliteBot):
    """Long/short COFF.L from Brazil coffee-belt rain, soil moisture, and heat."""

    BOT_NAME: ClassVar[str] = "SatCoffeeBrazilBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = (rules.SOFTS_TICKERS["coffee_brazil"],)
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "coffee_brazil"
    # Yahoo's COFF.L history before February 2019 is rounded or stale and jumps up to 20x.
    MIN_BAR_DATE: ClassVar[str | None] = "2019-02-01"

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return rules.coffee_brazil_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatCoffeeBrazilBot)
