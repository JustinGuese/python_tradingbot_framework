"""Tests for AUD-to-USD conversion across DataService and portfolio_utils."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tradingbot.utils import data_service as ds_mod
from tradingbot.utils.data_service import DataService
from tradingbot.utils.db import Base, HistoricData
from tradingbot.utils.portfolio_utils import calculate_portfolio_worth
from tradingbot.utils.satellite.fx import AUD_SYMBOLS, FX_SYMBOL, MissingFXError


def _bar_df(symbol: str, dates: list[str], closes: list[float], volume: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": [symbol] * len(dates),
            "timestamp": pd.to_datetime(dates, utc=True),
            "open": [c - 0.5 for c in closes],
            "high": [c + 1.0 for c in closes],
            "low": [c - 1.0 for c in closes],
            "close": closes,
            "volume": [volume] * len(dates),
        }
    )


@pytest.fixture
def fx_env(monkeypatch):
    """In-memory SQLite DB with fresh price cache and no network calls."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    @contextmanager
    def _session():
        session = Session()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    monkeypatch.setattr("tradingbot.utils.data_service.get_db_session", _session)
    monkeypatch.setattr("tradingbot.utils.historic_repository.get_db_session", _session)
    ds_mod._price_cache.clear()

    def _insert(symbol: str, interval: str, ts: datetime, close: float) -> None:
        with _session() as s:
            s.add(
                HistoricData(
                    symbol=symbol,
                    interval=interval,
                    timestamp=ts,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=100.0,
                )
            )

    yield SimpleNamespace(session=_session, insert=_insert, service=DataService())
    ds_mod._price_cache.clear()


def test_aud_symbols_constant():
    assert AUD_SYMBOLS == {"ELD.AX", "AAC.AX", "SHV.AX"}


def test_get_yf_data_converts_once_keeps_cache_aud_and_drops_pre_fx_bars(fx_env, monkeypatch):
    svc = fx_env.service
    now_date = pd.Timestamp.now(tz="UTC").normalize()
    d0 = (now_date - pd.Timedelta(days=2)).strftime("%Y-%m-%d")
    d1 = (now_date - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    d2 = now_date.strftime("%Y-%m-%d")

    fx_df = _bar_df(FX_SYMBOL, [d1, d2], [0.60, 0.70])
    eld_df = _bar_df("ELD.AX", [d0, d1, d2], [10.0, 20.0, 30.0], volume=500.0)
    fx_calls: list[dict] = []

    monkeypatch.setattr(svc, "get_data_from_db", lambda symbol, interval="1d", start_date=None, end_date=None: (
        fx_df.copy() if symbol == FX_SYMBOL else eld_df.copy()
    ))
    real_get_yf = svc.get_yf_data

    def spy_get_yf(symbol, interval="1m", period="1d", save_to_db=False, use_cache=True):
        if symbol == FX_SYMBOL:
            fx_calls.append({"symbol": symbol, "interval": interval, "period": period, "use_cache": use_cache})
        return real_get_yf(symbol, interval=interval, period=period, save_to_db=save_to_db, use_cache=use_cache)

    monkeypatch.setattr(svc, "get_yf_data", spy_get_yf)

    # First call populates self.data in AUD and returns USD with pre-FX bar (d0) dropped
    out1 = svc.get_yf_data("ELD.AX", interval="1d", period="5d", use_cache=True)
    # Second call hits self.data cache (still AUD) and converts exactly once
    out2 = svc.get_yf_data("ELD.AX", interval="1d", period="5d", use_cache=True)

    assert len(out1) == 2
    assert out1["close"].tolist() == pytest.approx([20.0 * 0.60, 30.0 * 0.70])
    assert out1["open"].tolist() == pytest.approx([19.5 * 0.60, 29.5 * 0.70])
    assert out1["volume"].tolist() == [500.0, 500.0]
    assert out2["close"].tolist() == pytest.approx([20.0 * 0.60, 30.0 * 0.70])
    # self.data stays in raw AUD (including d0)
    assert svc.data is not None
    assert svc.data["close"].tolist() == [10.0, 20.0, 30.0]
    # Every FX fetch uses use_cache=False
    assert len(fx_calls) == 2
    assert all(c["use_cache"] is False for c in fx_calls)


def test_get_yf_data_multiple_mixed_symbols_converts_only_aud_once(fx_env, monkeypatch):
    svc = fx_env.service
    now_date = pd.Timestamp.now(tz="UTC").normalize()
    d0 = (now_date - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    d1 = now_date.strftime("%Y-%m-%d")

    raw = {
        "SPY": _bar_df("SPY", [d0, d1], [400.0, 410.0]),
        "ELD.AX": _bar_df("ELD.AX", [d0, d1], [10.0, 20.0]),
        "AAC.AX": _bar_df("AAC.AX", [d1], [5.0]),
        FX_SYMBOL: _bar_df(FX_SYMBOL, [d1], [0.65]),
    }
    fx_calls: list[bool] = []

    monkeypatch.setattr(svc, "get_data_from_db", lambda symbol, **kw: raw[symbol].copy())
    real_get_yf = svc.get_yf_data

    def spy_get_yf(symbol, interval="1m", period="1d", save_to_db=False, use_cache=True):
        if symbol == FX_SYMBOL:
            fx_calls.append(use_cache)
        return real_get_yf(symbol, interval=interval, period=period, save_to_db=save_to_db, use_cache=use_cache)

    monkeypatch.setattr(svc, "get_yf_data", spy_get_yf)

    out = svc.get_yf_data_multiple(["SPY", "ELD.AX", "AAC.AX"], interval="1d", period="5d", save_to_db=False)

    # SPY untouched including d0
    spy = out[out["symbol"] == "SPY"]
    assert spy["close"].tolist() == [400.0, 410.0]
    # ELD.AX drops pre-FX bar d0 and converts d1 once
    eld = out[out["symbol"] == "ELD.AX"]
    assert eld["close"].tolist() == pytest.approx([20.0 * 0.65])
    # AAC.AX converts once
    aac = out[out["symbol"] == "AAC.AX"]
    assert aac["close"].tolist() == pytest.approx([5.0 * 0.65])
    # FX fetched once with use_cache=False
    assert fx_calls == [False]

    # Non-AUD batch never fetches FX
    out_non_aud = svc.get_yf_data_multiple(["SPY"], interval="1d", period="5d", save_to_db=False)
    assert out_non_aud["close"].tolist() == [400.0, 410.0]
    assert fx_calls == [False]


def test_latest_price_ignores_cached_data_caches_usd_and_stores_db_aud(fx_env, monkeypatch):
    svc = fx_env.service
    now = pd.Timestamp.now(tz="UTC")
    fx_df = _bar_df(FX_SYMBOL, [now.strftime("%Y-%m-%d")], [0.65])
    fx_calls: list[bool] = []

    def fake_get_yf(symbol, interval="1d", period="5d", save_to_db=False, use_cache=True):
        assert symbol == FX_SYMBOL
        fx_calls.append(use_cache)
        return fx_df.copy()

    monkeypatch.setattr(svc, "get_yf_data", fake_get_yf)

    # Mock yf.Ticker so fallback returns raw AUD 20.0
    yf_hist = pd.DataFrame(
        {"Open": [20.0], "High": [20.0], "Low": [20.0], "Close": [20.0], "Volume": [100.0]},
        index=pd.DatetimeIndex([now]),
    )
    fake_ticker = MagicMock()
    fake_ticker.history.return_value = yf_hist
    monkeypatch.setattr("tradingbot.utils.data_service.yf.Ticker", lambda sym: fake_ticker)

    # Caller passes an already-USD cached_data frame (wrong value 999.0); AUD must ignore it
    cached_usd = _bar_df("SHV.AX", [now.strftime("%Y-%m-%d")], [999.0])
    p1 = svc.get_latest_price("SHV.AX", cached_data=cached_usd)
    p2 = svc.get_latest_price("SHV.AX", cached_data=cached_usd)

    assert p1 == pytest.approx(20.0 * 0.65)
    assert p2 == pytest.approx(20.0 * 0.65)
    # _price_cache holds USD and prevents a second FX fetch
    assert ds_mod._price_cache["SHV.AX"] == pytest.approx(20.0 * 0.65)
    assert fx_calls == [False]
    # historic_data stays in AUD
    with fx_env.session() as s:
        row = s.query(HistoricData).filter_by(symbol="SHV.AX").one()
        assert row.close == pytest.approx(20.0)


def test_latest_prices_batch_converts_once_and_skips_fx_for_non_aud(fx_env, monkeypatch):
    svc = fx_env.service
    now = datetime.now(timezone.utc)
    fx_env.insert("SPY", "1m", now, 500.0)
    fx_env.insert("ELD.AX", "1m", now, 10.0)
    fx_env.insert("AAC.AX", "1m", now, 4.0)

    fx_df = _bar_df(FX_SYMBOL, [now.strftime("%Y-%m-%d")], [0.60])
    fx_calls: list[bool] = []

    def fake_get_yf(symbol, interval="1d", period="5d", save_to_db=False, use_cache=True):
        assert symbol == FX_SYMBOL
        fx_calls.append(use_cache)
        return fx_df.copy()

    monkeypatch.setattr(svc, "get_yf_data", fake_get_yf)

    # Non-AUD batch does not fetch FX
    non_aud = svc.get_latest_prices_batch(["SPY"])
    assert non_aud == {"SPY": 500.0}
    assert fx_calls == []

    # Mixed batch fetches FX once and converts only AUD symbols once
    mixed = svc.get_latest_prices_batch(["SPY", "ELD.AX", "AAC.AX"])
    assert mixed["SPY"] == 500.0
    assert mixed["ELD.AX"] == pytest.approx(6.0)
    assert mixed["AAC.AX"] == pytest.approx(2.4)
    assert ds_mod._price_cache["ELD.AX"] == pytest.approx(6.0)
    assert fx_calls == [False]


def test_portfolio_utils_dated_path_converts_aud_once(fx_env, monkeypatch):
    svc = fx_env.service
    fx_env.insert("SPY", "1d", datetime(2026, 6, 1, tzinfo=timezone.utc), 400.0)
    fx_env.insert("ELD.AX", "1d", datetime(2026, 6, 1, tzinfo=timezone.utc), 10.0)

    fx_df = _bar_df(FX_SYMBOL, ["2026-06-01"], [0.65])
    fx_calls: list[bool] = []

    def fake_get_yf(symbol, interval="1d", period="max", save_to_db=False, use_cache=True):
        assert symbol == FX_SYMBOL
        fx_calls.append(use_cache)
        return fx_df.copy()

    monkeypatch.setattr(svc, "get_yf_data", fake_get_yf)

    bot = SimpleNamespace(portfolio={"USD": 100.0, "SPY": 2.0, "ELD.AX": 10.0})
    worth = calculate_portfolio_worth(bot, svc, date=datetime(2026, 6, 2, tzinfo=timezone.utc))
    assert worth == pytest.approx(100.0 + 2.0 * 400.0 + 10.0 * 10.0 * 0.65)
    assert fx_calls == [False]

    # Non-AUD portfolio never fetches FX
    non_aud_bot = SimpleNamespace(portfolio={"USD": 50.0, "SPY": 1.0})
    assert calculate_portfolio_worth(non_aud_bot, svc, date=datetime(2026, 6, 2, tzinfo=timezone.utc)) == pytest.approx(
        450.0
    )
    assert fx_calls == [False]


def test_missing_fx_raises_across_paths(fx_env, monkeypatch):
    svc = fx_env.service
    now = datetime.now(timezone.utc)
    fx_env.insert("ELD.AX", "1m", now, 10.0)
    fx_env.insert("ELD.AX", "1d", datetime(2026, 6, 1, tzinfo=timezone.utc), 10.0)

    def missing_fx(symbol, **kw):
        assert symbol == FX_SYMBOL
        return pd.DataFrame()

    monkeypatch.setattr(svc, "get_yf_data", missing_fx)

    with pytest.raises(MissingFXError):
        svc.get_latest_price("ELD.AX")

    with pytest.raises(MissingFXError):
        svc.get_latest_prices_batch(["ELD.AX"])

    bot = SimpleNamespace(portfolio={"USD": 0.0, "ELD.AX": 10.0})
    with pytest.raises(MissingFXError):
        calculate_portfolio_worth(bot, svc, date=datetime(2026, 6, 2, tzinfo=timezone.utc))
