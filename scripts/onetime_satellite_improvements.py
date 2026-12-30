"""The six pre-registered satellite checks (docs/backtests/satellite-improvements-spec-2026-12.md).

    python scripts/onetime_satellite_improvements.py load           # build the local database
    python scripts/onetime_satellite_improvements.py harvest|crops|veg|gas|outage|sizing

Works on a local SQLite file, never on POSTGRES_URI. SATELLITE_DB picks the file,
SATELLITE_HISTORY_DIR the earlier satellite_observations copies. Each rule runs once.
"""

import io
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tradingbot.utils import db

DB = Path(os.environ.get("SATELLITE_DB", "satellite.db")).expanduser()
HISTORY = Path(os.environ.get("SATELLITE_HISTORY_DIR", "~/satellite-history")).expanduser()
engine = create_engine(f"sqlite:///{DB}")
db.Base.metadata.create_all(engine)
db.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

import tradingbot.utils.botclass as botclass  # noqa: E402

botclass.init_db = lambda: None

from tradingbot.utils.backtest import backtest_bot  # noqa: E402
from tradingbot.utils.satellite import crops, gas_storage, outage_confirm, rules, store  # noqa: E402

TODAY = pd.Timestamp("2026-12-30")


def history(source, region, variable):
    frame = store.observation_history(source, region, variable)
    return store.as_of_series(frame, TODAY, name=variable)


def load():
    from tradingbot.utils.satellite.eia import capture_storage
    from tradingbot.utils.satellite.power import capture_weather
    from tradingbot.utils.satellite.vhi import capture_vegetation

    con = sqlite3.connect(DB)
    columns = "source, region, variable, obs_date, value, arrival_date"
    for file in sorted(HISTORY.glob("*.db")):
        con.execute("attach database ? as old", (str(file),))
        con.execute(
            f"insert or ignore into satellite_observations ({columns}, created_at) "
            f"select {columns}, datetime('now') from old.satellite_observations"
        )
        con.commit()
        con.execute("detach database old")
    con.close()
    belts = [region for region, _ in crops.CROPS.values()]
    print(capture_weather(start=date(1981, 1, 1), end=date(2026, 12, 29), regions=belts, backfill=True))
    print(capture_vegetation(end=date(2026, 12, 29), backfill=True))
    print(capture_storage(end=date(2026, 12, 29), backfill=True))


def by_signal_month(bot, lag_days):
    """The crop signals change once a month: load the data once per signal month, not per bar."""
    load_data, cache = bot._data_as_of, {}

    def cached(as_of):
        month = crops.signal_month(as_of, lag_days)
        if month not in cache:
            cache[month] = load_data(as_of)
        return cache[month]

    bot._data_as_of = cached


def run(bot_class, monthly_lag=None, **attrs):
    bot = bot_class()
    for key, value in attrs.items():
        setattr(bot, key, value)
    if monthly_lag is not None:
        by_signal_month(bot, monthly_lag)
    res = backtest_bot(bot, save_to_db=False, save_results_to_db=False, record_trial=False, return_series=True)
    curve = pd.Series({pd.Timestamp(p["t"][:10]): p["v"] for p in res["equity_curve"]})
    return res, curve


def describe(label, res, curve):
    held = f"{len(res['trades']):4d} trades"
    print(
        f"{label:38s} {curve.index[0].date()}..{curve.index[-1].date()}  alpha {res['alpha']:+7.1%}  "
        f"t {res['alpha_t']:+5.2f}  beta {res['beta']:+5.2f}  corr {res['benchmark_corr']:+5.2f}  "
        f"maxDD {-abs(res['maxdrawdown']):6.0%}  {held}"
    )


# ---------------------------------------------------------------- harvest check


def owid(slug):
    text = requests.get(
        f"https://ourworldindata.org/grapher/{slug}.csv", headers={"User-Agent": "research-client/1.0"}, timeout=60
    ).text
    frame = pd.read_csv(io.StringIO(text))
    value = frame.columns[-1]
    return lambda country: frame[frame.Entity == country].set_index("Year")[value].astype(float).sort_index()


def anomaly(series):
    return rules.trend_anom(series, k=rules.ALMOND_TREND_K, min_past=rules.ALMOND_TREND_MIN)


def daily(region, variables=rules.SOFTS_VARS, source=rules.POWER_SOURCE):
    return {rules.series_key(region, v): history(source, region, v) for v in variables}


def season_mean(monthly, year, months, min_months=None):
    """Mean over ``months`` of the season ending in ``year`` (months after its last one belong to year - 1)."""
    periods = [pd.Period(year=year - (m > months[-1]), month=m, freq="M") for m in months]
    values = monthly.reindex(periods)
    return float(values.mean()) if values.notna().sum() >= (min_months or len(months)) else np.nan


def verdict(label, signal, outcome):
    joined = pd.concat([pd.Series(signal), outcome], axis=1, keys=["s", "o"]).dropna()
    corr = float(joined.s.corr(joined.o))
    t = corr * np.sqrt((len(joined) - 2) / (1 - corr**2))
    print(
        f"{label:28s} n={len(joined):2d}  {joined.index.min()}..{joined.index.max()}  corr {corr:+.2f}  "
        f"t {t:+.2f}  -> {'keep' if corr > 0 else 'DROP'}"
    )


def harvest():
    years = range(1982, 2027)
    coffee = owid("coffee-bean-production")
    cocoa = owid("cocoa-bean-production")
    brazil, vietnam = coffee("Brazil"), coffee("Vietnam")
    west = (cocoa("Cote d'Ivoire") + cocoa("Ghana")).dropna()

    truth = rules.load_production_truth()
    for name, fao, own in (
        ("Brazil coffee", brazil, truth.brazil_coffee),
        ("Vietnam coffee", vietnam, truth.vietnam_coffee),
        ("W-Africa cocoa", west, truth.civ_cocoa + truth.ghana_cocoa),
    ):
        both = pd.concat([fao, own], axis=1, keys=["fao", "own"]).dropna()
        same = both.fao.pct_change().corr(both.own.pct_change())
        lead = both.fao.pct_change().shift(-1).corr(both.own.pct_change())
        print(f"truth file {name}: change correlation with FAO same year {same:+.2f}, FAO next year {lead:+.2f}")

    f = rules.softs_features("coffee_brazil", daily("coffee_brazil"))
    stress = {y: season_mean(f["composite"], y, (7, 8, 9, 10, 11, 12, 1, 2, 3, 4, 5, 6)) for y in years}
    two_years = np.log(brazil / brazil.rolling(2).mean().shift()).dropna()
    verdict("Coffee Brazil", {y: -v for y, v in stress.items()}, two_years)

    f = rules.softs_features("coffee_vietnam", daily("coffee_vietnam"))
    heat = {y + 1: season_mean(f["heat (max temp)"], y, (5, 6, 7, 8, 9, 10)) for y in years}
    verdict("Coffee Vietnam", {y: -v for y, v in heat.items()}, anomaly(vietnam))

    f = rules.softs_features("cocoa_westafrica", daily("cocoa_westafrica"), roll=rules.COCOA_ROLL_MONTHS)
    rain = {y + 1: abs(float(f["dry (rain)"].get(pd.Period(f"{y}-09", "M"), np.nan))) for y in years}
    verdict("Cocoa", {y: -v for y, v in rain.items()}, anomaly(west))

    z = rules.cattle_z(daily(rules.CATTLE_REGION, (rules.CATTLE_VAR,)))
    change = z - z.shift(rules.CATTLE_CHANGE_MONTHS)
    wetter = {y: season_mean(change, y, tuple(range(1, 13))) for y in years}
    verdict("Cattle", {y: -v for y, v in wetter.items()}, anomaly(rules.load_au_slaughter_truth().sort_index()))

    almonds = rules.load_almonds_truth().sort_index()
    target = anomaly(almonds)
    early = rules.almond_features(
        daily(rules.ALMOND_REGION, rules.ALMOND_VARS), sorted({int(y) for y in almonds.index})
    )
    early = early[list(rules.ALMOND_FEATURE_COLS[2:])]  # the bot trades bloom rain and soil only
    pred = rules.walk_forward(early, target, first=rules.ALMOND_FIRST, lam=rules.ALMOND_TRADE_LAM)
    verdict("Almonds", pred, target)

    print("-- information only (new bots)")
    outcomes = {
        "CORN": anomaly(owid("maize-yields")("United States")),
        "SOYB": anomaly(owid("soybean-yields")("United States")),
        "WEAT": anomaly(owid("wheat-yields")("United States")),
        "CANE": anomaly(owid("sugar-cane-yields")("Brazil")),
    }
    for ticker, (region, months) in crops.CROPS.items():
        for label, stress_of, data in (
            ("weather", crops.weather_stress, daily(region)),
            ("greenness", crops.veg_stress, daily(region, (crops.VEG_VARIABLE,), crops.VEG_SOURCE)),
        ):
            monthly = stress_of(region, data, TODAY)
            signal = {y: -season_mean(monthly, y, months) for y in years}
            verdict(f"{ticker} {label}", signal, outcomes[ticker])


# ---------------------------------------------------------------- crop bots


def closes(ticker):
    import yfinance as yf

    s = yf.Ticker(ticker).history(period="max", auto_adjust=True)["Close"].dropna()
    s.index = s.index.tz_localize(None).normalize()
    return s[~s.index.duplicated(keep="last")]


def simple_alpha(stress_tables, prices, qqq, lag_days, constant=False):
    """Daily simulator for the controls: quarter book per crop, 5 bps a turn, no vol sizing."""
    calendar = qqq.index[qqq.index >= "2011-10-01"]
    months = pd.Series([crops.signal_month(d, lag_days) for d in calendar], index=calendar)
    total = pd.Series(0.0, index=calendar)
    for ticker, (_region, season) in crops.CROPS.items():
        value = months.map(stress_tables[ticker])
        side = np.sign(value).where(value.abs() > rules.SOFTS_BAND, 0.0).fillna(0.0)
        if constant:
            side = pd.Series(1.0, index=calendar)
        side = side.where(months.map(lambda m, s=season: m.month in s), 0.0) * crops.CROP_WEIGHT * 0.95
        held = side.shift(1).fillna(0.0)
        returns = prices[ticker].reindex(calendar).pct_change(fill_method=None).fillna(0.0)
        total += held * returns - 0.0005 * held.diff().abs().fillna(0.0) - 0.03 / 252 * (-held).clip(lower=0.0)
    market = qqq.reindex(calendar).pct_change().fillna(0.0)
    beta = total.cov(market) / market.var()
    resid = total - beta * market
    return float(resid.mean() * 252), float(resid.mean() / resid.std() * np.sqrt(len(resid)))


def controls(stress_of, data_of, lag_days, shuffles=200):
    prices = {t: closes(t) for t in crops.CROPS}
    qqq = closes("QQQ")
    tables = {t: stress_of(region, data_of(region), TODAY) for t, (region, _) in crops.CROPS.items()}
    real = simple_alpha(tables, prices, qqq, lag_days)
    calendar_only = simple_alpha(tables, prices, qqq, lag_days, constant=True)
    years = sorted({p.year for table in tables.values() for p in table.dropna().index})
    rng = np.random.default_rng(7)
    fake = []
    for _ in range(shuffles):
        swap = dict(zip(years, rng.permutation(years), strict=True))  # the same year order for every crop
        shuffled = {}
        for ticker, table in tables.items():
            shuffled[ticker] = pd.Series(
                {
                    p: table.get(pd.Period(year=swap[p.year], month=p.month, freq="M"), np.nan)
                    for p in table.dropna().index
                }
            )
        fake.append(simple_alpha(shuffled, prices, qqq, lag_days)[1])
    share = float(np.mean(np.array(fake) >= real[1]))
    print(f"  simple simulator: rule alpha {real[0]:+.1%} t {real[1]:+.2f}")
    print(f"  long every in-season month: alpha {calendar_only[0]:+.1%} t {calendar_only[1]:+.2f}")
    print(f"  shuffled years at least as good: {share:.0%} of {shuffles}")


def crop_bot():
    from tradingbot.sat_cropbot import SatCropBot

    res, curve = run(SatCropBot, monthly_lag=rules.SOFTS_LAG_DAYS)
    describe("SatCropBot", res, curve)
    controls(crops.weather_stress, daily, rules.SOFTS_LAG_DAYS)


def veg_bot():
    from tradingbot.sat_vegbot import SatVegBot

    res, curve = run(SatVegBot, monthly_lag=crops.VEG_LAG_DAYS)
    describe("SatVegBot (14-day delay)", res, curve)
    res, curve = run(
        SatVegBot, monthly_lag=56, compute_weights=lambda data, as_of: crops.veg_weights(data, as_of, lag_days=56)
    )
    describe("SatVegBot (56-day delay)", res, curve)

    def data_of(region):
        return daily(region, (crops.VEG_VARIABLE,), crops.VEG_SOURCE)

    controls(crops.veg_stress, data_of, crops.VEG_LAG_DAYS)
    for region, _ in crops.CROPS.values():
        yearly = history(crops.VEG_SOURCE, region, crops.VEG_VARIABLE).groupby(lambda d: d.year).mean()
        print(f"  {region} yearly mean greenness, largest step: {yearly.diff().abs().max():.3f} of {yearly.mean():.3f}")


# ---------------------------------------------------------------- gas, outages, sizing


def gas():
    from tradingbot.sat_gasstoragebot import SatGasStorageBot

    res, curve = run(SatGasStorageBot)
    describe("SatGasStorageBot", res, curve)
    qqq = closes("QQQ")
    for label, part in (("  to 2019", curve[:"2019-12-31"]), ("  from 2020", curve["2020-01-01":])):
        both = pd.concat([part, qqq], axis=1, join="inner").pct_change().dropna()
        both.columns = ["b", "q"]
        resid = both.b - both.b.cov(both.q) / both.q.var() * both.q
        print(f"{label}: alpha {resid.mean() * 252:+.1%} t {resid.mean() / resid.std() * np.sqrt(len(resid)):+.2f}")
    data = {rules.series_key(r, v): history(s, r, v) for s, r, v in gas_storage.SERIES}
    storage = data[rules.series_key(gas_storage.EIA_REGION, gas_storage.EIA_VARIABLE)]
    temps = data[rules.series_key(rules.GAS_WEATHER_REGION, rules.GAS_WEATHER_VAR)]
    table = gas_storage.weekly_table(storage, temps)
    x = np.column_stack([np.ones(len(table)), table[["hdd", "cdd", "sin", "cos"]]])
    coef = np.linalg.lstsq(x, table["change"], rcond=None)[0]
    print(
        f"  weather model explains {1 - np.var(table['change'] - x @ coef) / np.var(table['change']):.0%} of the weekly change"
    )


def outage():
    sys.path.insert(0, str(Path(__file__).parent / "onetime_satellite_outages"))
    from common import EVENTS

    series = {site: history(rules.S5P_SOURCE, site, rules.OUTAGE_NO2_VARIABLE) for site in rules.OUTAGE_SITES}
    plant_years = sum((s.index.max() - s.index.min()).days / 365.25 - 1 for s in series.values() if len(s))
    rows = {}
    for days in (0, 7, 14, 21):
        alerts, matching, caught = 0, 0, []
        for site, s in series.items():
            found = outage_confirm.confirmed_alerts(s, days=days)
            alerts += len(found)
            if site in EVENTS:
                start = date.fromisoformat(EVENTS[site][0])
                hits = [d for d in found if -7 <= (d - start).days <= 45]
                matching += len(hits)
                if hits:
                    caught.append(site)
        rows[days] = (len(caught), matching / alerts if alerts else 0.0)
        print(
            f"N={days:2d}: {alerts:3d} alerts, {alerts / plant_years:.1f} per plant-year, "
            f"caught {len(caught)}/{len(EVENTS)} {caught}, share of alerts on an event {matching / max(alerts, 1):.0%}"
        )
    eligible = [n for n, (caught, _) in rows.items() if caught >= rows[0][0] / 2]
    best = max(eligible, key=lambda n: (rows[n][1], -n))
    print(f"rule picks N={best} (module has CONFIRM_DAYS={outage_confirm.CONFIRM_DAYS})")
    from tradingbot.sat_outageconfirmbot import SatOutageConfirmedBot

    res, curve = run(SatOutageConfirmedBot)
    describe("SatOutageConfirmedBot (no news veto)", res, curve)


def sizing():
    from tradingbot.sat_almondbot import SatAlmondBot
    from tradingbot.sat_cattlebot import SatCattleBot
    from tradingbot.sat_cocoabot import SatCocoaBot
    from tradingbot.sat_coffeebrazilbot import SatCoffeeBrazilBot
    from tradingbot.sat_coffeevietnambot import SatCoffeeVietnamBot
    from tradingbot.sat_gasbot import SatGasBot
    from tradingbot.sat_outagebot import SatOutageBot
    from tradingbot.sat_shipsbot import SatShipsBot

    for cls in (
        SatCoffeeBrazilBot,
        SatShipsBot,
        SatGasBot,
        SatAlmondBot,
        SatCattleBot,
        SatCocoaBot,
        SatCoffeeVietnamBot,
        SatOutageBot,
    ):
        describe(f"{cls.BOT_NAME} full size", *run(cls, TARGET_VOL=10.0))
        describe(f"{cls.BOT_NAME} vol-sized", *run(cls))


if __name__ == "__main__":
    commands = {
        "load": load,
        "harvest": harvest,
        "crops": crop_bot,
        "veg": veg_bot,
        "gas": gas,
        "outage": outage,
        "sizing": sizing,
    }
    commands[sys.argv[1]]()
