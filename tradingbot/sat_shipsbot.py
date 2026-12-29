"""SatShipsBot — Sentinel-2 LA/Long Beach port congestion signal on MATX."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.bot import SatelliteBot


class SatShipsBot(SatelliteBot):
    """Long MATX when prior-month LA/Long Beach median ship count z > 1 vs 2019."""

    BOT_NAME: ClassVar[str] = "SatShipsBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = (rules.SHIPS_TICKER,)
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "ships"
    # 2019 is the baseline the counts are compared with.
    MIN_BAR_DATE: ClassVar[str | None] = "2020-01-01"

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return rules.ships_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatShipsBot)
