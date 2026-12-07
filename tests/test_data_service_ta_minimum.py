import numpy as np
import pandas as pd
import pytest

from tradingbot.utils.data_service import DataService


@pytest.mark.parametrize("rows", [15, 21, 27, 28])
def test_short_window_never_raises(monkeypatch, rows):
    """A 1mo daily window (~21 bars) is below what the ADX indicator needs."""
    close = 100.0 + np.arange(rows, dtype=float)
    frame = pd.DataFrame({"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1e6})
    service = DataService.__new__(DataService)
    monkeypatch.setattr(service, "get_yf_data", lambda *a, **k: frame.copy(), raising=False)

    out = service.get_yf_data_with_ta("SPY", interval="1d", period="1mo")

    assert len(out) == rows
    assert ("trend_adx" in out.columns) == (rows >= 28)
