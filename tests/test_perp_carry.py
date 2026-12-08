"""The carry simulator's money paths, and the paper bot's write to its row."""

from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest

from tradingbot.utils.db import Bot as BotRow
from tradingbot.utils.perp_carry import CarryRules, simulate

COIN = "xyz:NVDA"
FREE = {"perp_fee": 0.0, "stock_fee": 0.0, "slippage": 0.0}
ALWAYS = {"entry_apr": -1e9, "exit_apr": -1e9, "window_hours": 24, "max_positions": 1, "min_daily_volume_usd": 0}


def market(rate=0.0, start="2026-05-01", days=20, highs=None, end=None):
    """Flat $100 perp with zero premium, hourly funding and 4h bars."""
    end = end or pd.Timestamp(start) + timedelta(days=days)
    hours = pd.date_range(start, end, freq="h")
    funding = pd.DataFrame({"funding_rate": rate, "premium": 0.0}, index=hours)
    bars = pd.date_range(start, end, freq="4h")
    candles = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6}, index=bars)
    for ts, high in (highs or {}).items():
        candles.loc[pd.Timestamp(ts), "high"] = high
    return {COIN: funding}, {COIN: candles}


def run(funding, candles, rules, first=date(2026, 5, 4), last=date(2026, 5, 6), rf=0.0):
    yields = pd.Series([rf], index=[pd.Timestamp("2026-01-01")])
    return simulate(funding, candles, {COIN: 10}, {}, yields, rules, first, last, close_at_end=False)


@pytest.mark.parametrize("rate", [1e-5, -1e-5])
def test_short_receives_positive_funding(rate):
    result = run(*market(rate), CarryRules(**ALWAYS, **FREE))
    # $10,000 slot at 3x -> $7,500 notional, held Monday 16:00 to Wednesday 16:00.
    assert result.daily["funding"].sum() == pytest.approx(48 * rate * 7500, rel=1e-3)
    assert result.daily["nav"].iloc[-1] == pytest.approx(10_000 + 48 * rate * 7500, abs=0.01)


def test_weekend_high_liquidates_the_short_even_when_the_close_is_calm():
    funding, candles = market(highs={"2026-05-09 08:00": 140.0})
    result = run(funding, candles, CarryRules(**ALWAYS, **FREE), first=date(2026, 5, 8), last=date(2026, 5, 11))
    assert [(c, when.date()) for c, when, _ in result.liquidations] == [(COIN, date(2026, 5, 9))]
    assert result.daily["nav"].iloc[-1] == pytest.approx(7_500, abs=0.01)  # the margin is gone


def test_excess_return_is_costs_and_tbills_and_idle_cash_is_neutral():
    funding, candles = market(0.0)
    held = run(funding, candles, CarryRules(**ALWAYS), rf=0.0365)  # 0.01% a day
    fees = held.daily["fees"].sum()
    assert fees > 0
    assert held.daily["excess_nav"].iloc[-1] == pytest.approx((10_000 - fees) * (1 - 1e-4) ** 2, abs=0.01)

    idle = run(funding, candles, CarryRules(**{**ALWAYS, "entry_apr": 1e9}), rf=0.0365)
    assert idle.daily["excess_nav"].iloc[-1] == pytest.approx(10_000)
    assert idle.daily["nav"].iloc[-1] > 10_000  # the money still earns T-bills


def test_later_funding_cannot_change_an_earlier_decision():
    funding, candles = market(0.0)
    rules = CarryRules(**{**ALWAYS, "entry_apr": 0.05})
    changed = {COIN: funding[COIN].copy()}
    changed[COIN].loc["2026-05-05 16:00":, "funding_rate"] = 1e-4
    flat, spiked = run(funding, candles, rules), run(changed, candles, rules)
    pd.testing.assert_frame_equal(flat.daily.iloc[:2], spiked.daily.iloc[:2])
    assert spiked.daily["n_positions"].tolist() == [0, 0, 1]


def test_paper_bot_persists_its_nav_and_does_not_compound_on_rerun(sqlite_db, db_session, monkeypatch):
    from tradingbot import perpcarrypaperbot
    from tradingbot.utils import perp_data

    now = datetime.now(UTC).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    funding, candles = market(2e-5, start=now.date() - timedelta(days=30), end=now)
    monkeypatch.setattr("tradingbot.utils.botclass.init_db", lambda: None)
    monkeypatch.setattr(perp_data, "PERP_EQUITY_UNIVERSE", {COIN: "NVDA"})
    monkeypatch.setattr(perpcarrypaperbot, "PAPER_START", now.date() - timedelta(days=10))
    monkeypatch.setattr(perp_data, "load_funding", lambda *a: funding)
    monkeypatch.setattr(perp_data, "load_candles", lambda *a: {c: f.copy() for c, f in candles.items()})
    monkeypatch.setattr(perp_data, "stock_events", lambda coins, s: ({}, {c: pd.Series(dtype=float) for c in coins}))
    monkeypatch.setattr(perp_data, "fetch_max_leverage", lambda: {COIN: 10})
    monkeypatch.setattr(perp_data, "tbill_yield", lambda s: pd.Series([0.04], index=[pd.Timestamp("2020-01-01")]))

    def stored() -> float:
        db_session.expire_all()
        return db_session.query(BotRow).filter_by(name="PerpCarryPaperBot").one().portfolio["USD"]

    bot = perpcarrypaperbot.PerpCarryPaperBot()
    bot.makeOneIteration()
    first = stored()
    bot.makeOneIteration()
    assert first != 10_000
    assert stored() == pytest.approx(first)

    # A coin still missing its backfill stops the run instead of recording a partial book.
    monkeypatch.setattr(perp_data, "PERP_EQUITY_UNIVERSE", {COIN: "NVDA", "xyz:AMD": "AMD"})
    with pytest.raises(RuntimeError, match="1/2 perps"):
        bot.makeOneIteration()


def test_capture_stores_resumes_and_loads_back(sqlite_db, monkeypatch):
    from tradingbot.utils import perp_data

    hour_ms = 3_600_000
    first = 1_700_000_000_000 // hour_ms * hour_ms

    def fake_post(body):
        if body["type"] == "fundingHistory":
            times = [first + i * hour_ms for i in range(3)]
            return [{"time": t, "fundingRate": "0.00001", "premium": "0.0"} for t in times if t >= body["startTime"]]
        t = max(first, body["req"]["startTime"])
        return [{"t": t, "T": t + hour_ms, "o": "1", "h": "2", "l": "1", "c": "1", "v": "9"}]

    monkeypatch.setattr(perp_data, "_post", fake_post)
    monkeypatch.setattr(perp_data, "get_db_session", sqlite_db)
    for _ in range(2):  # the second run resumes from what the first one stored
        assert perp_data.capture([COIN]) == ([COIN], [], [])

    since = datetime(2020, 1, 1)
    assert len(perp_data.load_funding([COIN], since)[COIN]) == 3
    assert len(perp_data.load_candles([COIN], since)[COIN]) == 1
    assert list(perp_data.latest_funding_ts()) == [COIN]
