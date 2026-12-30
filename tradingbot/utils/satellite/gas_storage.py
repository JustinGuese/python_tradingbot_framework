"""Weekly EIA gas storage against what the week's weather explains.

Spec: docs/backtests/satellite-improvements-spec-2026-12.md. The expected change is
an ordinary least-squares fit on degree days and season over earlier weeks only.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd

from tradingbot.utils.satellite import rules

EIA_SOURCE = "eia"
EIA_REGION = "lower48"
EIA_VARIABLE = "storage_bcf"
TICKER = "UNG"
MIN_WEEKS = 156
BAND = 0.5
MAX_AGE_DAYS = 20  # a report older than this is a dead feed, not a signal

SERIES: tuple[tuple[str, str, str], ...] = (
    (EIA_SOURCE, EIA_REGION, EIA_VARIABLE),
    (rules.POWER_SOURCE, rules.GAS_WEATHER_REGION, rules.GAS_WEATHER_VAR),
)


def weekly_table(storage: pd.Series, temps: pd.Series) -> pd.DataFrame:
    """One row per storage week: change, degree days and season."""
    change = storage.diff()[storage.index.to_series().diff().dt.days == 7]
    daily = temps.asfreq("D")
    hdd = (rules.GAS_BASE_TEMP_C - daily).clip(lower=0).rolling(7, min_periods=7).sum()
    cdd = (daily - rules.GAS_BASE_TEMP_C).clip(lower=0).rolling(7, min_periods=7).sum()
    angle = 2 * np.pi * change.index.dayofyear.to_numpy() / 365.25
    table = pd.DataFrame(
        {
            "change": change,
            "hdd": hdd.reindex(change.index),
            "cdd": cdd.reindex(change.index),
            "sin": np.sin(angle),
            "cos": np.cos(angle),
        },
        index=change.index,
    )
    return table.dropna()


def surprise_z(table: pd.DataFrame) -> float:
    """(actual - expected) for the last row over the spread of the earlier fit's residuals."""
    if len(table) <= MIN_WEEKS:
        return float("nan")
    x = np.column_stack([np.ones(len(table)), table[["hdd", "cdd", "sin", "cos"]].to_numpy(dtype=float)])
    y = table["change"].to_numpy(dtype=float)
    coef = np.linalg.lstsq(x[:-1], y[:-1], rcond=None)[0]
    spread = float(np.std(y[:-1] - x[:-1] @ coef, ddof=x.shape[1]))
    return float((y[-1] - x[-1] @ coef) / spread) if spread > 0 else float("nan")


def gas_storage_weights(data: Mapping[str, pd.Series], as_of) -> dict[str, float] | None:
    """Short UNG after a week that left more gas in storage than its weather explains, long after less."""
    as_of_ts = rules._as_of_ts(as_of)
    storage = rules._get_series(data, EIA_REGION, EIA_VARIABLE, as_of=as_of_ts)
    temps = rules._get_series(data, rules.GAS_WEATHER_REGION, rules.GAS_WEATHER_VAR, as_of=as_of_ts)
    if storage.empty or temps.empty:
        return None
    if (as_of_ts - storage.index[-1]).days > MAX_AGE_DAYS:
        return {}
    table = weekly_table(storage, temps)
    if table.empty or table.index[-1] != storage.index[-1]:
        return None  # the newest report has no weather yet
    z = surprise_z(table)
    if not np.isfinite(z):
        return None
    if abs(z) <= BAND:
        return {}
    return {TICKER: -1.0 if z > 0 else 1.0}
