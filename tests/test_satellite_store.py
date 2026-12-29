"""Tests for point-in-time satellite observations and signal forecasts store."""

from datetime import date

import pandas as pd

from tradingbot.utils.db import SatelliteObservation, SignalForecast
from tradingbot.utils.satellite import store


def test_revision_invisible_before_arrival_date(sqlite_db, db_session):
    obs = date(2026, 1, 10)
    assert (
        store.add_observations(
            "power",
            [
                {
                    "region": "coffee_brazil",
                    "variable": "PRECTOTCORR",
                    "obs_date": obs,
                    "value": 10.0,
                    "arrival_date": date(2026, 1, 14),
                }
            ],
        )
        == 1
    )
    # Later revision for the same obs_date must append a new row, never update.
    assert (
        store.add_observations(
            "power",
            [
                {
                    "region": "coffee_brazil",
                    "variable": "PRECTOTCORR",
                    "obs_date": obs,
                    "value": 14.5,
                    "arrival_date": date(2026, 1, 20),
                }
            ],
        )
        == 1
    )

    rows = (
        db_session.query(SatelliteObservation)
        .order_by(SatelliteObservation.arrival_date)
        .all()
    )
    assert [(r.arrival_date, r.value) for r in rows] == [
        (date(2026, 1, 14), 10.0),
        (date(2026, 1, 20), 14.5),
    ]

    assert store.observations("power", "coffee_brazil", "PRECTOTCORR", as_of=date(2026, 1, 13)).empty
    before = store.observations("power", "coffee_brazil", "PRECTOTCORR", as_of=date(2026, 1, 19))
    after = store.observations("power", "coffee_brazil", "PRECTOTCORR", as_of=date(2026, 1, 20))
    assert before.loc[pd.Timestamp(obs)] == 10.0
    assert after.loc[pd.Timestamp(obs)] == 14.5

    # In-memory slicing matches DB point-in-time query.
    hist = store.observation_history("power", "coffee_brazil", "PRECTOTCORR")
    assert store.as_of_series(hist, date(2026, 1, 19)).loc[pd.Timestamp(obs)] == 10.0
    assert store.as_of_series(hist, date(2026, 1, 20)).loc[pd.Timestamp(obs)] == 14.5


def test_readding_same_value_adds_no_row(sqlite_db, db_session):
    obs = date(2026, 2, 1)
    assert (
        store.add_observations(
            "s5p",
            [
                {
                    "region": "Yazoo",
                    "variable": "no2_excess",
                    "obs_date": obs,
                    "value": 1.2e-5,
                    "arrival_date": date(2026, 2, 4),
                }
            ],
        )
        == 1
    )
    # Same value on same arrival_date and on a later arrival_date must add no row.
    assert (
        store.add_observations(
            "s5p",
            [
                {
                    "region": "Yazoo",
                    "variable": "no2_excess",
                    "obs_date": obs,
                    "value": 1.2e-5,
                    "arrival_date": date(2026, 2, 4),
                },
                {
                    "region": "Yazoo",
                    "variable": "no2_excess",
                    "obs_date": obs,
                    "value": 1.2e-5,
                    "arrival_date": date(2026, 2, 10),
                },
                {
                    "region": "Yazoo",
                    "variable": "no2_excess",
                    "obs_date": date(2026, 2, 2),
                    "value": float("nan"),
                    "arrival_date": date(2026, 2, 10),
                },
            ],
        )
        == 0
    )
    assert db_session.query(SatelliteObservation).count() == 1


def test_backfill_arrival_date_uses_lag_days(sqlite_db, db_session):
    assert store.LAG_DAYS == {"power": 4, "gefs": 1, "sentinel2": 3, "s5p": 3}
    obs = date(2026, 3, 6)
    assert (
        store.add_observations(
            "gefs",
            [{"region": "cities_us", "variable": "wk2", "obs_date": obs, "value": 9.5}],
            backfill=True,
        )
        == 1
    )
    row = db_session.query(SatelliteObservation).one()
    assert row.arrival_date == date(2026, 3, 7)
    assert store.latest_obs_date("gefs", "cities_us", "wk2") == obs
    assert store.existing_obs_dates("gefs", "cities_us", "wk2") == {obs}


def test_record_and_score_forecast_idempotent(sqlite_db, db_session):
    assert store.record_forecast(
        idea="olives",
        made_on=date(2026, 6, 5),
        target_period="2026",
        prediction=0.12,
        baseline=0.0,
        data_through=date(2026, 5, 31),
        position={"olive": 1.0},
    )
    # Duplicate key must not overwrite prediction or position.
    assert not store.record_forecast(
        idea="olives",
        made_on=date(2026, 6, 5),
        target_period="2026",
        prediction=0.99,
        baseline=0.5,
        data_through=date(2026, 5, 31),
        position={"olive": -1.0},
    )
    assert db_session.query(SignalForecast).count() == 1
    row = db_session.query(SignalForecast).one()
    assert row.prediction == 0.12
    assert row.position == {"olive": 1.0}
    assert row.outcome is None

    assert len(store.list_forecasts(unscored_only=True)) == 1
    assert store.score_forecast("olives", "2026", outcome=0.18, scored_on=date(2027, 1, 15)) == 1
    # Re-scoring must be a no-op and preserve the original outcome and scored_on.
    assert store.score_forecast("olives", "2026", outcome=-0.50, scored_on=date(2027, 2, 1)) == 0
    assert store.list_forecasts(unscored_only=True) == []
    scored = store.list_forecasts("olives")
    assert len(scored) == 1
    assert scored[0]["outcome"] == 0.18
    assert scored[0]["scored_on"] == date(2027, 1, 15)
