"""SatCropBot — one dry-and-hot weather rule across corn, soybean, wheat and sugar ETFs."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import crops
from tradingbot.utils.satellite.bot import SatelliteBot


class SatCropBot(SatelliteBot):
    """Long a crop ETF whose belt is dry and hot in season, short when benign."""

    BOT_NAME: ClassVar[str] = "SatCropBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = tuple(crops.CROPS)
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "crops"
    MIN_BAR_DATE: ClassVar[str | None] = "2011-10-01"

    def _required_series(self) -> tuple[tuple[str, str, str], ...]:
        return crops.CROP_SERIES

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return crops.crop_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatCropBot)
