"""Focused tests for the eight satellite targetWeights bots and shared base."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from tradingbot.sat_almondbot import SatAlmondBot
from tradingbot.sat_cattlebot import SatCattleBot
from tradingbot.sat_cocoabot import SatCocoaBot
from tradingbot.sat_coffeebrazilbot import SatCoffeeBrazilBot
from tradingbot.sat_coffeevietnambot import SatCoffeeVietnamBot
from tradingbot.sat_gasbot import SatGasBot
from tradingbot.sat_outagebot import SatOutageBot
from tradingbot.sat_shipsbot import SatShipsBot
from tradingbot.utils.satellite import rules, store
from tradingbot.utils.satellite.bot import SatelliteBot, bar_date

EXPECTED_BOTS = [
    (SatCoffeeBrazilBot, "SatCoffeeBrazilBot", ("COFF.L",), "coffee_brazil"),
    (SatCoffeeVietnamBot, "SatCoffeeVietnamBot", ("COFF.L",), "coffee_vietnam"),
    (SatCocoaBot, "SatCocoaBot", ("COCO.L",), "cocoa_westafrica"),
    (SatCattleBot, "SatCattleBot", ("ELD.AX", "AAC.AX"), "cattle"),
    (SatAlmondBot, "SatAlmondBot", ("SHV.AX", "JBSS"), "almond"),
    (SatGasBot, "SatGasBot", ("UNG",), "gas"),
    (SatShipsBot, "SatShipsBot", ("MATX",), "ships"),
    (SatOutageBot, "SatOutageBot", ("CF", "NTR"), "outage"),
]


@pytest.fixture
def patched_init_db(sqlite_db, monkeypatch):
    monkeypatch.setattr("tradingbot.utils.botclass.init_db", lambda: None)


def _live_rows(tickers: tuple[str, ...], ts: str) -> dict[str, pd.Series]:
    return {t: pd.Series({"timestamp": pd.Timestamp(ts, tz="UTC"), "close": 100.0}, name=0) for t in tickers}


def _backtest_rows(tickers: tuple[str, ...], ts: str) -> dict[str, pd.Series]:
    return {t: pd.Series({"close": 100.0}, name=pd.Timestamp(ts, tz="UTC")) for t in tickers}


def test_all_eight_bots_configuration_and_empty_db_returns_none(patched_init_db):
    for cls, name, universe, rule_key in EXPECTED_BOTS:
        bot = cls()
        assert bot.bot_name == name
        assert tuple(bot.tickers) == universe
        assert tuple(bot.tradeable_tickers) == universe
        assert universe == bot.SHORTABLE
        assert bot.BACKTEST_PERIOD == "max"
        assert bot.ALLOW_SHORT is True
        assert bot.MAX_GROSS == 1.0
        assert bot.LIVE_NEEDS_TA is False
        assert rule_key == bot.RULE_KEY
        assert bot.backtest_type == "target_weights"

        assert bot.targetWeights(_live_rows(universe, "2026-06-15")) is None
        assert bot.targetWeights(_backtest_rows(universe, "2026-06-15")) is None


def test_bar_date_supports_live_timestamp_and_backtest_name():
    live_row = pd.Series({"timestamp": pd.Timestamp("2026-06-15 21:00", tz="UTC"), "close": 50.0}, name=42)
    bt_row = pd.Series({"close": 50.0}, name=pd.Timestamp("2026-06-15 00:00", tz="UTC"))
    assert bar_date(live_row) == pd.Timestamp("2026-06-15")
    assert bar_date(bt_row) == pd.Timestamp("2026-06-15")

    bad_row = pd.Series({"close": 50.0}, name=7)
    with pytest.raises(ValueError, match=r"integer row\.name"):
        bar_date(bad_row)


def test_observations_loaded_once_and_point_in_time_sliced(patched_init_db, monkeypatch):
    # Populate LA ship counts for May 2026: 3 clear images arriving on 2026-06-03.
    # Base 2019 mean=31.5, std~8.49 => 60 ships gives z > 1 -> MATX: 1.0.
    rows = [
        {
            "region": rules.SHIPS_REGION,
            "variable": rules.SHIPS_VARIABLE,
            "obs_date": d,
            "value": 60.0,
            "arrival_date": date(2026, 6, 3),
        }
        for d in (date(2026, 5, 5), date(2026, 5, 15), date(2026, 5, 25))
    ]
    assert store.add_observations(rules.SENTINEL2_SOURCE, rows) == 3

    calls = 0
    real_load = store.observation_history

    def counting_load(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(store, "observation_history", counting_load)

    bot = SatShipsBot()
    # Before arrival_date -> data invisible -> None (hold)
    assert bot.targetWeights(_backtest_rows(("MATX",), "2026-06-02")) is None
    # On/after arrival_date (live row format) -> MATX 1.0
    assert bot.targetWeights(_live_rows(("MATX",), "2026-06-03")) == pytest.approx({"MATX": 0.95})
    # Subsequent bar reuses cached history (no extra DB query)
    assert bot.targetWeights(_backtest_rows(("MATX",), "2026-06-04")) == pytest.approx({"MATX": 0.95})
    assert calls == len(rules.RULE_SERIES["ships"])


def test_weights_within_universe_and_gross_capped(patched_init_db):
    class _DummySatBot(SatelliteBot):
        BOT_NAME = "DummySatBot"
        UNIVERSE = ("CF", "NTR")
        SHORTABLE = ("CF", "NTR")
        RULE_KEY = "outage"

        def compute_weights(self, data, as_of):
            return {"CF": 0.9, "NTR": -0.9, "SPY": 0.5}

    bot = _DummySatBot(histories={})
    w = bot.targetWeights(_live_rows(("CF", "NTR"), "2026-06-15"))
    assert w is not None
    assert set(w).issubset({"CF", "NTR"})
    assert sum(abs(v) for v in w.values()) == pytest.approx(0.95)
    assert w == pytest.approx({"CF": 0.475, "NTR": -0.475})


def test_outage_bot_stale_vs_flat_vs_active(patched_init_db):
    start = date(2025, 1, 1)
    obs_rows = []
    # 400 days of healthy NO2 readings at Mesaieed, then a sharp drop near the end
    # so the alert fires inside the 10-NYSE-session hold window at last_obs + 2d.
    for i in range(400):
        obs_date = start + timedelta(days=i)
        val = 10.0 if i < 392 else 0.1
        obs_rows.append(
            {
                "region": "Mesaieed",
                "variable": rules.OUTAGE_NO2_VARIABLE,
                "obs_date": obs_date,
                "value": val,
                "arrival_date": obs_date + timedelta(days=1),
            }
        )
    store.add_observations(rules.S5P_SOURCE, obs_rows)
    last_obs = start + timedelta(days=399)

    bot = SatOutageBot()
    # Active alert inside 10-session hold window: rival outage -> CF 0.5, NTR 0.5.
    w_active = bot.targetWeights(_backtest_rows(("CF", "NTR"), (last_obs + timedelta(days=2)).isoformat()))
    assert w_active == pytest.approx({"CF": 0.475, "NTR": 0.475})
    assert sum(abs(v) for v in w_active.values()) <= 1.0

    # Fresh data before drop -> flat {}
    w_flat = bot.targetWeights(_backtest_rows(("CF", "NTR"), (start + timedelta(days=300)).isoformat()))
    assert w_flat == {}

    # Stale feed after the hold window -> flat, so no position outlives its 10 sessions.
    w_stale = bot.targetWeights(_backtest_rows(("CF", "NTR"), (last_obs + timedelta(days=20)).isoformat()))
    assert w_stale == {}
