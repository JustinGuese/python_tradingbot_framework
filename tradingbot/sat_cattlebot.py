"""SatCattleBot — Australian pasture soil-moisture signal on ELD.AX and AAC.AX."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.bot import SatelliteBot


class SatCattleBot(SatelliteBot):
    """Long ELD.AX and AAC.AX (0.5 each) while lagged cattle_au soil moisture is rising."""

    BOT_NAME: ClassVar[str] = "SatCattleBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = rules.CATTLE_TICKERS
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "cattle"

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return rules.cattle_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatCattleBot)
