"""The 2026-12-30 satellite additions: crop and gas-storage rules, confirmed outages, vol sizing."""

from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd

from tradingbot.utils.satellite import crops, eia, gas_storage, outage_confirm, rules, vhi
from tradingbot.utils.satellite.bot import SatelliteBot


def _daily(region, hot_last_year: bool):
    days = pd.date_range("2000-01-01", "2025-12-31")
    rng = np.random.default_rng(1)
    heat = 25 + rng.normal(0, 1, len(days)) + (20 if hot_last_year else 0) * (days.year == 2025)
    dry = 3 + rng.normal(0, 1, len(days)) - (2.5 if hot_last_year else 0) * (days.year == 2025)
    return {
        rules.series_key(region, "T2M_MAX"): pd.Series(heat, index=days),
        rules.series_key(region, "PRECTOTCORR"): pd.Series(dry, index=days),
        rules.series_key(region, "GWETROOT"): pd.Series(dry / 10, index=days),
    }


def test_crop_rule_trades_only_in_season_and_holds_on_a_missing_belt():
    data = {}
    for region, _ in crops.CROPS.values():
        data |= _daily(region, hot_last_year=True)
    # Signal month July: corn and soybeans are in season, wheat and sugar are not.
    assert crops.crop_weights(data, "2025-08-20") == {"CORN": 0.25, "SOYB": 0.25}
    del data[rules.series_key("soy_us", "T2M_MAX")]
    assert crops.crop_weights(data, "2025-08-20") is None


def test_gas_storage_shorts_after_more_gas_than_the_weather_explains():
    weeks = pd.date_range("2018-01-05", periods=200, freq="7D")
    rng = np.random.default_rng(2)
    change = rng.normal(0, 5, len(weeks))
    change[-1] = 60  # far more left in storage than usual
    storage = pd.Series(3000 + change.cumsum(), index=weeks)
    days = pd.date_range("2017-12-01", weeks[-1])
    temps = pd.Series(10 + rng.normal(0, 2, len(days)), index=days)
    data = {
        rules.series_key("lower48", "storage_bcf"): storage,
        rules.series_key(rules.GAS_WEATHER_REGION, rules.GAS_WEATHER_VAR): temps,
    }
    as_of = weeks[-1] + pd.Timedelta(days=7)
    assert gas_storage.gas_storage_weights(data, as_of) == {"UNG": -1.0}
    assert gas_storage.gas_storage_weights(data, as_of + pd.Timedelta(days=30)) == {}


def test_confirmed_alert_needs_the_drop_to_persist():
    days = pd.date_range("2024-01-01", "2025-06-30")
    rng = np.random.default_rng(3)
    level = pd.Series(10 + rng.normal(0, 0.5, len(days)), index=days)
    short, lasting = level.copy(), level.copy()
    short.loc["2025-03-01":"2025-03-05"] = 1.0
    lasting.loc["2025-03-01":"2025-05-15"] = 1.0

    def alerts(series, n):
        return [
            d for d in outage_confirm.confirmed_alerts(series, days=n) if date(2025, 3, 1) <= d <= date(2025, 4, 30)
        ]

    assert alerts(short, 0) and not alerts(short, 21)
    assert alerts(lasting, 21)


def test_news_veto_only_on_an_explicit_veto():
    def get(*_args, **_kwargs):
        xml = b"<rss><channel><item><title>Plant running normally</title></item></channel></rss>"
        return SimpleNamespace(content=xml, raise_for_status=lambda: None)

    assert outage_confirm.news_vetoes("Yazoo", ask=lambda *_: "VETO", http_get=get)
    assert not outage_confirm.news_vetoes("Yazoo", ask=lambda *_: "TRADE", http_get=get)

    def broken(*_args):
        raise RuntimeError("model down")

    assert not outage_confirm.news_vetoes("Yazoo", ask=broken, http_get=get)


def test_vol_sizing_only_ever_shrinks():
    days = pd.date_range("2025-01-01", periods=80)
    wild = pd.DataFrame({"close": 100 * np.cumprod(1 + np.tile([0.05, -0.05], 40))}, index=days)
    calm = pd.DataFrame({"close": 100 * np.cumprod(1 + np.tile([0.001, -0.001], 40))}, index=days)
    bot = SimpleNamespace(datas={"A": wild, "B": calm}, VOL_WINDOW=60, TARGET_VOL=0.20)
    assert SatelliteBot._vol_scale(bot, {"A": 0.95}) < 0.3
    assert SatelliteBot._vol_scale(bot, {"B": 0.95}) == 1.0


def test_source_parsers():
    assert vhi.parse_response("2025, 2, 0.405,296.6,\n2025, 3, -1.00,0,\n") == {date(2025, 1, 14): 0.405}
    report = (
        '{"current_week": "2026-12-18", "series": [{"name": "total lower 48 states", '
        '"data": [["2026-12-18", 3655], ["2026-12-11", 3756], ["2025-12-18", 3437]]}]}'
    )
    assert [(r["obs_date"], r["value"]) for r in eia.parse_report(report.encode("utf-8-sig"))] == [
        (date(2026, 12, 18), 3655.0),
        (date(2026, 12, 11), 3756.0),
    ]


def test_a_news_veto_is_remembered(sqlite_db, monkeypatch):
    answers = iter([True, False])
    monkeypatch.setattr(outage_confirm, "news_vetoes", lambda *_args, **_kwargs: next(answers))
    assert outage_confirm.vetoed("Yazoo", date(2026, 3, 1))
    assert outage_confirm.vetoed("Yazoo", date(2026, 3, 1))  # not asked again
    assert not outage_confirm.vetoed("Yazoo", date(2026, 4, 9))  # a new alert is
