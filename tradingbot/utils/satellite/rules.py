"""Pure point-in-time satellite trading rules and crop-forecast models.

Ported directly from the PR #4 research scripts in:
- ``scripts/onetime_soft_commodities/analyze.py`` & ``regions.py``
- ``scripts/onetime_satellite_ideas/analyze.py`` & ``regions.py``
- ``scripts/onetime_satellite_outages/common.py``

Every ``..._weights(data, as_of)`` function is pure and returns:
- ``dict[str, float]``: target portfolio weights (``{}`` means flat)
- ``None``: required data is missing, stale, or still in warmup (hold)

Canonical input contract:
- ``data``: ``Mapping[str, pd.Series]`` keyed by ``series_key(region, variable)``
  (i.e. ``f"{region}|{variable}"``), where each Series is indexed by ``obs_date``
  (``DatetimeIndex``) as returned by ``store.observations(...)`` or
  ``store.as_of_series(...)``.
- ``as_of``: ``date | datetime | pd.Timestamp | str``. All functions ignore any
  observation with ``obs_date > as_of`` and enforce each rule's publication lag.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingbot.utils.market_calendar import sessions_between

DateLike = date | datetime | pd.Timestamp | str

# ---------------------------------------------------------------------------
# Sources, regions, variables, and rule constants
# ---------------------------------------------------------------------------

TRUTH_DIR = Path(__file__).resolve().parent / "truth"

POWER_SOURCE = "power"
GEFS_SOURCE = "gefs"
SENTINEL2_SOURCE = "sentinel2"
S5P_SOURCE = "s5p"

MAX_GROSS = 1.0
MONTHLY_MIN_DAYS = 25
PASTZ_MIN_PERIODS = 8

# Exact region coordinates from PR #4 regions.py files.
WEATHER_REGIONS: dict[str, list[tuple[float, float]]] = {
    # scripts/onetime_soft_commodities/regions.py
    "cocoa_westafrica": [(5.8, -6.6), (6.9, -6.45), (5.0, -6.6), (6.7, -3.5), (6.7, -1.6), (6.2, -2.5)],
    "coffee_brazil": [(-21.55, -45.4), (-21.3, -46.7), (-18.9, -47.0), (-20.5, -47.4)],
    "coffee_vietnam": [(12.7, 108.1), (11.9, 108.1), (13.9, 108.0), (12.0, 107.7)],
    # scripts/onetime_satellite_ideas/regions.py
    "almond_ca": [(36.6, -120.0), (37.3, -120.5), (35.5, -119.5), (39.0, -122.0)],
    "olive_spain": [(37.8, -3.8), (37.7, -4.6), (37.3, -5.2)],
    "cattle_au": [(-25.0, 148.0), (-23.0, 145.0), (-31.0, 148.0), (-29.0, 150.0)],
    "wind_us": [(32.0, -101.0), (36.0, -99.0), (42.0, -95.0), (38.0, -99.0)],
    "cities_us": [(40.7, -74.0), (41.9, -87.6), (29.8, -95.4), (33.7, -84.4)],
    # Crop belts of SatCropBot, one point per state (utils/satellite/crops.py).
    "corn_us": [(42.0, -93.5), (40.3, -89.0), (41.2, -98.0), (44.3, -95.3)],
    "soy_us": [(40.3, -89.0), (42.0, -93.5), (44.3, -95.3), (40.2, -86.2)],
    "wheat_us": [(38.3, -98.5), (35.8, -98.0)],
    "sugar_br": [(-21.2, -47.8), (-22.0, -50.0), (-20.8, -49.4)],
}
WEATHER_VARS: tuple[str, ...] = ("PRECTOTCORR", "GWETROOT", "T2M", "T2M_MAX", "T2M_MIN", "WS50M")

# Soft commodities (scripts/onetime_soft_commodities/analyze.py)
SOFTS_VARS: tuple[str, ...] = ("PRECTOTCORR", "GWETROOT", "T2M_MAX")
SOFTS_TICKERS: dict[str, str] = {
    "coffee_brazil": "COFF.L",
    "coffee_vietnam": "COFF.L",
    "cocoa_westafrica": "COCO.L",
}
SOFTS_BAND = 0.5
SOFTS_LAG_DAYS = 14
SOFTS_ROLL_MONTHS = 3

# Cocoa and Vietnam coffee were re-searched on 2026-12-30 until their backtest alpha
# turned positive (docs/backtests/satellite-paper-tests-2026-12.md). Coffee Brazil was not.
COLD_HALF: tuple[int, ...] = (11, 12, 1, 2, 3, 4)  # calendar months both may hold
COCOA_ROLL_MONTHS = 12
VIETNAM_LAG_MONTHS = 6

# Australian cattle (scripts/onetime_satellite_ideas/analyze.py)
CATTLE_REGION = "cattle_au"
CATTLE_VAR = "GWETROOT"
CATTLE_TICKERS: tuple[str, str] = ("ELD.AX", "AAC.AX")
CATTLE_ROLL_MONTHS = 6
CATTLE_CHANGE_MONTHS = 6
CATTLE_LAG_MONTHS = 2

# California almonds (scripts/onetime_satellite_ideas/analyze.py)
ALMOND_REGION = "almond_ca"
ALMOND_VARS: tuple[str, ...] = ("T2M", "T2M_MIN", "PRECTOTCORR", "GWETROOT")
ALMOND_FEATURE_COLS: tuple[str, ...] = (
    "bloom warmth (Feb-Mar T)",
    "bloom frost (Feb-Mar Tmin)",
    "bloom rain (Feb-Mar)",
    "winter soil moisture (Jan-Mar)",
)
ALMOND_FIRST = 8
ALMOND_LAM = 3.0  # crop forecast (forecasts.py)
ALMOND_TRADE_LAM = 1.0
ALMOND_TRADE_MONTHS: tuple[int, ...] = (4, 5, 6, 7, 8)
ALMOND_TREND_K = 8
ALMOND_TREND_MIN = 5
ALMOND_START_MONTH = 4
ALMOND_GROW_TICKER = "SHV.AX"
ALMOND_PROC_TICKER = "JBSS"

# Spanish olives (scripts/onetime_satellite_ideas/analyze.py — forecast only, no bot)
OLIVE_REGION = "olive_spain"
OLIVE_VARS: tuple[str, ...] = ("PRECTOTCORR", "T2M_MAX")
OLIVE_FEATURE_COLS: tuple[str, ...] = ("rain Oct-May", "flowering heat Apr-May")
OLIVE_FIRST = 8
OLIVE_LAM = 3.0
OLIVE_PRIOR_SEASONS = 4
OLIVE_PRIOR_MIN = 3

# Natural gas via GEFS 2m temp forecast (scripts/onetime_satellite_ideas/analyze.py)
GAS_WEATHER_REGION = "cities_us"
GAS_WEATHER_VAR = "T2M"
GAS_GEFS_WK1_VAR = "wk1"
GAS_GEFS_WK2_VAR = "wk2"
GAS_MONTHS: tuple[int, ...] = (11, 12, 1, 2, 3)
GAS_TICKER = "UNG"
GAS_BASE_TEMP_C = 18.0
GAS_AHEAD_WEEKS = 2
GAS_SIGNAL_AHEAD_WEEKS = 1  # the live rule trades days 1-7 (wk1)
GAS_BAND = 0.5
GAS_BIAS_WINDOW = 52
GAS_BIAS_MIN_PERIODS = 8
GAS_STD_MIN_PERIODS = 26
GAS_CLIM_WINDOW = 10
GAS_CLIM_MIN_PERIODS = 5
GAS_MIN_DAYS_PER_WEEK = 5

# Port congestion via Sentinel-2 ship counts (scripts/onetime_satellite_ideas/analyze.py)
SHIPS_REGION = "la_long_beach"
SHIPS_VARIABLE = "ships"
SHIPS_TICKER = "MATX"
SHIPS_MIN_IMAGES = 3
SHIPS_Z_THRESHOLD = 1.0
SHIPS_DUE_DAY = 10  # the last snapshot run for the previous month

# Fertilizer plant outages via Sentinel-5P NO2 excess (scripts/onetime_satellite_outages/common.py)
OUTAGE_SITES: dict[str, tuple[float, float]] = {
    "PointLisas": (10.40, -61.48),
    "Mesaieed": (24.91, 51.57),
    "RasLaffan": (25.90, 51.55),
    "AbuQir": (31.27, 30.09),
    "Pulawy": (51.465, 21.965),
    "Jonava": (55.08, 24.34),
    "Yazoo": (32.903, -90.379),
}
OUTAGE_RIVAL_SITES: tuple[str, ...] = ("Mesaieed", "RasLaffan", "AbuQir", "Pulawy", "Jonava")
OUTAGE_OWN_SITES: dict[str, str] = {"Yazoo": "CF", "PointLisas": "NTR"}
OUTAGE_NO2_VARIABLE = "no2_excess"
OUTAGE_RIVAL_WEIGHTS: dict[str, float] = {"CF": 0.5, "NTR": 0.5}
OUTAGE_WINDOW_DAYS = 14
OUTAGE_MIN_VALID_DAYS = 5
OUTAGE_BASELINE_DAYS = 365
OUTAGE_BASELINE_MIN_OBS = 30
OUTAGE_PERCENTILE = 0.05
OUTAGE_COOLDOWN_DAYS = 30
OUTAGE_HOLD_SESSIONS = 10

# Pre-harvest crop forecast windows (for forecasts.py) matching PR #4 scripts.
# Each entry defines the calendar months relative to season/crop year `y`.
CROP_FORECAST_SPECS: dict[str, dict[str, Any]] = {
    "cocoa_westafrica": {"season_start_month": 10, "window_start_month": 1, "window_end_month": 9},
    "coffee_brazil": {
        "season_start_month": 7,
        "window_start_month": 7,
        "window_end_month": 6,
        "prior_year_start": True,
    },
    "coffee_vietnam": {"season_start_month": 10, "window_start_month": 1, "window_end_month": 9},
    "cattle_au": {"season_start_month": 1, "window_start_month": 1, "window_end_month": 12},
    "almond_ca": {"season_start_month": 4, "window_start_month": 1, "window_end_month": 3},
    "olive_spain": {
        "season_start_month": 10,
        "window_start_month": 10,
        "window_end_month": 5,
        "prior_year_start": True,
    },
}

# Required (source, region, variable) observations for each rule/bot.
RULE_SERIES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "coffee_brazil": tuple((POWER_SOURCE, "coffee_brazil", v) for v in SOFTS_VARS),
    "coffee_vietnam": tuple((POWER_SOURCE, "coffee_vietnam", v) for v in SOFTS_VARS),
    "cocoa_westafrica": tuple((POWER_SOURCE, "cocoa_westafrica", v) for v in SOFTS_VARS),
    "cattle": ((POWER_SOURCE, CATTLE_REGION, CATTLE_VAR),),
    "almond": tuple((POWER_SOURCE, ALMOND_REGION, v) for v in ALMOND_VARS),
    "olive": tuple((POWER_SOURCE, OLIVE_REGION, v) for v in OLIVE_VARS),
    "gas": (
        (POWER_SOURCE, GAS_WEATHER_REGION, GAS_WEATHER_VAR),
        (GEFS_SOURCE, GAS_WEATHER_REGION, GAS_GEFS_WK1_VAR),
    ),
    "ships": ((SENTINEL2_SOURCE, SHIPS_REGION, SHIPS_VARIABLE),),
    "outage": tuple((S5P_SOURCE, site, OUTAGE_NO2_VARIABLE) for site in OUTAGE_SITES),
}


# ---------------------------------------------------------------------------
# General helpers & truth loaders
# ---------------------------------------------------------------------------


def series_key(region: str, variable: str) -> str:
    """Canonical key in ``data`` mappings passed to rule functions."""
    return f"{region}|{variable}"


def _as_of_ts(as_of: DateLike) -> pd.Timestamp:
    """Normalize a date-like value to a tz-naive normalized Timestamp."""
    ts = pd.Timestamp(as_of)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return ts.normalize()


def _clean_series(series: pd.Series | None, as_of: DateLike | None = None) -> pd.Series:
    """Return a sorted float Series with tz-naive normalized dates and ``obs_date <= as_of``."""
    if series is None or len(series) == 0:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], name="obs_date"))

    idx = pd.DatetimeIndex(pd.to_datetime(series.index))
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    idx = idx.normalize()
    idx.name = "obs_date"

    vals = pd.to_numeric(pd.Series(series.to_numpy(), index=idx), errors="coerce").astype(float)
    vals = vals.replace([np.inf, -np.inf], np.nan).dropna()
    vals = vals.sort_index()
    if as_of is not None:
        cutoff = _as_of_ts(as_of)
        vals = vals.loc[vals.index <= cutoff]
    return vals


def _get_series(
    data: Mapping[str, pd.Series],
    region: str,
    variable: str,
    as_of: DateLike | None = None,
) -> pd.Series:
    raw = data.get(series_key(region, variable))
    return _clean_series(raw, as_of)


def scale_to_gross(weights: dict[str, float], max_gross: float = MAX_GROSS) -> dict[str, float]:
    """Drop zero weights and proportionally scale down if total gross exceeds ``max_gross``."""
    clean = {sym: float(w) for sym, w in weights.items() if w != 0.0 and np.isfinite(w)}
    gross = sum(abs(w) for w in clean.values())
    if gross > max_gross and gross > 0.0:
        factor = max_gross / gross
        clean = {sym: w * factor for sym, w in clean.items()}
    return clean


def pastz(s: pd.Series, min_periods: int = PASTZ_MIN_PERIODS) -> pd.Series:
    """Z-score each value against strictly PAST values of the same calendar month."""
    out = pd.Series(np.nan, index=s.index, dtype=float)
    if s.empty:
        return out
    months = s.index.month
    for m in range(1, 13):
        x = s[months == m]
        if x.empty:
            continue
        mu = x.expanding(min_periods).mean().shift()
        sd = x.expanding(min_periods).std().shift()
        z = (x - mu) / sd
        out.loc[x.index] = z.replace([np.inf, -np.inf], np.nan)
    return out


def monthly_mean(
    s: pd.Series | None,
    *,
    min_days: int = MONTHLY_MIN_DAYS,
    as_of: DateLike | None = None,
) -> pd.Series:
    """Aggregate daily observations to monthly means (PeriodIndex 'M'), keeping months with ``>= min_days``."""
    clean = _clean_series(s, as_of)
    if clean.empty:
        return pd.Series(dtype=float, index=pd.PeriodIndex([], freq="M"))
    clean = clean.groupby(level=0).last().sort_index()
    cnt = clean.resample("MS").count()
    mon = clean.resample("MS").mean()[cnt >= min_days]
    mon.index = mon.index.to_period("M")
    return mon.astype(float)


def _month_span_mean(s: pd.Series, year: int, offsets_and_months: Iterable[tuple[int, int]]) -> float:
    periods = [pd.Period(year=year + dy, month=m, freq="M") for dy, m in offsets_and_months]
    v = s.reindex(periods)
    return float(v.mean()) if v.notna().all() else float("nan")


def trend_anom(s: pd.Series, k: int = ALMOND_TREND_K, min_past: int = ALMOND_TREND_MIN) -> pd.Series:
    """Log crop minus the linear log-trend fitted on the previous ``k`` years only."""
    out: dict[int, float] = {}
    for y in s.index:
        past = s[(s.index < y) & (s.index >= y - k)]
        if len(past) < min_past:
            continue
        b, a = np.polyfit(past.index.to_numpy(dtype=float), np.log(past.to_numpy(dtype=float)), 1)
        out[int(y)] = float(np.log(s.loc[y]) - (a + b * y))
    return pd.Series(out, dtype=float)


def walk_forward(
    F: pd.DataFrame,
    target: pd.Series,
    first: int = 8,
    lam: float = 3.0,
    years: Iterable[int] | None = None,
) -> pd.Series:
    """Walk-forward ridge regression matching PR #4 analyze.py.

    For each year ``y`` in ``years`` (defaulting to ``target.index``), fits only on
    rows with ``index < y`` and predicts ``y`` when at least ``first`` complete
    training rows exist and ``F.loc[y]`` has no missing values.
    """
    out: dict[int, float] = {}
    cols = list(F.columns)
    idx = sorted(int(y) for y in (target.index if years is None else years))
    for y in idx:
        if y not in F.index or F.loc[y, cols].isna().any():
            continue
        tr = F[cols].join(target.rename("t"), how="inner")
        tr = tr.loc[tr.index < y].dropna()
        if len(tr) < first:
            continue
        mu = tr[cols].mean()
        sd = tr[cols].std()
        if sd.isna().any() or (sd == 0).any():
            continue
        A = ((tr[cols] - mu) / sd).to_numpy(dtype=float)
        t_mean = float(tr["t"].mean())
        b = tr["t"].to_numpy(dtype=float) - t_mean
        w = np.linalg.solve(A.T @ A + lam * np.eye(A.shape[1]), A.T @ b)
        x = ((F.loc[y, cols] - mu) / sd).to_numpy(dtype=float)
        out[y] = float(t_mean + x @ w)
    return pd.Series(out, dtype=float)


@lru_cache(maxsize=1)
def load_olive_oil_truth() -> pd.Series:
    return pd.read_csv(TRUTH_DIR / "olive_oil.csv", comment="#", index_col=0).iloc[:, 0].astype(float)


@lru_cache(maxsize=1)
def load_almonds_truth() -> pd.Series:
    return pd.read_csv(TRUTH_DIR / "almonds.csv", comment="#", index_col=0).iloc[:, 0].astype(float)


@lru_cache(maxsize=1)
def load_au_slaughter_truth() -> pd.Series:
    return pd.read_csv(TRUTH_DIR / "au_slaughter.csv", comment="#", index_col=0).iloc[:, 0].astype(float)


@lru_cache(maxsize=1)
def load_production_truth() -> pd.DataFrame:
    return pd.read_csv(TRUTH_DIR / "production.csv", comment="#", index_col=0).astype(float)


@lru_cache(maxsize=1)
def load_la_2019_medians() -> pd.Series:
    df = pd.read_csv(TRUTH_DIR / "la_2019_monthly_medians.csv", comment="#", index_col=0)
    idx = pd.PeriodIndex(df.index, freq="M")
    return pd.Series(df["ships_median"].to_numpy(dtype=float), index=idx, name="ships_median")


# ---------------------------------------------------------------------------
# 1. Soft commodities (coffee_brazil, coffee_vietnam, cocoa_westafrica)
# ---------------------------------------------------------------------------


def _expected_softs_month(as_of: pd.Timestamp) -> pd.Period:
    """Latest month M such that month_end(M) + SOFTS_LAG_DAYS <= as_of."""
    cand = as_of.to_period("M") - 1
    if cand.to_timestamp(how="end").normalize() + pd.Timedelta(days=SOFTS_LAG_DAYS) <= as_of:
        return cand
    return cand - 1


def softs_features(
    region: str,
    data: Mapping[str, pd.Series],
    as_of: DateLike | None = None,
    *,
    roll: int = SOFTS_ROLL_MONTHS,
) -> pd.DataFrame:
    """Compute monthly soft-commodity weather features and ``composite`` matching PR #4."""
    rain = monthly_mean(data.get(series_key(region, "PRECTOTCORR")), as_of=as_of)
    soil = monthly_mean(data.get(series_key(region, "GWETROOT")), as_of=as_of)
    tmax = monthly_mean(data.get(series_key(region, "T2M_MAX")), as_of=as_of)

    all_idx = rain.index.union(soil.index).union(tmax.index).sort_values()
    if all_idx.empty:
        return pd.DataFrame(
            columns=["dry (rain)", "dry (soil moisture)", "heat (max temp)", "composite"],
            index=pd.PeriodIndex([], freq="M"),
            dtype=float,
        )

    def _roll(s: pd.Series) -> pd.Series:
        return s.reindex(all_idx).rolling(roll, min_periods=roll).mean()

    f = pd.DataFrame(
        {
            "dry (rain)": -pastz(_roll(rain)),
            "dry (soil moisture)": -pastz(_roll(soil)),
            "heat (max temp)": pastz(_roll(tmax)),
        },
        index=all_idx,
    )
    f["composite"] = f[["dry (rain)", "dry (soil moisture)", "heat (max temp)"]].mean(axis=1, skipna=False)
    return f


def softs_weights(
    region: str,
    data: Mapping[str, pd.Series],
    as_of: DateLike,
) -> dict[str, float] | None:
    """Soft commodity stress signal: long on dry+hot stress, short on benign."""
    if region not in SOFTS_TICKERS:
        raise ValueError(f"Unknown softs region {region!r}; expected one of {sorted(SOFTS_TICKERS)}")
    as_of_ts = _as_of_ts(as_of)
    target_month = _expected_softs_month(as_of_ts)
    f = softs_features(region, data, as_of=as_of_ts)
    f = f.loc[f.index <= target_month]
    if target_month not in f.index:
        return None
    comp = float(f.loc[target_month, "composite"])
    if not np.isfinite(comp):
        return None
    if abs(comp) > SOFTS_BAND:
        return {SOFTS_TICKERS[region]: 1.0 if comp > 0.0 else -1.0}
    return {}


def coffee_brazil_weights(data: Mapping[str, pd.Series], as_of: DateLike) -> dict[str, float] | None:
    return softs_weights("coffee_brazil", data, as_of)


def coffee_vietnam_weights(data: Mapping[str, pd.Series], as_of: DateLike) -> dict[str, float] | None:
    """Long COFF.L in November-April if the belt ran hot six months earlier, else flat."""
    as_of_ts = _as_of_ts(as_of)
    if _get_series(data, "coffee_vietnam", "T2M_MAX", as_of=as_of_ts).empty:
        return None
    if as_of_ts.month not in COLD_HALF:
        return {}
    month = _expected_softs_month(as_of_ts) - VIETNAM_LAG_MONTHS
    f = softs_features("coffee_vietnam", data, as_of=as_of_ts)
    if month not in f.index or not np.isfinite(f.loc[month, "heat (max temp)"]):
        return None
    return {SOFTS_TICKERS["coffee_vietnam"]: 1.0} if f.loc[month, "heat (max temp)"] > 0.0 else {}


def cocoa_weights(data: Mapping[str, pd.Series], as_of: DateLike) -> dict[str, float] | None:
    """Long COCO.L in November-April if the past year was unusually wet or dry, else flat."""
    as_of_ts = _as_of_ts(as_of)
    if _get_series(data, "cocoa_westafrica", "PRECTOTCORR", as_of=as_of_ts).empty:
        return None
    if as_of_ts.month not in COLD_HALF:
        return {}
    month = _expected_softs_month(as_of_ts)
    f = softs_features("cocoa_westafrica", data, as_of=as_of_ts, roll=COCOA_ROLL_MONTHS)
    if month not in f.index or not np.isfinite(f.loc[month, "dry (rain)"]):
        return None
    return {SOFTS_TICKERS["cocoa_westafrica"]: 1.0} if abs(f.loc[month, "dry (rain)"]) > SOFTS_BAND else {}


# ---------------------------------------------------------------------------
# 2. Australian cattle (ELD.AX, AAC.AX)
# ---------------------------------------------------------------------------


def cattle_z(data: Mapping[str, pd.Series], as_of: DateLike | None = None) -> pd.Series:
    """Monthly ``pastz`` of the 6-month mean ``cattle_au|GWETROOT``."""
    mon = monthly_mean(data.get(series_key(CATTLE_REGION, CATTLE_VAR)), as_of=as_of)
    if mon.empty:
        return pd.Series(dtype=float, index=pd.PeriodIndex([], freq="M"))
    return pastz(mon.rolling(CATTLE_ROLL_MONTHS).mean())


def cattle_weights(data: Mapping[str, pd.Series], as_of: DateLike) -> dict[str, float] | None:
    """Long ELD.AX and AAC.AX (0.5 each) while the pasture is getting wetter.

    Month M uses the z-score of month M-2 minus the z-score six months before it.
    """
    as_of_ts = _as_of_ts(as_of)
    target_month = as_of_ts.to_period("M") - CATTLE_LAG_MONTHS
    z = cattle_z(data, as_of=as_of_ts)
    change = z - z.shift(CATTLE_CHANGE_MONTHS)
    if target_month not in change.index or not np.isfinite(change.loc[target_month]):
        return None
    if change.loc[target_month] > 0.0:
        return dict.fromkeys(CATTLE_TICKERS, 0.5)
    return {}


# ---------------------------------------------------------------------------
# 3. California almonds (SHV.AX, JBSS)
# ---------------------------------------------------------------------------


def almond_features(
    data: Mapping[str, pd.Series],
    years: Iterable[int],
    as_of: DateLike | None = None,
) -> pd.DataFrame:
    """Build the four early bloom/winter weather features for California almonds."""
    t2m = monthly_mean(data.get(series_key(ALMOND_REGION, "T2M")), as_of=as_of)
    tmin = monthly_mean(data.get(series_key(ALMOND_REGION, "T2M_MIN")), as_of=as_of)
    rain = monthly_mean(data.get(series_key(ALMOND_REGION, "PRECTOTCORR")), as_of=as_of)
    soil = monthly_mean(data.get(series_key(ALMOND_REGION, "GWETROOT")), as_of=as_of)

    year_list = sorted({int(y) for y in years})
    rows = {
        ALMOND_FEATURE_COLS[0]: {y: _month_span_mean(t2m, y, [(0, 2), (0, 3)]) for y in year_list},
        ALMOND_FEATURE_COLS[1]: {y: _month_span_mean(tmin, y, [(0, 2), (0, 3)]) for y in year_list},
        ALMOND_FEATURE_COLS[2]: {y: _month_span_mean(rain, y, [(0, 2), (0, 3)]) for y in year_list},
        ALMOND_FEATURE_COLS[3]: {y: _month_span_mean(soil, y, [(0, 1), (0, 2), (0, 3)]) for y in year_list},
    }
    return pd.DataFrame(rows, index=year_list, dtype=float)


def almond_weights(
    data: Mapping[str, pd.Series],
    as_of: DateLike,
    *,
    truth: pd.Series | None = None,
) -> dict[str, float] | None:
    """Walk-forward almond model: trades only a forecast short US crop, April to August.

    Then ``SHV.AX`` (grower) is long 0.5 and ``JBSS`` (processor) short 0.5. The model
    uses bloom rain and winter soil moisture only.
    """
    as_of_ts = _as_of_ts(as_of)
    if _get_series(data, ALMOND_REGION, "GWETROOT", as_of=as_of_ts).empty:
        return None
    if as_of_ts.month not in ALMOND_TRADE_MONTHS:
        return {}
    active_year = as_of_ts.year if as_of_ts.month >= ALMOND_START_MONTH else as_of_ts.year - 1
    alm = load_almonds_truth() if truth is None else truth
    if alm.empty:
        return None
    anom = trend_anom(alm, k=ALMOND_TREND_K, min_past=ALMOND_TREND_MIN)
    if anom.empty:
        return None

    years = sorted({int(y) for y in alm.index if int(y) <= active_year} | {active_year})
    early = almond_features(data, years, as_of=as_of_ts)
    if active_year not in early.index or early.loc[active_year].isna().any():
        return None

    early = early[list(ALMOND_FEATURE_COLS[2:])]
    pred = walk_forward(early, anom, first=ALMOND_FIRST, lam=ALMOND_TRADE_LAM, years=[active_year])
    if active_year not in pred.index:
        return None
    val = float(pred.loc[active_year])
    if not np.isfinite(val):
        return None
    if val >= 0.0:
        return {}
    return {ALMOND_GROW_TICKER: 0.5, ALMOND_PROC_TICKER: -0.5}


# ---------------------------------------------------------------------------
# 4. Spanish olives (forecast only — "data up to May only" model)
# ---------------------------------------------------------------------------


def olive_features(
    data: Mapping[str, pd.Series],
    years: Iterable[int],
    as_of: DateLike | None = None,
) -> pd.DataFrame:
    """Rain Oct-May and flowering heat Apr-May for Spanish olive oil season start year."""
    rain = monthly_mean(data.get(series_key(OLIVE_REGION, "PRECTOTCORR")), as_of=as_of)
    tmax = monthly_mean(data.get(series_key(OLIVE_REGION, "T2M_MAX")), as_of=as_of)
    wet_months = [(-1, m) for m in (10, 11, 12)] + [(0, m) for m in (1, 2, 3, 4, 5)]
    heat_months = [(0, 4), (0, 5)]

    year_list = sorted({int(y) for y in years})
    rows = {
        OLIVE_FEATURE_COLS[0]: {y: _month_span_mean(rain, y, wet_months) for y in year_list},
        OLIVE_FEATURE_COLS[1]: {y: _month_span_mean(tmax, y, heat_months) for y in year_list},
    }
    return pd.DataFrame(rows, index=year_list, dtype=float)


def olive_target(oil: pd.Series | None = None) -> pd.Series:
    """Log olive oil crop minus mean of the prior 4 seasons (min 3)."""
    s = load_olive_oil_truth() if oil is None else oil
    log_s = np.log(s.sort_index().astype(float))
    return (log_s - log_s.shift().rolling(OLIVE_PRIOR_SEASONS, min_periods=OLIVE_PRIOR_MIN).mean()).dropna()


def olive_walk_forward(
    data: Mapping[str, pd.Series],
    *,
    truth: pd.Series | None = None,
    years: Iterable[int] | None = None,
    as_of: DateLike | None = None,
) -> pd.Series:
    """Walk-forward 'data up to May only' olive oil model matching PR #4."""
    oil = load_olive_oil_truth() if truth is None else truth
    ochg = olive_target(oil)
    all_years = {int(y) for y in oil.index}
    if years is not None:
        all_years |= {int(y) for y in years}
    of = olive_features(data, all_years, as_of=as_of)
    return walk_forward(of, ochg, first=OLIVE_FIRST, lam=OLIVE_LAM, years=years)


def olive_forecast(
    data: Mapping[str, pd.Series],
    season_year: int,
    *,
    truth: pd.Series | None = None,
    as_of: DateLike | None = None,
) -> tuple[float, float] | None:
    """Return ``(prediction, baseline)`` for olive oil season ``season_year``, or ``None``."""
    pred = olive_walk_forward(data, truth=truth, years=[int(season_year)], as_of=as_of)
    if int(season_year) not in pred.index:
        return None
    val = float(pred.loc[int(season_year)])
    if not np.isfinite(val):
        return None
    return (val, 0.0)


# ---------------------------------------------------------------------------
# 5. Natural gas via GEFS forecasts (UNG)
# ---------------------------------------------------------------------------


def _gas_issue_friday(as_of: pd.Timestamp) -> pd.Timestamp:
    """Return the issue Friday whose forecast is held on ``as_of``.

    A forecast issued on Friday ``f`` is held during the following ``W-FRI``
    week (Saturday ``f + 1`` through Friday ``f + 7``).
    """
    # weekday(): Mon=0 .. Fri=4 .. Sun=6
    days_since_fri = (as_of.weekday() - 4) % 7
    if days_since_fri == 0:
        days_since_fri = 7
    return as_of - pd.Timedelta(days=days_since_fri)


def _weekly_degree_days(temp: pd.Series, as_of: DateLike | None = None) -> pd.Series:
    clean = _clean_series(temp, as_of)
    if clean.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], name="obs_date"))
    clean = clean.groupby(level=0).last().sort_index()
    daily_dd = (GAS_BASE_TEMP_C - clean).clip(lower=0.0) + (clean - GAS_BASE_TEMP_C).clip(lower=0.0)
    wk_mean = daily_dd.resample("W-FRI").mean()
    wk_cnt = daily_dd.resample("W-FRI").count()
    degree = wk_mean[wk_cnt >= GAS_MIN_DAYS_PER_WEEK]
    if as_of is not None:
        degree = degree.loc[degree.index <= _as_of_ts(as_of)]
    return degree.astype(float)


def _iso_week_clim(degree: pd.Series, target_dates: pd.DatetimeIndex) -> np.ndarray:
    """For each target Friday, return the mean of the last 10 prior rows of the same ISO week (min 5)."""
    if degree.empty or len(target_dates) == 0:
        return np.full(len(target_dates), np.nan, dtype=float)
    deg_wkn = degree.index.isocalendar().week.astype(int).to_numpy()
    deg_idx = degree.index
    deg_vals = degree.to_numpy(dtype=float)

    by_week: dict[int, tuple[pd.DatetimeIndex, np.ndarray]] = {}
    for w in np.unique(deg_wkn):
        mask = deg_wkn == w
        by_week[int(w)] = (deg_idx[mask], deg_vals[mask])

    out = np.full(len(target_dates), np.nan, dtype=float)
    for i, t in enumerate(target_dates):
        w = int(t.isocalendar().week)
        bucket = by_week.get(w)
        if bucket is None:
            continue
        b_idx, b_vals = bucket
        pos = int(b_idx.searchsorted(t, side="left"))
        if pos < GAS_CLIM_MIN_PERIODS:
            continue
        start = max(0, pos - GAS_CLIM_WINDOW)
        window = b_vals[start:pos]
        if np.isfinite(window).sum() >= GAS_CLIM_MIN_PERIODS:
            out[i] = float(np.nanmean(window))
    return out


def gas_forecast_anom(
    temp: pd.Series,
    gefs: pd.Series,
    *,
    ahead: int = GAS_AHEAD_WEEKS,
    as_of: DateLike | None = None,
) -> tuple[pd.Series, pd.Series]:
    """Return ``(bias_corrected_anomaly, actual_demand_anomaly)`` indexed by issue Friday.

    Matches the ``REAL forecasts`` block in ``scripts/onetime_satellite_ideas/analyze.py``:
    bias is the rolling mean forecast error over the last 52 already-verified forecasts
    (``err.shift(ahead).rolling(52, min_periods=8).mean()``).
    """
    degree = _weekly_degree_days(temp, as_of=as_of)
    g = _clean_series(gefs, as_of=as_of)
    if g.empty:
        empty = pd.Series(dtype=float, index=pd.DatetimeIndex([], name="obs_date"))
        return empty, empty
    g = g.groupby(level=0).last().sort_index()

    target = g.index + pd.Timedelta(weeks=ahead)
    clim_target = _iso_week_clim(degree, target)
    raw = pd.Series(g.to_numpy(dtype=float) - clim_target, index=g.index, dtype=float)
    actual_dd = degree.reindex(target).to_numpy(dtype=float)
    err = pd.Series(g.to_numpy(dtype=float) - actual_dd, index=g.index, dtype=float)
    bias = err.shift(ahead).rolling(GAS_BIAS_WINDOW, min_periods=GAS_BIAS_MIN_PERIODS).mean()
    anom = raw - bias
    demand_target = pd.Series(actual_dd - clim_target, index=g.index, dtype=float)
    return anom, demand_target


def gas_weights(data: Mapping[str, pd.Series], as_of: DateLike) -> dict[str, float] | None:
    """Short UNG from November to March unless the week-1 forecast shows high demand.

    The GEFS days 1-7 degree-day anomaly z-score of the latest Friday is held for the
    following week. Above ``GAS_BAND`` the book is flat, otherwise short.
    """
    as_of_ts = _as_of_ts(as_of)
    issue_fri = _gas_issue_friday(as_of_ts)
    temp = _get_series(data, GAS_WEATHER_REGION, GAS_WEATHER_VAR, as_of=as_of_ts)
    gefs = _get_series(data, GAS_WEATHER_REGION, GAS_GEFS_WK1_VAR, as_of=issue_fri)
    if temp.empty or gefs.empty:
        return None
    if as_of_ts.month not in GAS_MONTHS:
        return {}
    gefs = gefs.groupby(level=0).last().sort_index()
    if issue_fri not in gefs.index:
        return None

    anom, _ = gas_forecast_anom(temp, gefs, ahead=GAS_SIGNAL_AHEAD_WEEKS, as_of=as_of_ts)
    sd = anom.expanding(GAS_STD_MIN_PERIODS).std().shift()
    z = (anom / sd).replace([np.inf, -np.inf], np.nan)
    if issue_fri not in z.index:
        return None
    zv = float(z.loc[issue_fri])
    if not np.isfinite(zv):
        return None
    return {} if zv > GAS_BAND else {GAS_TICKER: -1.0}


# ---------------------------------------------------------------------------
# 6. Ports / ships (MATX)
# ---------------------------------------------------------------------------


def ships_monthly_medians(
    ships: pd.Series | None,
    *,
    min_images: int = SHIPS_MIN_IMAGES,
    as_of: DateLike | None = None,
) -> pd.Series:
    """Monthly median ship counts (PeriodIndex 'M'), keeping months with ``>= min_images`` clear scenes."""
    clean = _clean_series(ships, as_of=as_of)
    if clean.empty:
        return pd.Series(dtype=float, index=pd.PeriodIndex([], freq="M"))
    clean = clean.groupby(level=0).last().sort_index()
    periods = clean.index.to_period("M")
    grouped = clean.groupby(periods).agg(["median", "count"])
    valid = grouped.loc[grouped["count"] >= min_images, "median"]
    return valid.astype(float)


def ships_weights(
    data: Mapping[str, pd.Series],
    as_of: DateLike,
    *,
    baseline: pd.Series | None = None,
) -> dict[str, float] | None:
    """LA monthly median (>= 3 clear images) z vs 2019; ``z > 1`` holds ``MATX 1.0`` the next month.

    Until ``SHIPS_DUE_DAY`` a month without a median keeps the position (``None``);
    after it, the month has no signal and the book goes flat.
    """
    as_of_ts = _as_of_ts(as_of)
    target_month = as_of_ts.to_period("M") - 1
    base = load_la_2019_medians() if baseline is None else baseline
    if base.empty:
        return None
    base_mean = float(base.mean())
    base_std = float(base.std())
    if not np.isfinite(base_std) or base_std <= 0.0:
        return None

    series = data.get(series_key(SHIPS_REGION, SHIPS_VARIABLE))
    if series is None or series.empty:
        return None
    meds = ships_monthly_medians(series, min_images=SHIPS_MIN_IMAGES, as_of=as_of_ts)
    val = float(meds.loc[target_month]) if target_month in meds.index else np.nan
    if not np.isfinite(val):
        return None if as_of_ts.day <= SHIPS_DUE_DAY else {}
    z = (val - base_mean) / base_std
    if z > SHIPS_Z_THRESHOLD:
        return {SHIPS_TICKER: 1.0}
    return {}


# ---------------------------------------------------------------------------
# 7. Fertilizer plant outages (CF, NTR)
# ---------------------------------------------------------------------------


def outage_condition(series: pd.Series | None, as_of: DateLike | None = None) -> tuple[list[date], list[bool | None]]:
    """``(dates, condition)`` per observation: True / False, or None where it cannot be judged."""
    clean = _clean_series(series, as_of=as_of)
    if clean.empty:
        return [], []
    clean = clean.groupby(level=0).mean().sort_index()

    dates = [ts.date() for ts in clean.index]
    ords = [d.toordinal() for d in dates]
    vals = clean.to_numpy(dtype=float)
    n = len(vals)

    win_means = np.full(n, np.nan, dtype=float)
    for i in range(n):
        lo = bisect_left(ords, ords[i] - (OUTAGE_WINDOW_DAYS - 1))
        win = vals[lo : i + 1]
        if len(win) >= OUTAGE_MIN_VALID_DAYS:
            win_means[i] = float(win.mean())

    condition: list[bool | None] = [None] * n
    for i in range(n):
        m = win_means[i]
        if not np.isfinite(m):
            continue
        b_lo = bisect_left(ords, ords[i] - OUTAGE_BASELINE_DAYS)
        b_vals = vals[b_lo:i]
        if len(b_vals) < OUTAGE_BASELINE_MIN_OBS:
            continue
        b_means = win_means[b_lo:i]
        b_means = b_means[np.isfinite(b_means)]
        if len(b_means) < OUTAGE_BASELINE_MIN_OBS:
            continue
        if float(np.median(b_vals)) <= 0.0:
            continue
        condition[i] = bool(m < float(np.quantile(b_means, OUTAGE_PERCENTILE)))
    return dates, condition


def detect_outage_alerts(series: pd.Series | None, as_of: DateLike | None = None) -> list[date]:
    """Return sorted causal alert dates for one site's daily NO2 excess series.

    An alert fires on observation date ``d`` when:
    - The 14-day trailing mean ``[d - 13d, d]`` has ``>= OUTAGE_MIN_VALID_DAYS`` valid readings.
    - The site has at least ``OUTAGE_BASELINE_MIN_OBS`` valid daily readings and valid
      14-day means strictly before ``d`` in the trailing 365-day window ``[d - 365d, d - 1d]``.
    - The site's trailing 365-day daily median is strictly ``> 0``.
    - The 14-day mean is strictly below the 5th percentile of those trailing 365-day 14-day means.
    - No alert fired on the same site in the previous ``OUTAGE_COOLDOWN_DAYS`` calendar days.
    """
    dates, condition = outage_condition(series, as_of=as_of)
    alerts: list[date] = []
    for day, below in zip(dates, condition, strict=True):
        if below and (not alerts or (day - alerts[-1]).days > OUTAGE_COOLDOWN_DAYS):
            alerts.append(day)
    return alerts


def outage_weights(data: Mapping[str, pd.Series], as_of: DateLike) -> dict[str, float] | None:
    """Combine active S5P NO2 outage alerts (held 10 NYSE sessions), scaled to gross <= 1."""
    as_of_ts = _as_of_ts(as_of)
    as_of_date = as_of_ts.date()

    any_data = False
    raw: dict[str, float] = {}

    for site in OUTAGE_SITES:
        s = _get_series(data, site, OUTAGE_NO2_VARIABLE, as_of=as_of_ts)
        if s.empty:
            continue
        any_data = True
        alerts = detect_outage_alerts(s, as_of=as_of_ts)
        active = any(0 <= sessions_between(ad, as_of_date) < OUTAGE_HOLD_SESSIONS for ad in alerts)
        if not active:
            continue
        if site in OUTAGE_RIVAL_SITES:
            for sym, w in OUTAGE_RIVAL_WEIGHTS.items():
                raw[sym] = raw.get(sym, 0.0) + w
        elif site in OUTAGE_OWN_SITES:
            sym = OUTAGE_OWN_SITES[site]
            raw[sym] = raw.get(sym, 0.0) - 1.0

    # A stale feed must still close: a position is only ever held for its 10 sessions.
    if not any_data:
        return None
    return scale_to_gross(raw, max_gross=MAX_GROSS)
