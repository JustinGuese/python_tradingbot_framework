"""SatGasStorageBot — trade the gas storage report against what the week's weather explains."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import gas_storage
from tradingbot.utils.satellite.bot import SatelliteBot


class SatGasStorageBot(SatelliteBot):
    """Short UNG after more gas stayed in storage than the weather explains, long after less."""

    BOT_NAME: ClassVar[str] = "SatGasStorageBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = (gas_storage.TICKER,)
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "gas_storage"
    # EIA history starts 2010 and the model needs three years.
    MIN_BAR_DATE: ClassVar[str | None] = "2013-02-01"

    def _required_series(self) -> tuple[tuple[str, str, str], ...]:
        return gas_storage.SERIES

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return gas_storage.gas_storage_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatGasStorageBot)
