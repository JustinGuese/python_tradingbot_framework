"""Annual crop forecast recording and scoring using stored satellite observations.

Records:
- ``olive``: Spanish olive oil "data up to May only" model (once May is complete).
- ``cocoa_westafrica``, ``coffee_brazil``, ``coffee_vietnam``: pre-harvest mean
  composite weather stress from PR #4 ``onetime_soft_commodities/analyze.py``
  (negated so positive = bigger crop expected, matching outcome sign).
- ``cattle``: Australian annual soil-moisture change (negated so positive =
  higher slaughter expected, matching PR #4 drought -> destocking mechanism).
- ``almond``: California almond walk-forward bloom model (once March is complete).

Scores any unscored row in ``signal_forecasts`` whose target year is present in
the bundled truth CSVs.
"""

from __future__ import annotations

import calendar
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import numpy as np
import pandas as pd

from tradingbot.utils.satellite import store
from tradingbot.utils.satellite.rules import (
    ALMOND_FIRST,
    ALMOND_GROW_TICKER,
    ALMOND_LAM,
    ALMOND_PROC_TICKER,
    ALMOND_TREND_K,
    ALMOND_TREND_MIN,
    CATTLE_REGION,
    CATTLE_TICKERS,
    CATTLE_VAR,
    CROP_FORECAST_SPECS,
    POWER_SOURCE,
    RULE_SERIES,
    SOFTS_BAND,
    SOFTS_TICKERS,
    almond_features,
    load_almonds_truth,
    load_au_slaughter_truth,
    load_olive_oil_truth,
    load_production_truth,
    monthly_mean,
    olive_forecast,
    olive_target,
    series_key,
    softs_features,
    trend_anom,
    walk_forward,
)

logger = logging.getLogger(__name__)

SOFTS_MIN_MONTHS = 6
CATTLE_MIN_MONTHS = 10

FORECAST_IDEA_BY_REGION: dict[str, str] = {
    "cocoa_westafrica": "cocoa_westafrica",
    "coffee_brazil": "coffee_brazil",
    "coffee_vietnam": "coffee_vietnam",
    "cattle_au": "cattle",
    "almond_ca": "almond",
    "olive_spain": "olive",
}


@dataclass
class ForecastJobResult:
    """Summary of one ``satforecasts`` run."""

    recorded: int = 0
    scored: int = 0
    due: int = 0
    skipped: int = 0


def _window_end_date(year: int, spec: Mapping[str, Any]) -> date:
    end_month = int(spec["window_end_month"])
    return date(year, end_month, calendar.monthrange(year, end_month)[1])


def _latest_completed_year(spec: Mapping[str, Any], as_of: date) -> int:
    """Return the most recent target year whose detection window ended strictly before ``as_of``."""
    return as_of.year if as_of > _window_end_date(as_of.year, spec) else as_of.year - 1


def _load_rule_data(idea: str, as_of: date) -> dict[str, pd.Series]:
    data: dict[str, pd.Series] = {}
    for source, region, var in RULE_SERIES[idea]:
        data[series_key(region, var)] = store.observations(source, region, var, as_of=as_of)
    return data


def _data_through_date(data: Mapping[str, pd.Series], default: date) -> date:
    ends = [s.index.max().date() for s in data.values() if s is not None and not s.empty]
    return max(ends) if ends else default


def _truth_outcomes() -> dict[str, pd.Series]:
    """Build target-year outcome Series for every crop forecast idea."""
    pr = load_production_truth()

    def _soft_outcome(series: pd.Series) -> pd.Series:
        s = series.sort_index().astype(float)
        return (s / s.rolling(3).mean().shift() - 1.0).dropna()

    slaughter = load_au_slaughter_truth().sort_index().astype(float)
    almonds = load_almonds_truth().sort_index().astype(float)
    oil = load_olive_oil_truth().sort_index().astype(float)

    return {
        "cocoa_westafrica": _soft_outcome(pr["civ_cocoa"] + pr["ghana_cocoa"]),
        "coffee_brazil": _soft_outcome(pr["brazil_arabica"]),
        "coffee_vietnam": _soft_outcome(pr["vietnam_coffee"]),
        "cattle": np.log(slaughter).diff().dropna(),
        "almond": trend_anom(almonds, k=ALMOND_TREND_K, min_past=ALMOND_TREND_MIN),
        "olive": olive_target(oil),
    }


def _build_softs_forecast(
    region: str,
    target_year: int,
    data: Mapping[str, pd.Series],
    as_of: date,
) -> tuple[float, float, dict[str, float]] | None:
    spec = CROP_FORECAST_SPECS[region]
    start_year = target_year - 1 if spec.get("prior_year_start") else target_year
    p_start = pd.Period(year=start_year, month=int(spec["window_start_month"]), freq="M")
    p_end = pd.Period(year=target_year, month=int(spec["window_end_month"]), freq="M")

    f = softs_features(region, data, as_of=as_of)
    comp = f["composite"].loc[(f.index >= p_start) & (f.index <= p_end)].dropna()
    if len(comp) < SOFTS_MIN_MONTHS:
        return None
    stress = float(comp.mean())
    if not np.isfinite(stress):
        return None
    ticker = SOFTS_TICKERS[region]
    if abs(stress) > SOFTS_BAND:
        position = {ticker: 1.0 if stress > 0.0 else -1.0}
    else:
        position = {}
    # Negate stress so positive prediction = bigger crop expected (matches outcome sign).
    return -stress, 0.0, position


def _build_cattle_forecast(
    target_year: int,
    data: Mapping[str, pd.Series],
    as_of: date,
) -> tuple[float, float, dict[str, float]] | None:
    mon = monthly_mean(data.get(series_key(CATTLE_REGION, CATTLE_VAR)), as_of=as_of)
    if mon.empty:
        return None
    cur = mon.loc[mon.index.year == target_year]
    prev = mon.loc[mon.index.year == target_year - 1]
    if len(cur) < CATTLE_MIN_MONTHS or len(prev) < CATTLE_MIN_MONTHS:
        return None
    delta = float(cur.mean() - prev.mean())
    if not np.isfinite(delta):
        return None
    if delta == 0.0:
        position: dict[str, float] = {}
    else:
        sign = 1.0 if delta > 0.0 else -1.0
        position = {CATTLE_TICKERS[0]: 0.5 * sign, CATTLE_TICKERS[1]: 0.5 * sign}
    # Drought (negative delta) drives destocking (higher slaughter).
    return -delta, 0.0, position


def _build_almond_forecast(
    target_year: int,
    data: Mapping[str, pd.Series],
    as_of: date,
) -> tuple[float, float, dict[str, float]] | None:
    alm = load_almonds_truth()
    anom = trend_anom(alm, k=ALMOND_TREND_K, min_past=ALMOND_TREND_MIN)
    if anom.empty:
        return None
    years = sorted({int(y) for y in alm.index if int(y) <= target_year} | {target_year})
    early = almond_features(data, years, as_of=as_of)
    pred = walk_forward(early, anom, first=ALMOND_FIRST, lam=ALMOND_LAM, years=[target_year])
    if target_year not in pred.index:
        return None
    val = float(pred.loc[target_year])
    if not np.isfinite(val):
        return None
    if val == 0.0:
        position: dict[str, float] = {}
    else:
        sign = 1.0 if val > 0.0 else -1.0
        position = {ALMOND_GROW_TICKER: -0.5 * sign, ALMOND_PROC_TICKER: 0.5 * sign}
    return val, 0.0, position


def compute_crop_forecast(
    region: str,
    target_year: int,
    data: Mapping[str, pd.Series],
    as_of: date,
) -> tuple[float, float, dict[str, float] | None] | None:
    """Compute ``(prediction, baseline, position)`` for one crop region and target year."""
    if region == "olive_spain":
        res = olive_forecast(data, target_year, as_of=as_of)
        if res is None:
            return None
        return res[0], res[1], None
    if region in SOFTS_TICKERS:
        return _build_softs_forecast(region, target_year, data, as_of)
    if region == "cattle_au":
        return _build_cattle_forecast(target_year, data, as_of)
    if region == "almond_ca":
        return _build_almond_forecast(target_year, data, as_of)
    raise ValueError(f"Unknown crop forecast region: {region!r}")


def record_due_forecasts(
    *,
    as_of: date | None = None,
    data_by_idea: Mapping[str, Mapping[str, pd.Series]] | None = None,
) -> tuple[int, int, int]:
    """Record forecasts for every crop whose latest window is complete and not yet recorded.

    Returns ``(recorded, due, skipped)``.
    """
    today = datetime.now(UTC).date() if as_of is None else as_of
    recorded = 0
    due = 0
    skipped = 0

    for region, spec in CROP_FORECAST_SPECS.items():
        idea = FORECAST_IDEA_BY_REGION[region]
        target_year = _latest_completed_year(spec, today)
        target_period = str(target_year)

        existing = store.list_forecasts(idea)
        if any(row["target_period"] == target_period for row in existing):
            skipped += 1
            continue

        due += 1
        data = data_by_idea[idea] if data_by_idea is not None and idea in data_by_idea else _load_rule_data(idea, today)
        built = compute_crop_forecast(region, target_year, data, today)
        if built is None:
            logger.warning("Forecast %s %s due but data is incomplete/insufficient", idea, target_period)
            continue

        prediction, baseline, position = built
        data_through = _data_through_date(data, today)
        inserted = store.record_forecast(
            idea=idea,
            made_on=today,
            target_period=target_period,
            prediction=prediction,
            baseline=baseline,
            data_through=data_through,
            position=position,
        )
        if inserted:
            recorded += 1
            logger.info(
                "Recorded forecast %s %s: pred=%.4f base=%.4f pos=%s",
                idea,
                target_period,
                prediction,
                baseline,
                position,
            )

    return recorded, due, skipped


def score_available_forecasts(
    *,
    as_of: date | None = None,
    outcomes: Mapping[str, pd.Series] | None = None,
) -> int:
    """Score every unscored forecast row whose target year exists in the truth CSVs."""
    today = datetime.now(UTC).date() if as_of is None else as_of
    truth_map = _truth_outcomes() if outcomes is None else outcomes
    unscored = store.list_forecasts(unscored_only=True)
    scored = 0

    for row in unscored:
        idea = row["idea"]
        series = truth_map.get(idea)
        if series is None or series.empty:
            continue
        try:
            year = int(row["target_period"])
        except (TypeError, ValueError):
            continue
        if year not in series.index:
            continue
        outcome = float(series.loc[year])
        if not np.isfinite(outcome):
            continue
        updated = store.score_forecast(
            idea=idea,
            target_period=row["target_period"],
            outcome=outcome,
            scored_on=today,
            made_on=row["made_on"],
        )
        scored += updated
        if updated:
            logger.info("Scored forecast %s %s: outcome=%.4f", idea, row["target_period"], outcome)

    return scored


def run_forecasts(
    *,
    as_of: date | None = None,
    data_by_idea: Mapping[str, Mapping[str, pd.Series]] | None = None,
    outcomes: Mapping[str, pd.Series] | None = None,
) -> ForecastJobResult:
    """Record due annual crop forecasts and score any forecasts with truth outcomes."""
    today = datetime.now(UTC).date() if as_of is None else as_of
    recorded, due, skipped = record_due_forecasts(as_of=today, data_by_idea=data_by_idea)
    scored = score_available_forecasts(as_of=today, outcomes=outcomes)
    return ForecastJobResult(recorded=recorded, scored=scored, due=due, skipped=skipped)


__all__ = [
    "FORECAST_IDEA_BY_REGION",
    "POWER_SOURCE",
    "ForecastJobResult",
    "compute_crop_forecast",
    "record_due_forecasts",
    "run_forecasts",
    "score_available_forecasts",
]
