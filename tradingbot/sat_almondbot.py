"""SatAlmondBot — California almond bloom weather model on SHV.AX and JBSS."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.bot import SatelliteBot


class SatAlmondBot(SatelliteBot):
    """Walk-forward almond model: April-August long SHV.AX, short JBSS on a forecast short crop."""

    BOT_NAME: ClassVar[str] = "SatAlmondBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = (rules.ALMOND_GROW_TICKER, rules.ALMOND_PROC_TICKER)
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "almond"
    # The walk-forward model needs eight training crops; its first call is April 2013.
    MIN_BAR_DATE: ClassVar[str | None] = "2013-04-01"

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return rules.almond_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatAlmondBot)
