"""SatCocoaBot — West Africa cocoa weather-stress satellite signal on COCO.L."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd

from tradingbot.utils.runner import run_bot
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.bot import SatelliteBot


class SatCocoaBot(SatelliteBot):
    """November-April long COCO.L after an unusually wet or dry year in West Africa."""

    BOT_NAME: ClassVar[str] = "SatCocoaBot"
    UNIVERSE: ClassVar[tuple[str, ...]] = (rules.SOFTS_TICKERS["cocoa_westafrica"],)
    SHORTABLE: ClassVar[tuple[str, ...]] = UNIVERSE
    RULE_KEY: ClassVar[str] = "cocoa_westafrica"

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        return rules.cocoa_weights(data, as_of)


if __name__ == "__main__":
    run_bot(SatCocoaBot)
