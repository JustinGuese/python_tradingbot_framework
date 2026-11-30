"""Walk-forward re-tune of the ts151 bots that lost money at their defaults.

Follows the repo's re-tune rule (CLAUDE.md):
- every grid point is backtested on the first half (H1) only and ranked by alpha t vs QQQ;
- the consensus of the H1 top 5 (per-parameter mode) is the candidate;
- candidate and defaults then run once over the full history, and are compared on the second
  half (H2) alone, which no selection step has seen.
A candidate ships only if it beats the defaults on H2 *and* its H2 alpha is positive.

The split date is the midpoint of the bot's default-run window (results/<bot>.json written by
onetime_ts151_backtests.py). The grids widen each bot's own `param_grid` and add the rebalance
frequency and long-only (no shorts, hence no borrow) as knobs. Grids over MAX_CONFIGS points are
sampled deterministically; the defaults are always included.

Usage (same environment as onetime_ts151_backtests.py):
    uv run python scripts/onetime_ts151_retune.py tune ts151_curvespreadbot ... [--jobs 6]
    uv run python scripts/onetime_ts151_retune.py report   # docs/backtests/ts151-retune-2026-11.md
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import onetime_ts151_backtests as base

TUNE = base.SCRATCH / "tune"
OUT_DOC = Path("docs/backtests/ts151-retune-2026-11.md")
MAX_CONFIGS = int(os.environ.get("TS151_TUNE_MAX_CONFIGS", "60"))
TOP_K = 5

_BUTTERFLY = {
    "window": [63, 126, 252, 504],
    "entry": [0.5, 0.75, 1.0, 1.5, 2.0],
    "exit": [0.0, 0.25, 0.5],
    "rebalance": ["D", "W", "M"],
    "long_only": [False, True],
}
GRIDS: dict[str, dict[str, list]] = {
    "ts151_regressionbutterflybot": _BUTTERFLY,
    "ts151_ddbutterflybot": _BUTTERFLY,
    "ts151_fiftyfiftybutterflybot": _BUTTERFLY,
    "ts151_curvespreadbot": _BUTTERFLY,
    "ts151_breakevenbot": {
        "mode": ["breakeven", "tips_treasury"],
        "window": [126, 252, 504],
        "entry": [0.5, 1.0, 1.5],
        "exit": [0.25, 0.5],
        "fair": [1.5, 2.0, 2.5],
        "rebalance": ["D", "W", "M"],
        "long_only": [False, True],
    },
    "ts151_fxcarrybot": {
        "k": [1, 2, 3],
        "lag_days": [15, 25, 35],
        "rebalance": ["W", "M", "Q"],
        "long_only": [False, True],
    },
    "ts151_lowriskbondbot": {
        "frac": [0.25, 0.33, 0.5],
        "vol_window": [42, 63, 126, 252],
        "gross": [1.0, 2.0],
        "rebalance": ["W", "M", "Q"],
        "long_only": [False, True],
    },
    "ts151_bondcarrybot": {
        "horizon": [0.5, 1.0, 2.0],
        "k": [1, 2],
        "rebalance": ["W", "M", "Q"],
        "long_only": [False, True],
    },
    "ts151_fxmomcarrybot": {
        "w_mom": [0.3, 0.5, 0.7],
        "window": [42, 63, 126],
        "k": [1, 2, 3],
        "rebalance": ["W", "M", "Q"],
        "long_only": [False, True],
    },
    "ts151_munibot": {
        "window": [126, 252, 504],
        "entry": [0.25, 0.5, 1.0, 1.5],
        "rebalance": ["D", "W", "M"],
        "long_only": [False, True],
    },
}


def defaults(module: str) -> dict:
    cls = base.bot_class(module)
    bot = cls()
    out = {k: v for k, v in cls.DEFAULTS.items() if k in GRIDS[module]}
    out["rebalance"] = bot.rebalance
    out["long_only"] = bot.long_only
    return out


def configs(module: str) -> list[dict]:
    grid = GRIDS[module]
    keys = list(grid)
    allc = [dict(zip(keys, vals, strict=True)) for vals in itertools.product(*grid.values())]
    dflt = defaults(module)
    rest = [c for c in allc if c != dflt]
    if len(rest) > MAX_CONFIGS - 1:
        rest = random.Random(0).sample(rest, MAX_CONFIGS - 1)
    return [dflt, *rest]


def split_date(module: str) -> str:
    import pandas as pd

    r = json.loads((base.RESULTS / f"{module}.json").read_text())
    a, b = pd.Timestamp(r["start"]), pd.Timestamp(r["end"])
    return str((a + (b - a) / 2).date())


# ---------------------------------------------------------------------------- one backtest


def run_config(module: str, cfg: dict, end: str | None) -> dict:
    """Backtest one config, on data up to `end` (H1) or the full history (end=None)."""
    import pandas as pd

    from tradingbot.utils.alpha_report import alpha_stats
    from tradingbot.utils.backtest import backtest_bot

    base._no_bot_rows()
    t0 = time.time()
    bot = base.bot_class(module)(**cfg)
    data = {}
    for t in bot.tickers:
        p = base.PRICES / f"{t}.pkl"
        if p.exists():
            d = pd.read_pickle(p)
            if end is not None:
                d = d[d["timestamp"] <= pd.Timestamp(end)].reset_index(drop=True)
            data[t] = d
    missing = [t for t in bot.tickers if t not in data]
    if missing:
        bot.tickers = [t for t in bot.tickers if t in data]
        bot.universe_list = [t for t in bot.universe_list if t in data]
    qqq = pd.read_pickle(base.PRICES / "QQQ.pkl")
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
    r = eq.pct_change().dropna()
    r = r[r.index.dayofweek < 5]
    nz = r[r.abs() > 1e-12]
    out: dict = {"cfg": cfg, "end": end, "seconds": round(time.time() - t0, 1), "missing": missing}
    if nz.empty:
        out["error"] = "never traded"
        return out
    r = r[r.index >= nz.index[0]]
    q = qqq_close.pct_change().reindex(r.index)
    r, q = r[q.notna()], q[q.notna()]

    def stats(rr, qq) -> dict | None:
        st = alpha_stats(rr, qq)
        if st is None:
            return None
        curve = (1 + rr).cumprod()
        return {
            "alpha": st.alpha,
            "t": st.t,
            "beta": st.beta,
            "corr": st.corr,
            "maxdd": float((curve / curve.cummax() - 1).min()),
            "start": str(rr.index[0].date()),
            "end": str(rr.index[-1].date()),
            "n": len(rr),
        }

    out["full"] = stats(r, q)
    out["series"] = {str(k.date()): float(v) for k, v in r.items()}
    out["trades"] = len(res.get("trades") or [])
    return out


def one(module: str, cfg_json: str, end: str, out_path: str) -> None:
    import traceback

    cfg = json.loads(cfg_json)
    try:
        out = run_config(module, cfg, end or None)
    except Exception as exc:
        out = {"cfg": cfg, "error": f"{type(exc).__name__}: {exc}"[:300], "trace": traceback.format_exc()[-3000:]}
    Path(out_path).write_text(json.dumps(out, default=str))


def _spawn(module: str, cfg: dict, end: str | None, out: Path, timeout: int) -> dict:
    if not out.exists():
        try:
            subprocess.run(
                [sys.executable, __file__, "one", module, json.dumps(cfg), end or "", str(out)],
                timeout=timeout,
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": "."},
            )
        except subprocess.TimeoutExpired:
            out.write_text(json.dumps({"cfg": cfg, "error": f"timeout after {timeout}s"}))
        if not out.exists():
            out.write_text(json.dumps({"cfg": cfg, "error": "subprocess died"}))
    return json.loads(out.read_text())


# ---------------------------------------------------------------------------- walk-forward


def consensus(ranked: list[dict]) -> dict:
    """Per-parameter mode over the top configs; ties go to the value of the best-ranked one."""
    top = [r["cfg"] for r in ranked[:TOP_K]]
    out = {}
    for k in top[0]:
        counts = Counter(json.dumps(c[k]) for c in top)
        best = max(counts.values())
        out[k] = next(c[k] for c in top if counts[json.dumps(c[k])] == best)
    return out


def _h2(series: dict[str, float], split: str) -> dict | None:
    """H2 stats vs QQQ, plus `xs`: the same stats on the return in excess of holding SHY.

    `xs` is the bar for the bond and FX books. A near-zero-beta book that just sits in short
    Treasuries scores t > 3 against QQQ (SHY itself does), so beating QQQ-alpha alone proves nothing.
    """
    import pandas as pd

    from tradingbot.utils.alpha_report import alpha_stats

    def closes(t: str) -> pd.Series:
        d = pd.read_pickle(base.PRICES / f"{t}.pkl")
        return d["close"].set_axis(pd.DatetimeIndex(d["timestamp"]))

    r = pd.Series(series)
    r.index = pd.DatetimeIndex(r.index)
    r = r[r.index > pd.Timestamp(split)]
    q = closes("QQQ").pct_change().reindex(r.index)
    shy = closes("SHY").pct_change().reindex(r.index)
    keep = q.notna() & shy.notna()
    r, q, shy = r[keep], q[keep], shy[keep]
    st = alpha_stats(r, q)
    if st is None:
        return None
    xs = alpha_stats(r - shy, q)
    curve = (1 + r).cumprod()
    return {
        "alpha": st.alpha,
        "t": st.t,
        "beta": st.beta,
        "corr": st.corr,
        "maxdd": float((curve / curve.cummax() - 1).min()),
        "n": len(r),
        "xs": None if xs is None else {"alpha": xs.alpha, "t": xs.t},
    }


def ship_rule(summary: dict) -> bool:
    """Candidate beats the defaults on H2, has positive H2 alpha, and beats holding SHY (xs t >= 1)."""
    c2, d2 = (summary["consensus"].get("h2") or {}), (summary["default"].get("h2") or {})
    if not (c2 and d2) or summary["consensus"]["cfg"] == summary["default"]["cfg"]:
        return False
    xs = c2.get("xs") or {}
    return c2["t"] > d2["t"] and c2["alpha"] > 0 and xs.get("alpha", 0) > 0 and xs.get("t", 0) >= 1.0


def rescore() -> None:
    """Recompute H2 stats and the ship flag of every finished tune from its stored full runs."""
    for p in sorted(TUNE.glob("*/summary.json")):
        summary = json.loads(p.read_text())
        if summary.get("error"):
            continue
        for name in ("default", "consensus", "h1_best"):
            full = p.parent / f"full_{name}.json"
            res = json.loads(full.read_text()) if full.exists() else {}
            summary[name]["h2"] = _h2(res["series"], summary["split"]) if res.get("series") else None
        summary["ship"] = ship_rule(summary)
        p.write_text(json.dumps(summary, default=str))


def tune(module: str, jobs: int, timeout: int) -> dict:
    base._no_bot_rows()
    d = TUNE / module
    d.mkdir(parents=True, exist_ok=True)
    split = split_date(module)
    cfgs = configs(module)
    print(f"{module}: {len(cfgs)} configs, H1 ends {split}", flush=True)
    with ThreadPoolExecutor(jobs) as ex:
        h1 = list(ex.map(lambda ic: _spawn(module, ic[1], split, d / f"h1_{ic[0]:03d}.json", timeout), enumerate(cfgs)))
    ok = [r for r in h1 if r.get("full")]
    ranked = sorted(ok, key=lambda r: -r["full"]["t"])
    if not ranked:
        summary = {"module": module, "split": split, "error": "no H1 config produced returns", "n_configs": len(cfgs)}
        (d / "summary.json").write_text(json.dumps(summary, default=str))
        return summary
    cand = consensus(ranked)
    dflt = cfgs[0]
    finals = {"default": dflt, "consensus": cand, "h1_best": ranked[0]["cfg"]}
    with ThreadPoolExecutor(3) as ex:
        full = dict(
            zip(
                finals,
                ex.map(lambda kv: _spawn(module, kv[1], None, d / f"full_{kv[0]}.json", timeout), finals.items()),
                strict=True,
            )
        )
    h1_by_cfg = {json.dumps(r["cfg"], sort_keys=True): r["full"] for r in ok}
    summary: dict = {
        "module": module,
        "split": split,
        "n_configs": len(cfgs),
        "n_ok": len(ok),
        "h1_errors": sorted({r.get("error", "")[:120] for r in h1 if not r.get("full")}),
        "top": [{"cfg": r["cfg"], "h1": r["full"]} for r in ranked[:TOP_K]],
    }
    for name, res in full.items():
        summary[name] = {
            "cfg": finals[name],
            "h1": h1_by_cfg.get(json.dumps(finals[name], sort_keys=True)),
            "full": res.get("full"),
            "h2": _h2(res["series"], split) if res.get("series") else None,
            "trades": res.get("trades"),
            "error": res.get("error"),
        }
    summary["ship"] = ship_rule(summary)
    (d / "summary.json").write_text(json.dumps(summary, default=str))
    print(f"{module}: done, ship={summary['ship']}", flush=True)
    return summary


# ---------------------------------------------------------------------------- report


def _s(x: dict | None) -> str:
    return "n/a" if not x else f"{x['alpha'] * 100:+.1f}% ({x['t']:+.2f})"


def _xs(x: dict | None) -> str:
    return "n/a" if not (x and x.get("xs")) else f"{x['xs']['alpha'] * 100:+.1f}% ({x['xs']['t']:+.2f})"


def _cfg(c: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in c.items())


def report() -> None:
    rows = [json.loads(p.read_text()) for p in sorted(TUNE.glob("*/summary.json"))]
    lines = [
        "# ts151 re-tune of the losing bots — walk-forward (2026-11)",
        "",
        "Generated by `scripts/onetime_ts151_retune.py`, on the same data and scoring as",
        "`ts151-2026-11.md` (alpha vs QQQ on weekday returns, 5 bp slippage, 1%/yr short borrow, cash",
        "and short proceeds at 0%).",
        "",
        "Method:",
        "- Grid points are backtested on H1 only and ranked by H1 alpha t.",
        "- The split is the midpoint of the default run's window.",
        f"- The candidate is the per-parameter consensus of the H1 top {TOP_K}. Defaults and the candidate",
        "  then run once over the full history and are compared on H2, which no selection step saw.",
        "- A candidate **ships** only if, on H2, its t beats the defaults', its alpha is positive, and its",
        "  return in excess of holding SHY has positive alpha with t >= 1. Holding SHY alone scores",
        "  +1.6%/yr at t 3.7 against QQQ on 2015-2026, so QQQ-alpha alone cannot judge a bond book.",
        f"- Grids widen each bot's `param_grid` and add rebalance frequency and long-only. A grid over {MAX_CONFIGS}",
        "  points is sampled with a fixed seed.",
        "",
        "| Bot | Split | Configs | Default H2 alpha (t) | Candidate H1 alpha (t) | Candidate H2 alpha (t) "
        "| Candidate H2 over SHY (t) | Candidate full (t) | Beta | Ships |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if r.get("error"):
            lines.append(f"| {r['module']} | {r['split']} | {r.get('n_configs')} | {r['error']} | | | | | | no |")
            continue
        c, df = r["consensus"], r["default"]
        beta = c["full"]["beta"] if c.get("full") else float("nan")
        lines.append(
            f"| {r['module']} | {r['split']} | {r['n_ok']}/{r['n_configs']} | {_s(df.get('h2'))} | {_s(c.get('h1'))} | "
            f"{_s(c.get('h2'))} | {_xs(c.get('h2'))} | {_s(c.get('full'))} | {beta:+.2f} | {'**yes**' if r['ship'] else 'no'} |"
        )
    lines += ["", "## Candidates and H1 leaders", ""]
    for r in rows:
        if r.get("error"):
            continue
        lines += [
            f"### {r['module']}",
            "",
            f"- default: `{_cfg(r['default']['cfg'])}`; H2 {_s(r['default'].get('h2'))}",
            f"- consensus: `{_cfg(r['consensus']['cfg'])}`; H2 {_s(r['consensus'].get('h2'))}",
            f"- H1 best alone: `{_cfg(r['h1_best']['cfg'])}`; H2 {_s(r['h1_best'].get('h2'))} (reference only, not a",
            "  candidate)",
        ]
        if r.get("h1_errors"):
            lines.append(f"- H1 configs that failed: {'; '.join(r['h1_errors'])}")
        lines.append("")
    OUT_DOC.write_text("\n".join(lines) + "\n")
    print(OUT_DOC)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["tune", "report", "one", "rescore"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--timeout", type=int, default=3600)
    a = ap.parse_args()
    if a.cmd == "one":
        one(*a.args)
    elif a.cmd == "tune":
        for m in a.args or list(GRIDS):
            tune(m, a.jobs, a.timeout)
        report()
    elif a.cmd == "rescore":
        rescore()
        report()
    else:
        report()


if __name__ == "__main__":
    main()
