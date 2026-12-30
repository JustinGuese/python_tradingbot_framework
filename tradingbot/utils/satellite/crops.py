"""One weather (or greenness) rule across four crop ETFs.

The rule is the coffee-Brazil one, unchanged, applied only inside each crop's
growing season. Spec: docs/backtests/satellite-improvements-spec-2026-12.md.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd

from tradingbot.utils.satellite import rules

# ETF -> (belt in rules.WEATHER_REGIONS, months of the signal that count)
CROPS: dict[str, tuple[str, tuple[int, ...]]] = {
    "CORN": ("corn_us", (4, 5, 6, 7, 8, 9)),
    "SOYB": ("soy_us", (5, 6, 7, 8, 9)),
    "WEAT": ("wheat_us", (3, 4, 5, 6)),
    "CANE": ("sugar_br", (10, 11, 12, 1, 2, 3)),
}
CROP_WEIGHT = 1.0 / len(CROPS)

# NOAA STAR (country, province id) per belt: the same states as the weather points.
VEG_STATES: dict[str, tuple[tuple[str, int], ...]] = {
    "corn_us": (("USA", 16), ("USA", 14), ("USA", 28), ("USA", 24)),
    "soy_us": (("USA", 14), ("USA", 16), ("USA", 24), ("USA", 15)),
    "wheat_us": (("USA", 17), ("USA", 37)),
    "sugar_br": (("BRA", 25),),
}
VEG_SOURCE = "vhi"
VEG_VARIABLE = "SMN"  # raw smoothed NDVI; VCI/VHI are scaled on the full record
VEG_LAG_DAYS = 14
VEG_MIN_WEEKS = 3  # weekly readings needed for a monthly mean

CROP_SERIES: tuple[tuple[str, str, str], ...] = tuple(
    (rules.POWER_SOURCE, region, var) for region, _ in CROPS.values() for var in rules.SOFTS_VARS
)
VEG_SERIES: tuple[tuple[str, str, str], ...] = tuple((VEG_SOURCE, region, VEG_VARIABLE) for region, _ in CROPS.values())


def signal_month(as_of: pd.Timestamp, lag_days: int) -> pd.Period:
    """Latest month M with month_end(M) + lag_days <= as_of."""
    cand = as_of.to_period("M") - 1
    while cand.to_timestamp(how="end").normalize() + pd.Timedelta(days=lag_days) > as_of:
        cand -= 1
    return cand


def weather_stress(region: str, data: Mapping[str, pd.Series], as_of: pd.Timestamp) -> pd.Series:
    """Monthly composite of dry and hot, positive = stressed crop."""
    return rules.softs_features(region, data, as_of=as_of)["composite"]


def veg_stress(region: str, data: Mapping[str, pd.Series], as_of: pd.Timestamp) -> pd.Series:
    """Monthly minus-z of the 3-month mean greenness, positive = poor crop."""
    weekly = data.get(rules.series_key(region, VEG_VARIABLE))
    mon = rules.monthly_mean(weekly, min_days=VEG_MIN_WEEKS, as_of=as_of)
    if mon.empty:
        return mon
    mon = mon.reindex(pd.period_range(mon.index.min(), mon.index.max(), freq="M"))
    return -rules.pastz(mon.rolling(rules.SOFTS_ROLL_MONTHS, min_periods=rules.SOFTS_ROLL_MONTHS).mean())


def _weights(data, as_of, stress, lag_days: int) -> dict[str, float] | None:
    as_of_ts = rules._as_of_ts(as_of)
    month = signal_month(as_of_ts, lag_days)
    out: dict[str, float] = {}
    for ticker, (region, season) in CROPS.items():
        if month.month not in season:
            continue
        values = stress(region, data, as_of_ts)
        value = float(values.get(month, np.nan))
        if not np.isfinite(value):
            return None  # a missing belt must not read as "close that position"
        if abs(value) > rules.SOFTS_BAND:
            out[ticker] = CROP_WEIGHT if value > 0.0 else -CROP_WEIGHT
    return out


def crop_weights(data: Mapping[str, pd.Series], as_of) -> dict[str, float] | None:
    return _weights(data, as_of, weather_stress, rules.SOFTS_LAG_DAYS)


def veg_weights(data: Mapping[str, pd.Series], as_of, lag_days: int = VEG_LAG_DAYS) -> dict[str, float] | None:
    return _weights(data, as_of, veg_stress, lag_days)
