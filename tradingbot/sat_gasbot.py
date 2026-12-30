"""SatGasBot — winter natural gas short on UNG with a GEFS week-1 forecast veto."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.bot import SatelliteBot


class SatGasBot(SatelliteBot):
    """Winter short UNG, lifted when the GEFS days 1-7 degree-day anomaly is high."""

    BOT_NAME: ClassVar[str] = "SatGasBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = (rules.GAS_TICKER,)
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "gas"
    # GEFS history starts 2012 and the z-score needs 26 weeks.
    MIN_BAR_DATE: ClassVar[str | None] = "2013-01-01"

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return rules.gas_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatGasBot)
