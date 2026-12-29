"""SatOutageBot — Sentinel-5P NO2 fertilizer plant outage signal on CF and NTR."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.bot import SatelliteBot


class SatOutageBot(SatelliteBot):
    """Long CF/NTR on rival NO2 outages; short own-site outages; gross <= 1.0."""

    BOT_NAME: ClassVar[str] = "SatOutageBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = tuple(
        dict.fromkeys((*rules.OUTAGE_RIVAL_WEIGHTS, *rules.OUTAGE_OWN_SITES.values()))
    )
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "outage"
    # NO2 starts 2019 and the baseline needs a year.
    MIN_BAR_DATE: ClassVar[str | None] = "2020-01-01"

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return rules.outage_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatOutageBot)
