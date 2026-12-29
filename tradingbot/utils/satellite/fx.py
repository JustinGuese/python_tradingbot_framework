"""AUD-to-USD conversion helpers for ASX symbols held by satellite bots.

Only the symbols listed in ``AUD_SYMBOLS`` are converted. ``historic_data`` and
``DataService.data`` remain in AUD; conversion happens on the way out of
``DataService`` read methods and the dated path in ``portfolio_utils``.
"""

from __future__ import annotations

import pandas as pd

from ..helpers import ensure_utc_series

AUD_SYMBOLS: frozenset[str] = frozenset({"ELD.AX", "AAC.AX", "SHV.AX"})
FX_SYMBOL = "AUDUSD=X"
PRICE_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close")


class MissingFXError(ValueError):
    """Raised when required AUDUSD=X FX data is missing or unusable."""


def is_aud_symbol(symbol: str) -> bool:
    """Return True if ``symbol`` is quoted in AUD and must be converted to USD."""
    return symbol in AUD_SYMBOLS


def _prepare_fx_frame(fx: pd.DataFrame | None) -> pd.DataFrame:
    """Normalize an FX DataFrame to sorted, deduplicated UTC timestamp + positive rate."""
    if fx is None or fx.empty:
        raise MissingFXError(f"Missing FX data for {FX_SYMBOL}")
    if "timestamp" not in fx.columns or "close" not in fx.columns:
        raise MissingFXError(f"FX data for {FX_SYMBOL} missing required columns")

    out = pd.DataFrame(
        {
            "_fx_ts": ensure_utc_series(pd.to_datetime(fx["timestamp"])),
            "_fx_rate": pd.to_numeric(fx["close"], errors="coerce"),
        }
    )
    out = out.dropna(subset=["_fx_ts", "_fx_rate"])
    out = out[out["_fx_rate"] > 0]
    out = out.sort_values("_fx_ts").drop_duplicates(subset=["_fx_ts"], keep="last").reset_index(drop=True)
    if out.empty:
        raise MissingFXError(f"Missing valid FX rates for {FX_SYMBOL}")
    return out


def fetch_fx_history(data_service, interval: str = "1d", period: str = "max") -> pd.DataFrame:
    """Fetch ``AUDUSD=X`` history with ``use_cache=False``.

    Raises ``MissingFXError`` if the fetch fails or returns no valid rates.
    """
    try:
        fx = data_service.get_yf_data(FX_SYMBOL, interval=interval, period=period, use_cache=False)
    except MissingFXError:
        raise
    except Exception as exc:
        raise MissingFXError(f"Failed to fetch FX data for {FX_SYMBOL}: {exc}") from exc
    return _prepare_fx_frame(fx)


def fetch_latest_fx_rate(data_service) -> float:
    """Return the latest valid ``AUDUSD=X`` close rate (fetched with ``use_cache=False``)."""
    fx = fetch_fx_history(data_service, interval="1d", period="5d")
    return float(fx["_fx_rate"].iloc[-1])


def convert_ohlcv_to_usd(df: pd.DataFrame, fx: pd.DataFrame) -> pd.DataFrame:
    """Multiply OHLC columns in ``df`` by backward-aligned ``AUDUSD=X`` rates.

    Does not mutate ``df`` or ``fx``. Bars timestamped before FX history starts
    are dropped. Volume and non-price columns are left untouched.
    """
    fx_clean = _prepare_fx_frame(fx) if "_fx_ts" not in fx.columns or "_fx_rate" not in fx.columns else fx
    if fx_clean.empty:
        raise MissingFXError(f"Missing valid FX rates for {FX_SYMBOL}")
    if df.empty:
        return df.copy()
    if "timestamp" not in df.columns:
        raise ValueError("Cannot convert OHLCV data to USD without a 'timestamp' column")

    work = df.copy()
    work["_fx_orig_pos"] = range(len(work))
    left_ts = ensure_utc_series(pd.to_datetime(work["timestamp"]))
    right_ts = fx_clean["_fx_ts"]
    if left_ts.dtype != right_ts.dtype:
        left_ts = left_ts.astype("datetime64[ns, UTC]")
        fx_clean = fx_clean.copy()
        fx_clean["_fx_ts"] = right_ts.astype("datetime64[ns, UTC]")
    work["_fx_ts"] = left_ts

    work = work.dropna(subset=["_fx_ts"]).sort_values("_fx_ts")
    merged = pd.merge_asof(
        work,
        fx_clean[["_fx_ts", "_fx_rate"]],
        on="_fx_ts",
        direction="backward",
    )
    merged = merged.dropna(subset=["_fx_rate"])
    if merged.empty:
        return df.iloc[0:0].copy()

    for col in PRICE_COLUMNS:
        if col in merged.columns:
            merged[col] = merged[col] * merged["_fx_rate"]

    merged = merged.sort_values("_fx_orig_pos").drop(columns=["_fx_orig_pos", "_fx_ts", "_fx_rate"])
    return merged.reset_index(drop=True)


def convert_symbols_to_usd(df: pd.DataFrame, fx: pd.DataFrame) -> pd.DataFrame:
    """Convert only ``AUD_SYMBOLS`` rows in a long-format DataFrame; leave all others untouched."""
    if df.empty or "symbol" not in df.columns:
        return df.copy()
    if not df["symbol"].isin(AUD_SYMBOLS).any():
        return df.copy()

    fx_clean = _prepare_fx_frame(fx) if "_fx_ts" not in fx.columns or "_fx_rate" not in fx.columns else fx
    if fx_clean.empty:
        raise MissingFXError(f"Missing valid FX rates for {FX_SYMBOL}")

    parts: list[pd.DataFrame] = []
    for sym, group in df.groupby("symbol", sort=False):
        if is_aud_symbol(sym):
            converted = convert_ohlcv_to_usd(group, fx_clean)
            if not converted.empty:
                parts.append(converted)
        else:
            parts.append(group.copy())

    if not parts:
        return df.iloc[0:0].copy()
    return pd.concat(parts, ignore_index=True)
