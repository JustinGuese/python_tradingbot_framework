"""Point-in-time storage for satellite observations and signal forecasts.

Every observation row carries both `obs_date` (the day the reading describes) and
`arrival_date` (the day the reading became known to us). Changed values are
always appended as a new row with the new `arrival_date`, never updated in place,
so `observations(..., as_of)` only sees revisions available on or before `as_of`.

Uses the session's own dialect (SQLite or PostgreSQL) for ON CONFLICT DO NOTHING
so the same code runs unchanged in tests and production.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects import postgresql, sqlite

from tradingbot.utils.db import SatelliteObservation, SignalForecast, get_db_session

# Assumed publication lag (days after obs_date) when backfilling historical rows.
LAG_DAYS: dict[str, int] = {
    "power": 4,
    "gefs": 1,
    "sentinel2": 3,
    "s5p": 3,
    "vhi": 14,
    "eia": 7,  # the report is out 6 days after the week ends
}

_REQUIRED_OBS_KEYS = ("region", "variable", "obs_date", "value")
_OBS_CONFLICT = ["source", "region", "variable", "obs_date", "arrival_date"]
_FORECAST_CONFLICT = ["idea", "target_period", "made_on"]
_CHUNK = 2000

DateLike = date | datetime | pd.Timestamp | str


def _to_date(value: DateLike) -> date:
    """Normalize date/datetime/Timestamp/ISO-string inputs to a calendar `date`."""
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    raise TypeError(f"Unsupported date value: {value!r}")


def _today_utc() -> date:
    return datetime.now(UTC).date()


def _values_equal(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-15)


def _insert_fn(session):
    return sqlite.insert if session.get_bind().dialect.name == "sqlite" else postgresql.insert


def default_arrival_date(source: str, obs_date: DateLike, *, backfill: bool = False) -> date:
    """Return the default arrival date for an observation.

    For backfilled rows, returns `obs_date + LAG_DAYS[source]`. For live rows,
    returns today's UTC date.
    """
    obs = _to_date(obs_date)
    if backfill:
        if source not in LAG_DAYS:
            raise ValueError(f"Unknown satellite source {source!r}; expected one of {sorted(LAG_DAYS)}")
        return obs + timedelta(days=LAG_DAYS[source])
    return _today_utc()


def add_observations(
    source: str,
    rows: Iterable[dict[str, Any]],
    *,
    arrival_date: DateLike | None = None,
    backfill: bool = False,
) -> int:
    """Insert new observation values for `source`; never update existing rows.

    Each row dict must contain ``region``, ``variable``, ``obs_date``, and
    ``value``, and may optionally include ``arrival_date``. When a row omits
    ``arrival_date``, the kwarg ``arrival_date`` is used if provided; otherwise
    ``obs_date + LAG_DAYS[source]`` when ``backfill=True`` or today (UTC) when
    ``backfill=False``.

    Rows with ``value=None`` or non-finite floats (NaN/inf) are skipped. For each
    ``(source, region, variable, obs_date)``, a candidate row is inserted only if
    the most recent known value with ``arrival_date <= candidate.arrival_date``
    does not exist or differs from the candidate value.

    Returns the number of rows inserted.
    """
    default_arr = _to_date(arrival_date) if arrival_date is not None else None
    today = _today_utc()

    normalized: list[dict[str, Any]] = []
    for raw in rows:
        missing = [k for k in _REQUIRED_OBS_KEYS if k not in raw]
        if missing:
            raise ValueError(f"Observation row missing required key(s): {missing}")
        raw_val = raw["value"]
        if raw_val is None:
            continue
        val = float(raw_val)
        if not math.isfinite(val):
            continue

        obs_dt = _to_date(raw["obs_date"])
        if raw.get("arrival_date") is not None:
            arr_dt = _to_date(raw["arrival_date"])
        elif default_arr is not None:
            arr_dt = default_arr
        elif backfill:
            if source not in LAG_DAYS:
                raise ValueError(f"Unknown satellite source {source!r}; expected one of {sorted(LAG_DAYS)}")
            arr_dt = obs_dt + timedelta(days=LAG_DAYS[source])
        else:
            arr_dt = today

        normalized.append(
            {
                "source": source,
                "region": str(raw["region"]),
                "variable": str(raw["variable"]),
                "obs_date": obs_dt,
                "value": val,
                "arrival_date": arr_dt,
            }
        )

    if not normalized:
        return 0

    # Deterministic processing order across revisions in the same batch.
    normalized.sort(key=lambda r: (r["region"], r["variable"], r["obs_date"], r["arrival_date"]))

    # Scope existing-revision lookup to the (region, variable) pairs and date span in this batch.
    date_bounds: dict[tuple[str, str], list[date]] = {}
    for r in normalized:
        pair = (r["region"], r["variable"])
        if pair not in date_bounds:
            date_bounds[pair] = [r["obs_date"], r["obs_date"]]
        else:
            if r["obs_date"] < date_bounds[pair][0]:
                date_bounds[pair][0] = r["obs_date"]
            if r["obs_date"] > date_bounds[pair][1]:
                date_bounds[pair][1] = r["obs_date"]

    # Track sorted parallel lists of arrival dates and values per key for bisect lookup.
    known_dates: dict[tuple[str, str, date], list[date]] = defaultdict(list)
    known_values: dict[tuple[str, str, date], list[float]] = defaultdict(list)

    with get_db_session() as session:
        pair_items = list(date_bounds.items())
        for i in range(0, len(pair_items), 200):
            chunk = pair_items[i : i + 200]
            conds = [
                and_(
                    SatelliteObservation.region == region,
                    SatelliteObservation.variable == variable,
                    SatelliteObservation.obs_date >= lo,
                    SatelliteObservation.obs_date <= hi,
                )
                for (region, variable), (lo, hi) in chunk
            ]
            stmt = (
                select(
                    SatelliteObservation.region,
                    SatelliteObservation.variable,
                    SatelliteObservation.obs_date,
                    SatelliteObservation.arrival_date,
                    SatelliteObservation.value,
                )
                .where(SatelliteObservation.source == source, or_(*conds))
                .order_by(
                    SatelliteObservation.region,
                    SatelliteObservation.variable,
                    SatelliteObservation.obs_date,
                    SatelliteObservation.arrival_date,
                    SatelliteObservation.id,
                )
            )
            for region, variable, obs_dt, arr_dt, val in session.execute(stmt).all():
                key = (region, variable, obs_dt)
                known_dates[key].append(arr_dt)
                known_values[key].append(float(val))

        to_insert: list[dict[str, Any]] = []
        for row in normalized:
            key = (row["region"], row["variable"], row["obs_date"])
            arr_list = known_dates[key]
            val_list = known_values[key]
            pos = bisect_right(arr_list, row["arrival_date"])
            if pos > 0 and arr_list[pos - 1] == row["arrival_date"]:
                # Same unique key already exists (never update).
                continue
            if pos > 0 and _values_equal(val_list[pos - 1], row["value"]):
                # Unchanged value relative to the revision already in force at arrival_date.
                continue
            arr_list.insert(pos, row["arrival_date"])
            val_list.insert(pos, row["value"])
            to_insert.append(row)

        if not to_insert:
            return 0

        insert = _insert_fn(session)
        inserted = 0
        for i in range(0, len(to_insert), _CHUNK):
            stmt = (
                insert(SatelliteObservation)
                .values(to_insert[i : i + _CHUNK])
                .on_conflict_do_nothing(index_elements=_OBS_CONFLICT)
                .returning(SatelliteObservation.id)
            )
            inserted += len(session.execute(stmt).fetchall())
        return inserted


def observations(
    source: str,
    region: str,
    variable: str,
    as_of: DateLike,
    *,
    start: DateLike | None = None,
    end: DateLike | None = None,
) -> pd.Series:
    """Return a float Series indexed by `obs_date` with the newest revision where `arrival_date <= as_of`."""
    as_of_dt = _to_date(as_of)
    conditions = [
        SatelliteObservation.source == source,
        SatelliteObservation.region == region,
        SatelliteObservation.variable == variable,
        SatelliteObservation.arrival_date <= as_of_dt,
    ]
    if start is not None:
        conditions.append(SatelliteObservation.obs_date >= _to_date(start))
    if end is not None:
        conditions.append(SatelliteObservation.obs_date <= _to_date(end))

    ranked = (
        select(
            SatelliteObservation.obs_date,
            SatelliteObservation.value,
            func.row_number()
            .over(
                partition_by=SatelliteObservation.obs_date,
                order_by=(SatelliteObservation.arrival_date.desc(), SatelliteObservation.id.desc()),
            )
            .label("rn"),
        )
        .where(*conditions)
        .subquery()
    )
    stmt = select(ranked.c.obs_date, ranked.c.value).where(ranked.c.rn == 1).order_by(ranked.c.obs_date)

    with get_db_session() as session:
        rows = session.execute(stmt).all()

    if not rows:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], name="obs_date"), name=variable)

    index = pd.DatetimeIndex([r[0] for r in rows], name="obs_date")
    values = [float(r[1]) for r in rows]
    return pd.Series(values, index=index, dtype=float, name=variable)


def observation_history(
    source: str,
    region: str,
    variable: str,
    *,
    start: DateLike | None = None,
    end: DateLike | None = None,
) -> pd.DataFrame:
    """Load all revisions for `(source, region, variable)` ordered by `(obs_date, arrival_date, id)`.

    Intended for bots that load observations once per run and slice per bar with
    :func:`as_of_series`.
    """
    conditions = [
        SatelliteObservation.source == source,
        SatelliteObservation.region == region,
        SatelliteObservation.variable == variable,
    ]
    if start is not None:
        conditions.append(SatelliteObservation.obs_date >= _to_date(start))
    if end is not None:
        conditions.append(SatelliteObservation.obs_date <= _to_date(end))

    stmt = (
        select(
            SatelliteObservation.obs_date,
            SatelliteObservation.arrival_date,
            SatelliteObservation.value,
        )
        .where(*conditions)
        .order_by(
            SatelliteObservation.obs_date,
            SatelliteObservation.arrival_date,
            SatelliteObservation.id,
        )
    )
    with get_db_session() as session:
        rows = session.execute(stmt).all()

    if not rows:
        return pd.DataFrame(
            {
                "obs_date": pd.Series(dtype="datetime64[ns]"),
                "arrival_date": pd.Series(dtype="datetime64[ns]"),
                "value": pd.Series(dtype=float),
            }
        )

    return pd.DataFrame(
        {
            "obs_date": pd.to_datetime([r[0] for r in rows]),
            "arrival_date": pd.to_datetime([r[1] for r in rows]),
            "value": [float(r[2]) for r in rows],
        }
    )


def as_of_series(history: pd.DataFrame, as_of: DateLike, *, name: str | None = None) -> pd.Series:
    """Slice a DataFrame from :func:`observation_history` to the newest revision with `arrival_date <= as_of`."""
    if history.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], name="obs_date"), name=name)

    cutoff = pd.Timestamp(_to_date(as_of))
    visible = history.loc[history["arrival_date"] <= cutoff]
    if visible.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], name="obs_date"), name=name)

    # Preserve input tie-break order (obs_date, arrival_date, id) using stable sort.
    latest = visible.sort_values(["obs_date", "arrival_date"], kind="mergesort").drop_duplicates(
        subset=["obs_date"], keep="last"
    )
    return pd.Series(
        latest["value"].to_numpy(dtype=float),
        index=pd.DatetimeIndex(latest["obs_date"], name="obs_date"),
        dtype=float,
        name=name,
    )


def existing_obs_dates(
    source: str,
    region: str,
    variable: str,
    *,
    start: DateLike | None = None,
    end: DateLike | None = None,
) -> set[date]:
    """Return the set of distinct `obs_date` values already stored for `(source, region, variable)`."""
    conditions = [
        SatelliteObservation.source == source,
        SatelliteObservation.region == region,
        SatelliteObservation.variable == variable,
    ]
    if start is not None:
        conditions.append(SatelliteObservation.obs_date >= _to_date(start))
    if end is not None:
        conditions.append(SatelliteObservation.obs_date <= _to_date(end))

    stmt = select(SatelliteObservation.obs_date).where(*conditions).distinct()
    with get_db_session() as session:
        return {row[0] for row in session.execute(stmt).all()}


def latest_obs_date(source: str, region: str, variable: str) -> date | None:
    """Return the latest stored `obs_date` for `(source, region, variable)`, or None if empty."""
    stmt = select(func.max(SatelliteObservation.obs_date)).where(
        SatelliteObservation.source == source,
        SatelliteObservation.region == region,
        SatelliteObservation.variable == variable,
    )
    with get_db_session() as session:
        return session.execute(stmt).scalar()


def record_forecast(
    idea: str,
    made_on: DateLike,
    target_period: str,
    prediction: float,
    baseline: float,
    data_through: DateLike,
    position: dict[str, Any] | None = None,
) -> bool:
    """Record a signal forecast idempotently on `(idea, target_period, made_on)`.

    Returns True if a new row was inserted, False if a row with the same key
    already existed. Existing forecasts are never overwritten.
    """
    pred = float(prediction)
    base = float(baseline)
    if not (math.isfinite(pred) and math.isfinite(base)):
        raise ValueError(f"Forecast prediction and baseline must be finite: prediction={pred!r}, baseline={base!r}")

    row = {
        "idea": str(idea),
        "made_on": _to_date(made_on),
        "target_period": str(target_period),
        "prediction": pred,
        "baseline": base,
        "position": position,
        "data_through": _to_date(data_through),
    }
    with get_db_session() as session:
        insert = _insert_fn(session)
        stmt = (
            insert(SignalForecast)
            .values(row)
            .on_conflict_do_nothing(index_elements=_FORECAST_CONFLICT)
            .returning(SignalForecast.id)
        )
        return session.execute(stmt).fetchone() is not None


def score_forecast(
    idea: str,
    target_period: str,
    outcome: float,
    scored_on: DateLike,
    *,
    made_on: DateLike | None = None,
) -> int:
    """Stamp `outcome` and `scored_on` onto unscored forecasts matching `(idea, target_period)`.

    Idempotent: rows that already have a non-null `outcome` are left untouched.
    Optionally restrict to a single `made_on` date. Returns rows updated.
    """
    out_val = float(outcome)
    if not math.isfinite(out_val):
        raise ValueError(f"Forecast outcome must be finite: {out_val!r}")

    conditions = [
        SignalForecast.idea == str(idea),
        SignalForecast.target_period == str(target_period),
        SignalForecast.outcome.is_(None),
    ]
    if made_on is not None:
        conditions.append(SignalForecast.made_on == _to_date(made_on))

    with get_db_session() as session:
        return (
            session.query(SignalForecast)
            .filter(*conditions)
            .update({"outcome": out_val, "scored_on": _to_date(scored_on)}, synchronize_session=False)
        )


def list_forecasts(idea: str | None = None, *, unscored_only: bool = False) -> list[dict[str, Any]]:
    """Return forecast rows as plain dicts ordered by `(idea, target_period, made_on)`."""
    conditions = []
    if idea is not None:
        conditions.append(SignalForecast.idea == str(idea))
    if unscored_only:
        conditions.append(SignalForecast.outcome.is_(None))

    stmt = (
        select(SignalForecast)
        .where(*conditions)
        .order_by(SignalForecast.idea, SignalForecast.target_period, SignalForecast.made_on)
    )
    with get_db_session() as session:
        rows = session.execute(stmt).scalars().all()
        return [
            {
                "id": r.id,
                "idea": r.idea,
                "made_on": r.made_on,
                "target_period": r.target_period,
                "prediction": float(r.prediction),
                "baseline": float(r.baseline),
                "position": r.position,
                "data_through": r.data_through,
                "outcome": None if r.outcome is None else float(r.outcome),
                "scored_on": r.scored_on,
            }
            for r in rows
        ]
