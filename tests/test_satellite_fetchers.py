"""Unit tests for satellite fetchers, jobs, forecasts, and backfill CLI.

All tests are offline (no network, no real DB; SQLite in-memory via ``sqlite_db``).
"""

from __future__ import annotations

import ast
import datetime as dt
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from tradingbot import (
    satbackfill,
    satforecasts,
    satgefssnapshot,
    satno2snapshot,
    satshipssnapshot,
    satweathersnapshot,
)
from tradingbot.utils.satellite import forecasts, gefs, no2, power, sentinel, store
from tradingbot.utils.satellite.rules import (
    GAS_GEFS_WK1_VAR,
    GAS_GEFS_WK2_VAR,
    GAS_WEATHER_REGION,
    GEFS_SOURCE,
    OUTAGE_NO2_VARIABLE,
    POWER_SOURCE,
    S5P_SOURCE,
    SENTINEL2_SOURCE,
    SHIPS_REGION,
    SHIPS_VARIABLE,
    series_key,
)


def _fake_resp(*, text: str = "", json_data: dict | None = None, content: bytes = b""):
    return types.SimpleNamespace(text=text, content=content, json=lambda: json_data)


def test_no_top_level_rasterio_or_eccodes_imports():
    """rasterio and eccodes must only be imported inside functions."""
    sat_dir = Path(__file__).resolve().parent.parent / "tradingbot" / "utils" / "satellite"
    for name in ("gefs.py", "sentinel.py", "no2.py"):
        tree = ast.parse((sat_dir / name).read_text())
        for node in tree.body:
            if isinstance(node, ast.Import):
                names = {alias.name.split(".")[0] for alias in node.names}
                assert not (names & {"rasterio", "eccodes"}), f"Top-level import in {name}: {names}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                assert root not in {"rasterio", "eccodes"}, f"Top-level from-import in {name}: {node.module}"


def test_power_parse_and_point_mean():
    payload_a = {
        "header": {"fill_value": -999.0},
        "properties": {
            "parameter": {
                "PRECTOTCORR": {"20260101": 10.0, "20260102": -999.0, "20260103": 4.0},
                "T2M": {"20260101": 20.0, "20260102": 22.0},
            }
        },
    }
    payload_b = {
        "header": {"fill_value": -999.0},
        "properties": {
            "parameter": {
                "PRECTOTCORR": {"20260101": 20.0, "20260102": 6.0, "20260103": -999.0},
                "T2M": {"20260101": 24.0, "20260102": 26.0},
            }
        },
    }
    pa = power.parse_power_response(payload_a, variables=("PRECTOTCORR", "T2M"))
    pb = power.parse_power_response(payload_b, variables=("PRECTOTCORR", "T2M"))
    agg = power.aggregate_point_series([pa, pb], variables=("PRECTOTCORR", "T2M"))

    assert agg["PRECTOTCORR"][dt.date(2026, 1, 1)] == 15.0
    assert agg["PRECTOTCORR"][dt.date(2026, 1, 2)] == 6.0
    assert agg["PRECTOTCORR"][dt.date(2026, 1, 3)] == 4.0
    assert agg["T2M"][dt.date(2026, 1, 1)] == 22.0
    assert agg["T2M"][dt.date(2026, 1, 2)] == 24.0


def test_gefs_parse_idx_decode_and_degree_days(monkeypatch):
    idx_text = "\n".join(
        [
            "1:0:d=2026120400:HGT:500 mb:30 hour fcst:",
            "2:100:d=2026120400:TMP:2 m above ground:30 hour fcst:",
            "3:250:d=2026120400:UGRD:10 m above ground:30 hour fcst:",
            "4:400:d=2026120400:TMP:2 m above ground:42 hour fcst:",
        ]
    )
    parsed = gefs.parse_idx(idx_text)
    assert parsed == {30: "bytes=100-249", 42: "bytes=400-"}

    # 0.5 deg global grid starting at lat=90, lon=0 (720 x 361)
    grid = np.full((361, 720), 283.15, dtype=float)  # 10 C -> 8 HDD vs 18 C
    released = []
    fake_eccodes = types.SimpleNamespace(
        codes_new_from_message=lambda raw: "handle",
        codes_get=lambda h, key: {
            "Ni": 720,
            "Nj": 361,
            "latitudeOfFirstGridPointInDegrees": 90.0,
            "iDirectionIncrementInDegrees": 0.5,
            "jDirectionIncrementInDegrees": 0.5,
        }[key],
        codes_get_values=lambda h: grid.ravel(),
        codes_release=lambda h: released.append(h),
    )
    monkeypatch.setitem(sys.modules, "eccodes", fake_eccodes)

    temp_c = gefs.decode_grib_message(b"fake-grib", points=[(40.5, -74.0), (41.5, -87.5)])
    assert np.isclose(temp_c, 10.0)
    assert released == ["handle"]

    # Days 1-7 at 8 C (10 DD), days 8-14 at 23 C (5 DD)
    temps = [8.0] * 14 + [23.0] * 14
    wk1, wk2 = gefs.compute_wk_degree_days(temps)
    assert np.isclose(wk1, 10.0)
    assert np.isclose(wk2, 5.0)


def test_sentinel_masking_and_ship_count():
    assert sentinel.baseline_offset({"s2:processing_baseline": "03.01"}) == 0
    assert sentinel.baseline_offset({"s2:processing_baseline": "04.00"}) == 1000
    assert sentinel.baseline_offset({"s2:processing_baseline": "05.00", "earthsearch:boa_offset_applied": True}) == 0

    clear_scl = np.full((20, 20), 6, dtype=np.uint8)
    assert sentinel.is_clear_scene(clear_scl) is True
    cloudy_scl = clear_scl.copy()
    cloudy_scl[:5, :] = 9
    assert sentinel.is_clear_scene(cloudy_scl) is False

    # Construct 3 scenes with bright static land block on the left.
    stack = []
    for _ in range(3):
        arr = np.full((80, 80), 200, dtype=np.uint16)
        arr[:, :15] = 2000
        stack.append(arr)
    land = sentinel.build_land_mask(stack, dilate_iters=2)
    assert land[40, 5]
    assert not land[40, 50]

    scene = stack[0].copy()
    # Elongated ship: 3 x 12 = 36 px (> MIN_PX=20, high elongation)
    scene[20:23, 35:47] = 1500
    # Round glint blob: 6 x 6 = 36 px (should be counted in any_shape, NOT ships)
    scene[55:61, 55:61] = 1500
    counts = sentinel.count_ships(scene, land)
    assert counts["ships"] == 1
    assert counts["any_shape"] == 2
    assert counts["big_blobs"] == 0


def test_no2_pagination_and_neighbour_fallback():
    k_far = "COGT/NRTI/L2__NO2___/2026/12/20/S5P_NRTI_L2__NO2____20261220T120000_20261220T120500_x_PRODUCT_nitrogendioxide_tropospheric_column_4326.tif"
    k_mid = "COGT/NRTI/L2__NO2___/2026/12/20/S5P_NRTI_L2__NO2____20261220T132500_20261220T133500_x_PRODUCT_nitrogendioxide_tropospheric_column_4326.tif"
    k_nbr = "COGT/NRTI/L2__NO2___/2026/12/20/S5P_NRTI_L2__NO2____20261220T133500_20261220T134500_x_PRODUCT_nitrogendioxide_tropospheric_column_4326.tif"

    page1 = f"""<?xml version="1.0" encoding="UTF-8"?>
    <ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
      <IsTruncated>true</IsTruncated>
      <NextContinuationToken>tok+1</NextContinuationToken>
      <Contents><Key>{k_far}</Key></Contents>
      <Contents><Key>{k_mid}</Key></Contents>
    </ListBucketResult>"""
    page2 = f"""<?xml version="1.0" encoding="UTF-8"?>
    <ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
      <IsTruncated>false</IsTruncated>
      <Contents><Key>{k_nbr}</Key></Contents>
      <Contents><Key>COGT/NRTI/L2__NO2___/2026/12/20/ignore_qa_value_4326.tif</Key></Contents>
    </ListBucketResult>"""

    seen_tokens = []

    def fake_get(url, *, params=None, timeout=60):
        tok = (params or {}).get("continuation-token")
        seen_tokens.append(tok)
        return _fake_resp(text=page2 if tok == "tok+1" else page1)

    keys = no2.list_no2_keys(dt.date(2026, 12, 20), kind="NRTI", http_get=fake_get)
    assert seen_tokens == [None, "tok+1"]
    assert keys == [k_far, k_mid, k_nbr]

    # Containing granule k_mid returns all NaN (misses site); neighbour k_nbr succeeds.
    good_no2 = np.full((60, 60), 0.0001, dtype=float)
    good_no2[23:37, 23:37] = 0.0006
    good_qa = np.full((60, 60), 0.9, dtype=float)
    empty_no2 = np.full((60, 60), np.nan, dtype=float)
    tried = []

    def fake_read(url, lat, lon, radius):
        tried.append(url)
        if "20261220T132500" in url:
            return empty_no2, None
        if "qa_value" in url:
            return good_qa, None
        return good_no2, None

    val = no2.fetch_site_day("Yazoo", 32.9, 0.0, dt.date(2026, 12, 20), keys, read_fn=fake_read)
    assert val is not None
    assert np.isclose(val, 0.0005, atol=1e-6)
    assert any("20261220T132500" in u for u in tried)
    assert any("20261220T133500" in u for u in tried)


def test_no2_cloudy_gaps_are_not_due_but_a_stale_feed_is(sqlite_db):
    listing = types.SimpleNamespace(text="<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>")
    today = dt.datetime.now(dt.UTC).date()

    def run():
        return no2.capture_no2(http_get=lambda *a, **k: listing)

    assert run().due  # nothing stored: the feed has delivered nothing
    row = {"region": "Yazoo", "variable": "no2_excess", "obs_date": today - dt.timedelta(days=2), "value": 1e-5}
    store.add_observations(S5P_SOURCE, [row])
    assert not run().due  # the other days are still missing, but the feed is fresh


def test_forecasts_record_and_score_idempotent(sqlite_db):
    # Inject synthetic olive data covering 2002..2025 (so May 2025 is complete).
    dates = pd.date_range("2001-01-01", "2025-05-31", freq="D")
    rng = np.random.default_rng(7)
    rain = pd.Series(2.0 + 0.5 * rng.normal(size=len(dates)), index=dates)
    tmax = pd.Series(22.0 + 2.0 * rng.normal(size=len(dates)), index=dates)
    olive_data = {
        series_key("olive_spain", "PRECTOTCORR"): rain,
        series_key("olive_spain", "T2M_MAX"): tmax,
    }

    res1 = forecasts.run_forecasts(
        as_of=dt.date(2025, 6, 15),
        data_by_idea={"olive": olive_data},
    )
    assert res1.recorded >= 1

    # Running again for the same window does not insert duplicate rows.
    res2 = forecasts.run_forecasts(
        as_of=dt.date(2025, 6, 22),
        data_by_idea={"olive": olive_data},
    )
    olive_rows = store.list_forecasts("olive")
    assert len(olive_rows) == 1
    assert olive_rows[0]["target_period"] == "2025"
    assert olive_rows[0]["outcome"] is not None  # 2025 is in olive_oil.csv
    assert res2.recorded == 0

    # Manual unscored row gets scored once when truth outcome exists.
    assert store.record_forecast("olive", dt.date(2024, 6, 10), "2024", 0.1, 0.0, dt.date(2024, 5, 31))
    assert forecasts.score_available_forecasts(as_of=dt.date(2025, 6, 22)) == 1
    assert forecasts.score_available_forecasts(as_of=dt.date(2025, 6, 29)) == 0


def test_data_jobs_exit_1_when_due_and_empty(monkeypatch):
    jobs = [
        (
            satweathersnapshot,
            "capture_weather",
            power.WeatherCaptureResult(rows=0, due=True, regions_ok=0, failed=["almond_ca"]),
        ),
        (
            satgefssnapshot,
            "capture_gefs",
            gefs.GefsCaptureResult(rows=0, due=True, fridays_ok=0, failed=["2026-12-25"]),
        ),
        (
            satshipssnapshot,
            "capture_ships",
            sentinel.ShipsCaptureResult(rows=0, due=True, areas_ok=0, failed=[SHIPS_REGION]),
        ),
        (satno2snapshot, "capture_no2", no2.No2CaptureResult(rows=0, due=True, site_days_ok=0, failed=["2026-12-25"])),
        (satforecasts, "run_forecasts", forecasts.ForecastJobResult(recorded=0, scored=0, due=1, skipped=5)),
    ]
    for mod, fn_name, fake_result in jobs:
        monkeypatch.setattr(mod, "setup_logging", lambda: None)
        monkeypatch.setattr(mod, "init_db", lambda: None)
        monkeypatch.setattr(mod, fn_name, lambda *a, _r=fake_result, **kw: _r)
        rc = mod.main([]) if mod is satforecasts else mod.main()
        assert rc == 1, f"{mod.__name__} should exit 1 when due and wrote nothing"


def test_satbackfill_cli_dispatch(monkeypatch):
    monkeypatch.setattr(satbackfill, "setup_logging", lambda: None)
    monkeypatch.setattr(satbackfill, "init_db", lambda: None)

    calls = {}
    for source, attr, result_obj in (
        (POWER_SOURCE, "capture_weather", power.WeatherCaptureResult(rows=10, due=True, regions_ok=1)),
        (GEFS_SOURCE, "capture_gefs", gefs.GefsCaptureResult(rows=2, due=True, fridays_ok=1)),
        (SENTINEL2_SOURCE, "capture_ships", sentinel.ShipsCaptureResult(rows=3, due=True, areas_ok=1)),
        (S5P_SOURCE, "capture_no2", no2.No2CaptureResult(rows=5, due=True, site_days_ok=5)),
    ):
        mock = MagicMock(return_value=result_obj)
        monkeypatch.setattr(satbackfill, attr, mock)
        rc = satbackfill.main(["--source", source, "--from", "2026-01-01", "--to", "2026-01-31"])
        assert rc == 0
        calls[source] = mock.call_args.kwargs
        assert calls[source]["start"] == dt.date(2026, 1, 1)
        assert calls[source]["end"] == dt.date(2026, 1, 31)
        assert calls[source]["backfill"] is True

    # Confirm all expected constants remain consistent with store/rules.
    assert {GAS_WEATHER_REGION, SHIPS_REGION} and {
        GAS_GEFS_WK1_VAR,
        GAS_GEFS_WK2_VAR,
        SHIPS_VARIABLE,
        OUTAGE_NO2_VARIABLE,
    }
