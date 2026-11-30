"""Backtest every ts151 bot at its default parameters and score it against QQQ.

Every bot goes through the production backtester (`backtest_bot`).
- Prices are downloaded once from yfinance (full history, cached as pickles), as the other study
  scripts do. `historic_data` cannot be backfilled: the loader only appends bars newer than the
  newest stored one.
- Aux data (SEC XBRL, CFTC COT, merger events, FOMC dates) is read from the production Postgres
  tables that the ts151_* jobs fill. Run those jobs first.
- Bot instances never write a `bots` row (create_or_get_bot is stubbed).

Scoring follows CLAUDE.md:
- weekday rows only;
- alpha vs QQQ, its t-stat, beta, correlation and max drawdown;
- each over the bot's own evaluated window, which starts at its first non-zero return so warmup
  cash does not dilute the stats;
- the window split into halves H1/H2.

Cash earns 0%, as on the paper books.

Usage (POSTGRES_URI pointing at production, e.g. via kubectl port-forward):
    uv run python scripts/onetime_ts151_backtests.py prepare   # price cache
    uv run python scripts/onetime_ts151_backtests.py run [--jobs 12] [--timeout 5400] [bot ...]
    uv run python scripts/onetime_ts151_backtests.py report    # writes docs/backtests/ts151-2026-11.md
    uv run python scripts/onetime_ts151_backtests.py one <module>   # internal, one bot
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRATCH = Path(os.environ.get("TS151_SCRATCH", "/tmp/ts151_bt"))
PRICES = SCRATCH / "prices"
RESULTS = Path(os.environ.get("TS151_RESULTS", SCRATCH / "results"))
SERIES = SCRATCH / "series"
OUT_DOC = Path("docs/backtests/ts151-2026-11.md")
START = "1993-01-01"
# backtest_bot steps over the INTERSECTION of all tickers' dates, so one young constituent would cut a
# 500-name backtest to a few years. Stock bots therefore use the current S&P 500/100 members that
# already traded on this date (380 of 498 for the S&P 500), which deepens the survivorship bias.
STOCK_START = "2005-01-03"

# Bots with no meaningful historical backtest, and why.
NOT_BACKTESTABLE = {
    "ts151_rollyieldbot": "forward-only: needs listed futures contracts, which yfinance only serves live",
    "ts151_impliedvolatilitybot": "forward-only: option IV history (vol_surface) starts 2026-09",
    "ts151_mergerarbbot": "survivorship: acquired targets vanish from yfinance, so only failed or "
    "pending deals would be priced; a backtest would measure broken deals",
}


def _no_bot_rows() -> None:
    """Backtest instances must not register paper bots in production."""
    from tradingbot.utils.bot_repository import BotRepository

    BotRepository.create_or_get_bot = staticmethod(lambda *a, **k: None)
    # Bot.__init__ runs init_db (create_all + column sync) on every instance. The tables already
    # exist, and skipping it keeps price-only bots off the database entirely.
    from tradingbot.utils import botclass

    botclass.init_db = lambda: None


def bot_modules() -> list[str]:
    return sorted(p.stem for p in Path("tradingbot").glob("ts151_*bot.py"))


def bot_class(module: str):
    from tradingbot.utils.ts151.base import TS151Bot

    mod = importlib.import_module(f"tradingbot.{module}")
    classes = [
        c
        for c in vars(mod).values()
        if isinstance(c, type) and issubclass(c, TS151Bot) and c.__module__ == mod.__name__
    ]
    if len(classes) != 1:
        raise RuntimeError(f"{module}: expected one TS151Bot subclass, found {classes}")
    return classes[0]


# ---------------------------------------------------------------------------- prepare


def prepare() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    PRICES.mkdir(exist_ok=True)
    _no_bot_rows()

    tickers: set[str] = {"QQQ"}
    for module in bot_modules():
        if module in NOT_BACKTESTABLE:
            continue
        tickers |= set(bot_class(module)().tickers)
    missing = sorted(t for t in tickers if not (PRICES / f"{t}.pkl").exists())
    print(f"price tickers: {len(tickers)}, to download: {len(missing)}", flush=True)
    _download(missing)


def _download(tickers: list[str]) -> None:
    import pandas as pd
    import yfinance as yf

    for i in range(0, len(tickers), 100):
        chunk = tickers[i : i + 100]
        raw = yf.download(chunk, start=START, auto_adjust=True, progress=False, threads=True)
        for t in chunk:
            try:
                sub = raw.xs(t, axis=1, level=1) if isinstance(raw.columns, pd.MultiIndex) else raw
            except KeyError:
                print(f"  no data: {t}", flush=True)
                continue
            sub = sub.dropna(subset=["Close"])
            if sub.empty:
                print(f"  no data: {t}", flush=True)
                continue
            df = pd.DataFrame(
                {
                    "timestamp": pd.DatetimeIndex(sub.index).tz_localize(None).normalize(),
                    "open": sub["Open"].to_numpy(),
                    "high": sub["High"].to_numpy(),
                    "low": sub["Low"].to_numpy(),
                    "close": sub["Close"].to_numpy(),
                    "volume": sub["Volume"].fillna(0.0).to_numpy(),
                }
            ).reset_index(drop=True)
            df.to_pickle(PRICES / f"{t}.pkl")
        print(f"  downloaded {min(i + 100, len(tickers))}/{len(tickers)}", flush=True)


# ---------------------------------------------------------------------------- one bot


def _stats(eq, qqq_close) -> dict:

    from tradingbot.utils.alpha_report import alpha_stats

    r = eq.pct_change().dropna()
    r = r[r.index.dayofweek < 5]
    nz = r[r.abs() > 1e-12]
    if nz.empty:
        return {"error": "never traded (all returns zero)"}
    r = r[r.index >= nz.index[0]]
    q = qqq_close.pct_change().reindex(r.index)
    keep = q.notna()
    r, q = r[keep], q[keep]
    mid = len(r) // 2
    out: dict = {"start": str(r.index[0].date()), "end": str(r.index[-1].date()), "n": len(r)}
    for name, sl in (("full", slice(None)), ("h1", slice(0, mid)), ("h2", slice(mid, None))):
        st = alpha_stats(r.iloc[sl], q.iloc[sl])
        out[name] = None if st is None else {"alpha": st.alpha, "t": st.t, "beta": st.beta, "corr": st.corr}
    curve = (1 + r).cumprod()
    out["maxdd"] = float((curve / curve.cummax() - 1).min())
    out["cagr"] = float(curve.iloc[-1] ** (252 / len(r)) - 1)
    out["active_share"] = float((r.abs() > 1e-12).mean())
    years = (r.index[-1] - r.index[0]).days / 365.25
    out["years"] = round(years, 1)
    return out


def run_one(module: str) -> dict:
    import pandas as pd

    _no_bot_rows()

    from tradingbot.utils.backtest import backtest_bot

    t0 = time.time()
    cls = bot_class(module)
    if cls.DEFAULT_UNIVERSE in ("sp500", "sp100"):
        from tradingbot.utils.ts151 import universes

        cutoff = pd.Timestamp(STOCK_START)
        names = [
            t
            for t in universes.resolve(cls.DEFAULT_UNIVERSE)
            if (PRICES / f"{t}.pkl").exists() and pd.read_pickle(PRICES / f"{t}.pkl")["timestamp"].iloc[0] <= cutoff
        ]
        bot = cls(universe=tuple(names))
    else:
        bot = cls()
    data = {}
    for t in bot.tickers:
        p = PRICES / f"{t}.pkl"
        if p.exists():
            data[t] = pd.read_pickle(p)
    missing = [t for t in bot.tickers if t not in data]
    if missing:
        bot.tickers = [t for t in bot.tickers if t in data]
        if hasattr(bot, "universe_list"):
            bot.universe_list = [t for t in bot.universe_list if t in data]
    qqq = pd.read_pickle(PRICES / "QQQ.pkl")
    qqq_close = qqq["close"].set_axis(pd.DatetimeIndex(qqq["timestamp"]))
    res = backtest_bot(
        bot,
        data=data,
        benchmark_close=qqq_close,
        save_to_db=False,
        save_results_to_db=False,
        record_trial=False,
        return_series=True,
    )
    eq = pd.Series(
        [p["v"] for p in res["equity_curve"]],
        index=pd.DatetimeIndex([pd.Timestamp(p["t"]) for p in res["equity_curve"]]).tz_localize(None).normalize(),
    )
    eq = eq[~eq.index.duplicated(keep="last")]
    out = _stats(eq, qqq_close)
    trades = res.get("trades") or []
    # Daily equity and the trade log, for blends and overlays (onetime_ts151_overlay.py).
    SERIES.mkdir(parents=True, exist_ok=True)
    pd.to_pickle({"equity": eq, "trades": trades, "tickers": list(bot.tickers)}, SERIES / f"{module}.pkl")
    out.update(
        {
            "module": module,
            "section": (cls.__doc__ or "").split("§")[1].split()[0].rstrip(".):,")
            if "§" in (cls.__doc__ or "")
            else "",
            "nrtrades": len(trades),
            "shorts": sum(1 for x in trades if x.get("side") == "short"),
            "missing_tickers": missing,
            "universe_n": len(bot.tickers),
            "seconds": round(time.time() - t0, 1),
        }
    )
    return out


# ---------------------------------------------------------------------------- orchestrate


def run(mods: list[str], jobs: int, timeout: int) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    todo = [m for m in (mods or bot_modules()) if m not in NOT_BACKTESTABLE and not (RESULTS / f"{m}.json").exists()]
    print(f"{len(todo)} bots to run, {jobs} at a time", flush=True)

    def go(m: str) -> None:
        log = RESULTS / f"{m}.log"
        try:
            proc = subprocess.run(
                [sys.executable, __file__, "one", m],
                timeout=timeout,
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": "."},
            )
            log.write_text(proc.stdout[-20000:] + "\n--- stderr ---\n" + proc.stderr[-20000:])
            if proc.returncode != 0:
                tail = proc.stderr.strip().splitlines()[-1:] or ["?"]
                (RESULTS / f"{m}.json").write_text(json.dumps({"module": m, "error": tail[0][:300]}))
        except subprocess.TimeoutExpired:
            (RESULTS / f"{m}.json").write_text(json.dumps({"module": m, "error": f"timeout after {timeout}s"}))
        print(f"done {m}", flush=True)

    with ThreadPoolExecutor(jobs) as ex:
        list(ex.map(go, todo))


def one(module: str) -> None:
    try:
        out = run_one(module)
    except Exception as exc:
        out = {"module": module, "error": f"{type(exc).__name__}: {exc}"[:300], "trace": traceback.format_exc()[-3000:]}
    (RESULTS / f"{module}.json").write_text(json.dumps(out, default=str))


# ---------------------------------------------------------------------------- report


def _fmt(s: dict | None) -> str:
    return "n/a" if not s else f"{s['alpha'] * 100:+.1f}% ({s['t']:+.2f})"


def verdict(r: dict) -> str:
    f, h1, h2 = r.get("full"), r.get("h1"), r.get("h2")
    if not f:
        return "n/a"
    if f["t"] >= 2 and h1 and h2 and h1["alpha"] > 0 and h2["alpha"] > 0:
        return "**edge**" if abs(f["beta"]) < 0.5 else "edge, high beta"
    if f["t"] <= -2:
        return "negative"
    if f["beta"] > 0.8 and abs(f["alpha"]) < 0.02:
        return "QQQ clone"
    return "unproven"


def report() -> None:
    rows = [json.loads(p.read_text()) for p in sorted(RESULTS.glob("*.json"))]
    ok = sorted((r for r in rows if r.get("full")), key=lambda r: -r["full"]["t"])
    bad = [r for r in rows if not (r.get("full"))]
    lines = [
        "# ts151 bots — default-parameter backtests (2026-11)",
        "",
        "Generated by `scripts/onetime_ts151_backtests.py`. Every bot runs through `backtest_bot` at",
        "its **default parameters** (nothing tuned, so this is a first look, not a walk-forward).",
        "",
        "Method:",
        "- Prices are yfinance adjusted closes. Aux data (SEC XBRL, CFTC COT, FOMC dates) comes",
        "  from the production tables the ts151_* jobs fill.",
        "- Each bot is scored from its first non-zero return to today, on weekday rows only.",
        "- Reported: alpha vs QQQ with its t-stat, beta, correlation, and max drawdown.",
        "- H1 and H2 are the two halves of that window. Cash earns 0% (the paper-book basis).",
        "- Costs are the backtester's 5 bp slippage per side, with no short-borrow fees.",
        "",
        "Verdicts:",
        "- **edge** needs all of t ≥ 2, alpha positive in both halves, and |beta| < 0.5.",
        "- negative means t ≤ −2.",
        "- QQQ clone means beta > 0.8 with |alpha| < 2%.",
        "- unproven is everything else.",
        "",
        "**Survivorship caveat:** the stock bots use today's S&P 500 (or S&P 100) members that",
        f"already traded on {STOCK_START} (380 of 498 for the S&P 500). The backtester needs every",
        "ticker priced on every bar. That universe is survivors only, which flatters long legs and",
        "stock selection; see neutral-book-2026-11.md for a point-in-time version.",
        "",
        "| Bot | § | Window | Alpha/yr (t) | Beta | Corr | H1 alpha (t) | H2 alpha (t) | Max DD | CAGR | Trades | Verdict |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in ok:
        f = r["full"]
        lines.append(
            f"| {r['module']} | {r.get('section', '')} | {r['start'][:4]}–{r['end'][:4]} | {_fmt(f)} | "
            f"{f['beta']:+.2f} | {f['corr']:+.2f} | {_fmt(r.get('h1'))} | {_fmt(r.get('h2'))} | "
            f"{r['maxdd'] * 100:.0f}% | {r['cagr'] * 100:+.1f}% | {r.get('nrtrades', '')} | {verdict(r)} |"
        )
    lines += ["", "## Not scored", "", "| Bot | Reason |", "|---|---|"]
    for m, why in NOT_BACKTESTABLE.items():
        lines.append(f"| {m} | {why} |")
    for r in bad:
        lines.append(f"| {r['module']} | {r.get('error', 'no result')} |")
    OUT_DOC.write_text("\n".join(lines) + "\n")
    print(OUT_DOC)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["prepare", "run", "one", "report"])
    ap.add_argument("bots", nargs="*")
    ap.add_argument("--jobs", type=int, default=12)
    ap.add_argument("--timeout", type=int, default=5400)
    a = ap.parse_args()
    if a.cmd == "prepare":
        prepare()
    elif a.cmd == "run":
        run(a.bots, a.jobs, a.timeout)
    elif a.cmd == "one":
        one(a.bots[0])
    else:
        report()


if __name__ == "__main__":
    main()
