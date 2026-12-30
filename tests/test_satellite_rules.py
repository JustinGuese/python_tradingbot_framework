"""Focused unit tests for tradingbot.utils.satellite.rules."""

from __future__ import annotations

import itertools
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from tradingbot.utils.market_calendar import sessions_between
from tradingbot.utils.satellite import rules
from tradingbot.utils.satellite.store import as_of_series


def _daily_weather(start: str, end: str, seed: int = 0) -> dict[str, pd.Series]:
    """Deterministic daily weather series covering all WEATHER_REGIONS and WEATHER_VARS."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, end, freq="D", name="obs_date")
    doy = idx.dayofyear.to_numpy(dtype=float)
    seas = np.sin(2.0 * np.pi * doy / 365.25)
    data: dict[str, pd.Series] = {}
    for region in rules.WEATHER_REGIONS:
        data[rules.series_key(region, "PRECTOTCORR")] = pd.Series(
            np.clip(4.0 + 2.0 * seas + rng.normal(0.0, 2.5, len(idx)), 0.0, None), index=idx
        )
        data[rules.series_key(region, "GWETROOT")] = pd.Series(
            np.clip(0.55 + 0.15 * seas + rng.normal(0.0, 0.12, len(idx)), 0.05, 0.99), index=idx
        )
        data[rules.series_key(region, "T2M")] = pd.Series(
            18.0 + 10.0 * seas + rng.normal(0.0, 4.0, len(idx)), index=idx
        )
        data[rules.series_key(region, "T2M_MAX")] = pd.Series(
            26.0 + 8.0 * seas + rng.normal(0.0, 3.0, len(idx)), index=idx
        )
        data[rules.series_key(region, "T2M_MIN")] = pd.Series(
            12.0 + 8.0 * seas + rng.normal(0.0, 3.0, len(idx)), index=idx
        )
    return data


def _pr_pastz(s: pd.Series) -> pd.Series:
    out = pd.Series(np.nan, index=s.index)
    for m in range(1, 13):
        x = s[s.index.month == m]
        out[x.index] = (x - x.expanding(8).mean().shift()) / x.expanding(8).std().shift()
    return out


def _pr_walk_forward(F: pd.DataFrame, target: pd.Series, first: int = 8, lam: float = 3.0) -> pd.Series:
    out = {}
    for y in target.index:
        joined = F.join(target.rename("t"))
        tr = joined.loc[joined.index < y].dropna()
        if len(tr) < first or F.loc[y].isna().any():
            continue
        mu, sd = tr[F.columns].mean(), tr[F.columns].std()
        A = ((tr[F.columns] - mu) / sd).values
        b = tr.t.values - tr.t.mean()
        w = np.linalg.solve(A.T @ A + lam * np.eye(A.shape[1]), A.T @ b)
        out[y] = tr.t.mean() + ((F.loc[y] - mu) / sd).values @ w
    return pd.Series(out)


def test_softs_matches_pr_and_enforces_14d_lag():
    data = _daily_weather("2010-01-01", "2024-12-31", seed=1)
    region = "coffee_brazil"
    pw = pd.DataFrame({k: v for k, v in data.items() if k.startswith(f"{region}|")})
    mon = pw.resample("ME").mean()[pw.resample("ME").count() >= 25]

    def roll(s):
        return s.rolling(3, min_periods=3).mean()

    pr_comp = pd.DataFrame(
        {
            "dry (rain)": -_pr_pastz(roll(mon[f"{region}|PRECTOTCORR"])),
            "dry (soil moisture)": -_pr_pastz(roll(mon[f"{region}|GWETROOT"])),
            "heat (max temp)": _pr_pastz(roll(mon[f"{region}|T2M_MAX"])),
        }
    ).mean(axis=1, skipna=False)

    f = rules.softs_features(region, data)
    got_comp = pd.Series(f["composite"].to_numpy(), index=f.index.to_timestamp(how="end").normalize())
    pd.testing.assert_series_equal(got_comp, pr_comp, check_names=False, check_freq=False, atol=1e-12)

    # On 2024-05-13, April 2024 (+14d = 2024-05-14) is not yet known -> uses March 2024.
    # On 2024-05-14, April 2024 becomes known.
    def expected_w(month_end: str, ticker: str) -> dict[str, float]:
        val = pr_comp.loc[month_end]
        return {ticker: 1.0 if val > 0 else -1.0} if abs(val) > 0.5 else {}

    assert rules.coffee_brazil_weights(data, "2024-05-13") == expected_w("2024-03-31", "COFF.L")
    assert rules.coffee_brazil_weights(data, "2024-05-14") == expected_w("2024-04-30", "COFF.L")
    assert rules.cocoa_weights(data, "2024-05-14") is not None
    # Stale data (ends well before expected month) returns None.
    assert rules.coffee_brazil_weights(data, "2025-03-01") is None


def test_vietnam_and_cocoa_hold_only_in_the_cold_half():
    data = _daily_weather("2000-01-01", "2024-12-31", seed=4)
    viet = rules.softs_features("coffee_vietnam", data)["heat (max temp)"]
    cocoa = rules.softs_features("cocoa_westafrica", data, roll=12)["dry (rain)"]
    for day in ("2022-11-21", "2023-01-16", "2023-03-20", "2024-02-19", "2024-04-15"):
        month = pd.Timestamp(day).to_period("M") - 1  # month end + 14 days has passed
        hot = viet.loc[month - 6] > 0.0  # six months earlier
        assert rules.coffee_vietnam_weights(data, day) == ({"COFF.L": 1.0} if hot else {})
        unusual = abs(cocoa.loc[month]) > 0.5  # very wet or very dry
        assert rules.cocoa_weights(data, day) == ({"COCO.L": 1.0} if unusual else {})
    # May to October is always flat, even on a stale feed.
    assert rules.coffee_vietnam_weights(data, "2025-06-02") == {}
    assert rules.cocoa_weights(data, "2025-06-02") == {}
    assert rules.cocoa_weights(data, "2025-03-03") is None


def test_cattle_buys_a_wetter_pasture_and_uses_m_minus_2():
    data = _daily_weather("2010-01-01", "2024-12-31", seed=2)
    s = data["cattle_au|GWETROOT"]
    mon = s.resample("MS").mean()[s.resample("MS").count() >= 25]
    mon.index = mon.index.to_period("M")
    pr_z = _pr_pastz(mon.rolling(6).mean())

    got_z = rules.cattle_z(data)
    pd.testing.assert_series_equal(got_z, pr_z, check_names=False, atol=1e-12)

    # Month M = 2024-06 uses M-2 = 2024-04.
    change = pr_z - pr_z.shift(6)
    seen = set()
    for month in pd.period_range("2022-01", "2024-10", freq="M"):
        expected = {"ELD.AX": 0.5, "AAC.AX": 0.5} if change.loc[month] > 0 else {}
        assert rules.cattle_weights(data, (month + 2).to_timestamp() + pd.Timedelta(days=4)) == expected
        seen.add(bool(expected))
    assert seen == {True, False}
    assert rules.cattle_weights(data, "2025-04-01") is None


def test_almonds_and_olives_match_pr_walk_forward():
    data = _daily_weather("2000-01-01", "2025-12-31", seed=3)
    pw = pd.DataFrame(data)
    mon = pw.resample("MS").mean()[pw.resample("MS").count() >= 25]
    mon.index = mon.index.to_period("M")

    # Almonds parity with PR #4
    alm = rules.load_almonds_truth()
    anom = rules.trend_anom(alm)

    def win(s, y, months):
        v = s.reindex([pd.Period(year=y, month=m, freq="M") for m in months])
        return v.mean() if v.notna().all() else np.nan

    early = pd.DataFrame(
        {
            "bloom warmth (Feb-Mar T)": {y: win(mon["almond_ca|T2M"], y, [2, 3]) for y in alm.index},
            "bloom frost (Feb-Mar Tmin)": {y: win(mon["almond_ca|T2M_MIN"], y, [2, 3]) for y in alm.index},
            "bloom rain (Feb-Mar)": {y: win(mon["almond_ca|PRECTOTCORR"], y, [2, 3]) for y in alm.index},
            "winter soil moisture (Jan-Mar)": {y: win(mon["almond_ca|GWETROOT"], y, [1, 2, 3]) for y in alm.index},
        }
    )
    pr_pred = _pr_walk_forward(early, anom, first=8, lam=3.0)
    got_pred = rules.walk_forward(rules.almond_features(data, alm.index), anom, first=8, lam=3.0)
    pd.testing.assert_series_equal(got_pred, pr_pred, check_names=False, atol=1e-12)

    # The bot's model: rain and soil moisture only, and only a short crop is traded, April to August.
    traded = _pr_walk_forward(early.iloc[:, 2:], anom, first=8, lam=1.0)
    seen = set()
    for y, pred in traded.items():
        expected = {"SHV.AX": 0.5, "JBSS": -0.5} if pred < 0 else {}
        assert rules.almond_weights(data, f"{y}-04-30") == expected
        assert rules.almond_weights(data, f"{y}-08-28") == expected
        assert rules.almond_weights(data, f"{y}-09-05") == {}
        seen.add(bool(expected))
    assert seen == {True, False}

    # Olives "data up to May only" parity with PR #4
    oil = rules.load_olive_oil_truth()
    ochg = (np.log(oil) - np.log(oil).shift().rolling(4, min_periods=3).mean()).dropna()
    wet = [(-1, m) for m in (10, 11, 12)] + [(0, m) for m in (1, 2, 3, 4, 5)]

    def span(s, yr, ms):
        v = s.reindex([pd.Period(year=yr + dy, month=m, freq="M") for dy, m in ms])
        return v.mean() if v.notna().all() else np.nan

    of = pd.DataFrame(
        {
            "rain Oct-May": {yr: span(mon["olive_spain|PRECTOTCORR"], yr, wet) for yr in oil.index},
            "flowering heat Apr-May": {yr: span(mon["olive_spain|T2M_MAX"], yr, [(0, 4), (0, 5)]) for yr in oil.index},
        }
    )
    pr_olive = _pr_walk_forward(of, ochg, first=8, lam=3.0)
    got_olive = rules.olive_walk_forward(data)
    pd.testing.assert_series_equal(got_olive, pr_olive, atol=1e-12)
    fc = rules.olive_forecast(data, int(pr_olive.index[-1]))
    assert fc is not None and fc[0] == pytest.approx(pr_olive.iloc[-1]) and fc[1] == 0.0


def test_gas_shorts_in_winter_unless_week1_demand_is_high():
    rng = np.random.default_rng(7)
    idx = pd.date_range("2012-01-01", "2024-12-31", freq="D", name="obs_date")
    doy = idx.dayofyear.to_numpy(dtype=float)
    temp = pd.Series(18.0 + 12.0 * np.sin(2.0 * np.pi * doy / 365.25) + rng.normal(0.0, 4.0, len(idx)), index=idx)
    degree = ((18.0 - temp).clip(lower=0.0) + (temp - 18.0).clip(lower=0.0)).resample("W-FRI").mean()

    fris = pd.date_range("2020-01-03", "2024-12-13", freq="W-FRI", name="obs_date")
    target = fris + pd.Timedelta(weeks=2)
    wk2 = pd.Series(degree.reindex(target).to_numpy() + rng.normal(1.5, 2.0, len(fris)), index=fris)

    # PR #4 seasonal_anom + forecast_anom
    wkn = degree.index.isocalendar().week.astype(int).values
    demand = pd.Series(np.nan, index=degree.index)
    for w in np.unique(wkn):
        x = degree[wkn == w]
        demand[x.index] = x - x.rolling(10, min_periods=5).mean().shift()
    clim = degree - demand
    raw = pd.Series(wk2.values - clim.reindex(target).values, index=fris)
    err = pd.Series(wk2.values - degree.reindex(target).values, index=fris)
    pr_a2 = raw - err.shift(2).rolling(52, min_periods=8).mean()

    data = {"cities_us|T2M": temp, "cities_us|wk2": wk2}
    got_a2, _ = rules.gas_forecast_anom(temp, wk2, ahead=2)
    pd.testing.assert_series_equal(got_a2, pr_a2, check_names=False, check_freq=False, atol=1e-12)

    wk1 = pd.Series(
        degree.reindex(fris + pd.Timedelta(weeks=1)).to_numpy() + rng.normal(1.0, 2.0, len(fris)), index=fris
    )
    anom, _ = rules.gas_forecast_anom(temp, wk1, ahead=1)
    z = anom / anom.expanding(26).std().shift()
    data = {"cities_us|T2M": temp, "cities_us|wk1": wk1}

    seen = set()
    for issue in pd.date_range("2023-11-03", "2024-03-22", freq="W-FRI"):
        expected = {} if z.loc[issue] > 0.5 else {"UNG": -1.0}
        # Held Saturday..Friday following issue Friday.
        assert rules.gas_weights(data, issue + pd.Timedelta(days=3)) == expected
        seen.add(bool(expected))
    assert seen == {True, False}
    # April to October is flat; a missing issue Friday in winter is a hold.
    assert rules.gas_weights(data, "2024-06-03") == {}
    assert rules.gas_weights(data, "2024-12-25") is None


def test_ships_baseline_min_images_and_signal():
    base = rules.load_la_2019_medians()
    assert len(base) == 11
    assert base.mean() == pytest.approx(31.5)

    # 2024-03 has 3 clear images with median 45 -> z = (45 - 31.5) / 8.488 > 1 -> MATX 1.0 in April.
    # 2024-04 has only 2 clear images -> May holds until the 10th, then goes flat.
    # 2024-05 has 3 clear images with median 30 -> z < 1 -> {} in June.
    idx = pd.to_datetime(
        [
            "2024-03-05",
            "2024-03-15",
            "2024-03-25",
            "2024-04-05",
            "2024-04-15",
            "2024-05-02",
            "2024-05-12",
            "2024-05-22",
        ]
    )
    ships = pd.Series([44.0, 45.0, 50.0, 60.0, 62.0, 29.0, 30.0, 31.0], index=idx)
    data = {"la_long_beach|ships": ships}

    assert rules.ships_weights(data, "2024-04-10") == {"MATX": 1.0}
    assert rules.ships_weights(data, "2024-05-10") is None
    assert rules.ships_weights(data, "2024-05-11") == {}
    assert rules.ships_weights(data, "2024-06-10") == {}


def test_outages_cooldown_hold_sessions_and_gross_cap():
    start = date(2025, 1, 1)
    days = [start + timedelta(days=i) for i in range(420)]
    idx = pd.DatetimeIndex(days)
    t = np.arange(len(days), dtype=float)

    def make_site(drop_from: int | None = None, base_level: float = 10.0) -> pd.Series:
        vals = base_level + 0.5 * np.sin(2.0 * np.pi * t / 14.0)
        if drop_from is not None:
            vals[drop_from : drop_from + 25] = 0.5
        return pd.Series(vals, index=idx)

    mesa = make_site(drop_from=385)
    ras = make_site(drop_from=385)
    abu = make_site(drop_from=385)
    pl = make_site(drop_from=385)
    farm_zero = make_site(drop_from=385, base_level=-1.0)  # median <= 0 must never alert

    assert rules.detect_outage_alerts(farm_zero) == []
    alerts = rules.detect_outage_alerts(mesa)
    assert all((b - a).days > rules.OUTAGE_COOLDOWN_DAYS for a, b in itertools.pairwise(alerts))
    drop_alerts = [d for d in alerts if d >= days[385]]
    assert len(drop_alerts) == 1  # 30-day cooldown collapses the 25-day drop to a single alert
    alert_day = drop_alerts[0]

    # Single rival alert holds 10 NYSE sessions.
    d_active = alert_day
    d_end = alert_day
    while sessions_between(alert_day, d_end) < rules.OUTAGE_HOLD_SESSIONS:
        d_active = d_end
        d_end += timedelta(days=1)

    single = {"Mesaieed|no2_excess": mesa}
    assert rules.outage_weights(single, d_active) == {"CF": 0.5, "NTR": 0.5}
    assert rules.outage_weights(single, d_end) == {}

    # Multiple simultaneous alerts (3 rivals + PointLisas -> CF +1.5, NTR +0.5 -> scaled to gross 1.0).
    multi = {
        "Mesaieed|no2_excess": mesa,
        "RasLaffan|no2_excess": ras,
        "AbuQir|no2_excess": abu,
        "PointLisas|no2_excess": pl,
    }
    w = rules.outage_weights(multi, alert_day)
    assert w is not None and len(w) > 0
    assert sum(abs(v) for v in w.values()) <= 1.0 + 1e-12
    assert w["CF"] == pytest.approx(0.75) and w["NTR"] == pytest.approx(0.25)

    # Stale feed: the hold window is over, so the book is flattened; no data at all holds.
    assert rules.outage_weights(single, days[-1] + timedelta(days=30)) == {}
    assert rules.outage_weights({}, days[-1]) is None


def test_future_arrivals_never_change_as_of_result():
    base_data = _daily_weather("2010-01-01", "2024-12-31", seed=9)
    as_of = "2024-06-20"

    # Build a point-in-time history where extreme values arrive AFTER as_of.
    def add_future_revision(s: pd.Series, extra_val: float) -> pd.DataFrame:
        hist = pd.DataFrame(
            {
                "obs_date": s.index,
                "arrival_date": s.index,
                "value": s.to_numpy(dtype=float),
            }
        )
        future_rows = pd.DataFrame(
            {
                "obs_date": pd.to_datetime(["2024-05-01", "2024-07-01"]),
                "arrival_date": pd.to_datetime(["2024-06-25", "2024-07-05"]),
                "value": [extra_val, extra_val],
            }
        )
        return pd.concat([hist, future_rows], ignore_index=True)

    sliced_before = {k: as_of_series(add_future_revision(v, 9999.0), as_of) for k, v in base_data.items()}
    sliced_alt = {k: as_of_series(add_future_revision(v, -9999.0), as_of) for k, v in base_data.items()}

    # Even if future obs_dates (> as_of) are passed directly without pre-slicing, rules ignore them.
    extra_idx = pd.date_range("2024-06-21", "2024-08-31", freq="D", name="obs_date")
    polluted_direct = {
        k: pd.concat([v.loc[v.index <= as_of], pd.Series(9999.0, index=extra_idx)]) for k, v in base_data.items()
    }

    for fn in (rules.coffee_brazil_weights, rules.coffee_vietnam_weights, rules.cocoa_weights, rules.cattle_weights):
        r1 = fn(sliced_before, as_of)
        r2 = fn(sliced_alt, as_of)
        r3 = fn(polluted_direct, as_of)
        assert r1 == r2 == r3
