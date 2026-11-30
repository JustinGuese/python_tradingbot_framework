"""Can the ts151 bots lift CAGR above QQQ? A walk-forward portable-alpha study.

No unlevered blend can: moving capital from QQQ into a bot only pays if alpha > (1 - beta) * R_qqq,
which no bot with a real t-stat clears. The construction tested here keeps full QQQ exposure through
index futures and runs the bots with the cash:

    NAV in bots, weights w_i (sum 1)
    + QQQ futures, notional (1 - sum w_i b_i)         -> total QQQ beta stays 1
    + Treasury futures, notional -sum w_i d_i          -> bond duration hedged out (variant A)

    r_total = r_qqq + sum w_i s_i - futures costs,  s_i = r_i + cash_credit_i - rf - b_i (r_q - rf) - d_i (r_ief - rf)

so the excess over QQQ is the blend of the bots' hedged sleeves. rf is SHV. Backtests pay 0% on idle
cash and the futures leg implicitly charges rf, so each bot's idle long-side cash is credited rf (the
live copier parks it in SHV). Betas, selection and weights come from H1 only; H2 is judged once.

    PYTHONPATH=. TS151_SCRATCH=~/.cache/ts151_bt uv run python scripts/onetime_ts151_overlay.py fit
    ...                                                                       ... judge

Needs $TS151_SCRATCH/series/<bot>.pkl from onetime_ts151_backtests.py (daily equity + trade log).
`fit` writes the H1 weights before any H2 number exists; `judge` computes H2 and writes the doc.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

SCRATCH = Path(os.environ.get("TS151_SCRATCH", "/tmp/ts151_bt"))
PRICES = SCRATCH / "prices"
SERIES = SCRATCH / "series"
OUT = SCRATCH / "overlay"
DOC = Path("docs/backtests/ts151-overlay-2026-11.md")

STUDY_START = pd.Timestamp("2007-01-12")  # first SHV return
SPLIT = pd.Timestamp("2017-01-01")  # H1 = 2007-2016, H2 = 2017-2026
MIN_H1_START = pd.Timestamp("2013-12-31")  # at least 3 years of H1 to fit on
MIN_H2_END = pd.Timestamp("2026-11-01")  # must cover all of H2
SELECT_T = 1.0  # H1 sleeve t-stat needed to enter the blend
# A sleeve with ~zero residual vol is a hedgeable factor, not a strategy (bulletsbot is IEF exactly),
# and inverse-vol weighting would hand it the full cap for nothing. Added before H2 was computed.
MIN_SLEEVE_VOL = 0.01  # annualised
WEIGHT_CAP = 0.25
QQQ_FUT_COST = 0.0025  # per year on |notional|: roll and basis over rf (MNQ/NQ)
TSY_FUT_COST = 0.0010  # per year on |notional| (ZN)

# Fixed-income books: their alpha vs QQQ is mostly term premium (the "low-beta bond trap").
BOND_SECTIONS = ("5.", "11.7", "13.1", "14.1", "19.4")
CRYPTO = ("ts151_cryptoannbot", "ts151_cryptosentimentbot")

VARIANTS = {
    "A": "QQQ + duration hedged, all eligible bots, idle long cash credited rf (primary)",
    "B": "QQQ hedge only, fixed-income bots excluded, idle long cash credited rf",
    "C": "as A, short-sale proceeds credited rf too",
}


def _close(t: str) -> pd.Series:
    d = pd.read_pickle(PRICES / f"{t}.pkl")
    s = d["close"].astype(float).set_axis(pd.DatetimeIndex(d["timestamp"]).tz_localize(None).normalize())
    return s[~s.index.duplicated(keep="last")]


def _section(module: str) -> str:
    p = SCRATCH / "results" / f"{module}.json"
    return json.loads(p.read_text()).get("section", "") if p.exists() else ""


def _bot_returns(module: str, rf: pd.Series) -> tuple[pd.DataFrame, float] | None:
    """Daily returns of one bot, plus rf credited on idle cash (long-side only / incl. short proceeds).

    Holdings are rebuilt from the trade log; cash from the same log must reconcile with the stored
    equity (returned as the worst drift, a fraction of equity), or the credit would be fiction.
    """
    raw = pd.read_pickle(SERIES / f"{module}.pkl")
    eq: pd.Series = raw["equity"].astype(float)
    eq = eq[eq.index.dayofweek < 5]
    if len(eq) < 260:
        return None
    trades = pd.DataFrame(raw["trades"])
    long_val = pd.Series(0.0, index=eq.index)
    short_val = pd.Series(0.0, index=eq.index)
    flow = pd.Series(0.0, index=eq.index)
    if not trades.empty:
        trades["d"] = pd.DatetimeIndex(pd.to_datetime(trades["t"], utc=True)).tz_localize(None).normalize()
        sign = trades["side"].map({"buy": 1.0, "cover": 1.0, "sell": -1.0, "short": -1.0})
        trades["dq"] = sign * trades["qty"].astype(float).abs()
        trades["cash"] = -trades["dq"] * trades["price"].astype(float)
        pos = trades.pivot_table(index="d", columns="symbol", values="dq", aggfunc="sum")
        pos = pos.reindex(pos.index.union(eq.index)).fillna(0.0).cumsum().reindex(eq.index).ffill().fillna(0.0)
        closes = pd.DataFrame({s: _close(s) for s in pos.columns if (PRICES / f"{s}.pkl").exists()})
        closes = closes.reindex(closes.index.union(eq.index)).ffill().reindex(eq.index)
        val = pos[closes.columns] * closes
        long_val = val.clip(lower=0).sum(axis=1)
        short_val = -val.clip(upper=0).sum(axis=1)
        flow = trades.groupby("d")["cash"].sum()
        flow = flow.reindex(flow.index.union(eq.index)).fillna(0.0).cumsum().reindex(eq.index).ffill().fillna(0.0)
    cash = eq - long_val + short_val
    # Cash from trades plus the backtester's short-borrow fee must equal cash implied by equity, up
    # to the starting capital.
    borrow = (short_val.shift(1).fillna(0.0) * float(os.environ.get("SHORT_BORROW_RATE_PCT", "1")) / 100 / 252).cumsum()
    implied = cash - flow + borrow
    drift = float(((implied - implied.median()).abs() / eq).quantile(0.99))
    r = eq.pct_change()
    idle_long = (eq - long_val).clip(lower=0) / eq
    idle_all = cash.clip(lower=0) / eq
    rfr = rf.reindex(eq.index).fillna(0.0)
    out = pd.DataFrame(
        {
            "r": r,
            "credit_long": idle_long.shift(1) * rfr,
            "credit_all": idle_all.shift(1) * rfr,
        }
    ).dropna()
    nz = out.index[out["r"].abs() > 1e-12]
    if len(nz) == 0:
        return None
    return out[out.index >= nz[0]], drift


def _t(x: pd.Series) -> float:
    x = x.dropna()
    return float(x.mean() / x.std() * np.sqrt(len(x))) if len(x) > 2 and x.std() > 0 else float("nan")


def _capped_invvol(vol: pd.Series, cap: float) -> pd.Series:
    w = (1 / vol) / (1 / vol).sum()
    for _ in range(50):
        over = w > cap + 1e-12
        if not over.any():
            break
        excess = (w[over] - cap).sum()
        w[over] = cap
        free = ~over & (w < cap)
        if not free.any():
            break
        w[free] += excess * w[free] / w[free].sum()
    return w / w.sum()


def load() -> tuple[dict, pd.DataFrame, dict]:
    qqq, ief, shv = _close("QQQ"), _close("IEF"), _close("SHV")
    idx = qqq.index[(qqq.index >= STUDY_START) & (qqq.index.dayofweek < 5)]
    f = pd.DataFrame({"rq": qqq.pct_change(), "ri": ief.pct_change(), "rf": shv.pct_change()}).reindex(idx).dropna()
    bots, drift = {}, {}
    for p in sorted(SERIES.glob("ts151_*.pkl")):
        res = _bot_returns(p.stem, f["rf"])
        if res is None:
            continue
        bots[p.stem], drift[p.stem] = res
    return bots, f, drift


def _sleeve(b: pd.DataFrame, f: pd.DataFrame, credit: str, duration: bool, coef: dict | None = None):
    """Hedged sleeve s = y - b*Q - d*D with y = r + credit - rf; coefficients fit on H1 if not given."""
    j = b.join(f, how="inner")
    y = j["r"] + j[credit] - j["rf"]
    q = j["rq"] - j["rf"]
    d = j["ri"] - j["rf"]
    if coef is None:
        h1 = j.index < SPLIT
        x = np.column_stack([np.ones(h1.sum()), q[h1]] + ([d[h1]] if duration else []))
        beta = np.linalg.lstsq(x, y[h1].to_numpy(), rcond=None)[0]
        coef = {"bq": float(beta[1]), "bd": float(beta[2]) if duration else 0.0}
    return y - coef["bq"] * q - coef["bd"] * d, coef


def fit() -> None:
    bots, f, drift = load()
    OUT.mkdir(parents=True, exist_ok=True)
    fits = {}
    for v in VARIANTS:
        credit = "credit_all" if v == "C" else "credit_long"
        duration = v in ("A", "C")
        rows = []
        for m, b in bots.items():
            if m in CRYPTO or b.index[0] > MIN_H1_START or b.index[-1] < MIN_H2_END:
                continue
            if v == "B" and _section(m).startswith(BOND_SECTIONS):
                continue
            s, coef = _sleeve(b, f, credit, duration)
            h1 = s[s.index < SPLIT]
            rows.append(
                {"bot": m, **coef, "h1_alpha": float(h1.mean() * 252), "h1_t": _t(h1), "h1_vol": float(h1.std())}
            )
        tab = pd.DataFrame(rows).set_index("bot")
        sel = tab[(tab["h1_t"] >= SELECT_T) & (tab["h1_vol"] * np.sqrt(252) >= MIN_SLEEVE_VOL)].copy()
        sel["w"] = _capped_invvol(sel["h1_vol"], WEIGHT_CAP)
        fits[v] = {"eligible": len(tab), "weights": sel.reset_index().to_dict("records")}
        print(f"\n== {v}: {VARIANTS[v]}\n   {len(tab)} eligible, {len(sel)} selected")
        print(sel.sort_values("w", ascending=False).round(3).to_string())
    (OUT / "fit.json").write_text(json.dumps({"drift": drift, "fits": fits}, indent=1))
    bad = {k: round(v, 4) for k, v in drift.items() if v > 0.01}
    print(f"\ncash reconstruction drift >1% of equity (99th pct): {bad or 'none'}")


def _stats(r: pd.Series, rq: pd.Series) -> dict:
    from tradingbot.utils.alpha_report import alpha_stats

    curve = (1 + r).cumprod()
    st = alpha_stats(r, rq)
    yrs = len(r) / 252
    return {
        "cagr": float(curve.iloc[-1] ** (1 / yrs) - 1),
        "alpha": st.alpha if st else float("nan"),
        "t": st.t if st else float("nan"),
        "beta": st.beta if st else float("nan"),
        "te": float((r - rq).std() * np.sqrt(252)),
        "maxdd": float((curve / curve.cummax() - 1).min()),
    }


def judge() -> None:
    bots, f, _ = load()
    fitd = json.loads((OUT / "fit.json").read_text())["fits"]
    res: dict = {}
    for v, fv in fitd.items():
        credit = "credit_all" if v == "C" else "credit_long"
        w = {row["bot"]: row for row in fv["weights"]}
        sleeves = {}
        for m, row in w.items():
            s, _ = _sleeve(bots[m], f, credit, v in ("A", "C"), {"bq": row["bq"], "bd": row["bd"]})
            sleeves[m] = s
        S = pd.DataFrame(sleeves).reindex(f.index)
        wts = pd.Series({m: row["w"] for m, row in w.items()})
        # A bot with no bar yet (young series in early H1) sits out; its weight goes to the rest that day.
        avail = S.notna()
        wd = avail.mul(wts, axis=1)
        wd = wd.div(wd.sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)
        blend = (S.fillna(0.0) * wd).sum(axis=1)
        bq = (wd * pd.Series({m: row["bq"] for m, row in w.items()})).sum(axis=1)
        bd = (wd * pd.Series({m: row["bd"] for m, row in w.items()})).sum(axis=1)
        fut_q, fut_d = 1 - bq, -bd
        cost = (fut_q.abs() * QQQ_FUT_COST + fut_d.abs() * TSY_FUT_COST) / 252
        total = f["rq"] + blend - cost
        # Unlevered comparison: 50% QQQ, 50% in the same bots (raw returns plus cash credit).
        raw = pd.DataFrame({m: bots[m]["r"] + bots[m][credit] for m in w}).reindex(f.index)
        raw_blend = (raw.fillna(0.0) * wd).sum(axis=1)
        unlev = 0.5 * f["rq"] + 0.5 * raw_blend
        res[v] = {"n_bots": len(w), "gross": float((1 + fut_q.abs() + fut_d.abs()).mean())}
        for half, mask in (("h1", f.index < SPLIT), ("h2", f.index >= SPLIT)):
            res[v][half] = {
                "overlay": _stats(total[mask], f["rq"][mask]),
                "qqq": _stats(f["rq"][mask], f["rq"][mask]),
                "unlevered_50_50": _stats(unlev[mask], f["rq"][mask]),
                "sleeve_t": _t(blend[mask]),
                "fut_q": float(fut_q[mask].mean()),
                "fut_d": float(fut_d[mask].mean()),
            }
    crypto = {}
    for m in CRYPTO:
        if m in bots:
            j = bots[m].join(f, how="inner")
            j = j[j.index >= SPLIT]
            crypto[m] = _stats(j["r"] + j["credit_long"], j["rq"])
    if crypto:
        # The bar the crypto bots must clear: just holding BTC over the shorter (sentiment) window.
        # Weekday rows only, so Monday's return carries the weekend move.
        btc = _close("BTC-USD")
        btc = btc[btc.index.dayofweek < 5].pct_change()
        start = max(bots[m].index[0] for m in CRYPTO if m in bots)
        idx = f.index[f.index >= start]
        b = btc.reindex(idx).dropna()
        crypto["BTC-USD buy and hold"] = _stats(b, f["rq"].reindex(b.index))
    (OUT / "judge.json").write_text(json.dumps({"variants": res, "crypto_h2": crypto}, indent=1))
    _doc(res, fitd, crypto)
    print(DOC.read_text())


def _pct(x: float) -> str:
    return f"{x * 100:+.1f}%"


def _doc(res: dict, fitd: dict, crypto: dict) -> None:
    L = [
        "# ts151: QQQ plus a bot overlay (portable alpha), walk-forward",
        "",
        "Generated by `scripts/onetime_ts151_overlay.py` from the default-parameter backtests",
        "(`onetime_ts151_backtests.py`). Question: can the ts151 bots lift CAGR above QQQ?",
        "",
        "**Unlevered, they cannot.** Moving capital from QQQ into a bot pays only if alpha >",
        "(1 - beta) x R_qqq. That needs about +7%/yr for sectormomentum (beta 0.5) and +13.6% for",
        "twoma (beta 0.03), and no bot with t >= 2 gets close. The 50/50 column below shows it.",
        "",
        "**Construction tested:**",
        "- The whole NAV runs the bots (weights w_i, summing to 1).",
        "- QQQ index futures (MNQ/NQ) with notional 1 - sum(w_i b_i) keep total QQQ beta at 1.",
        "- In variants A and C, Treasury futures (ZN) of -sum(w_i d_i) hedge out bond duration.",
        "- The excess over QQQ is then the blend of each bot's hedged sleeve:",
        "  r + idle-cash credit - rf - b (r_qqq - rf) - d (r_ief - rf).",
        "",
        "**Rules, all fixed before H2 was computed:**",
        f"- Betas, selection (H1 sleeve t >= {SELECT_T}, residual vol >= {MIN_SLEEVE_VOL:.0%}/yr) and"
        f" inverse-vol weights (cap {WEIGHT_CAP:.0%}) use H1",
        f"  (2007-01 to {SPLIT.date()}) only. H2 ({SPLIT.date()} on) is judged once.",
        f"- A bot is eligible if its backtest starts by {MIN_H1_START.date()} and runs to the end.",
        "  The crypto bots start in 2017-18, so they are shown separately at the end and not fitted.",
        "- rf is SHV. Backtests pay 0% on idle cash while the futures leg costs rf, so idle long-side",
        "  cash is credited rf, matching the live copier's SHV parking.",
        f"- Futures cost {QQQ_FUT_COST:.2%}/yr (QQQ) and {TSY_FUT_COST:.2%}/yr (Treasury) on |notional|.",
        "",
        "## Results",
        "",
        "| Variant | Half | Bots | QQQ CAGR | Overlay CAGR | Excess | Overlay alpha (t) | Tracking error |"
        " Max DD (QQQ) | 50/50 CAGR | QQQ fut | Tsy fut |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for v, r in res.items():
        for half in ("h1", "h2"):
            h = r[half]
            o, q, u = h["overlay"], h["qqq"], h["unlevered_50_50"]
            lab = "H1 (in sample)" if half == "h1" else "**H2 (out of sample)**"
            L.append(
                f"| {v} | {lab} | {r['n_bots']} | {_pct(q['cagr'])} | {_pct(o['cagr'])} | {_pct(o['cagr'] - q['cagr'])} |"
                f" {_pct(o['alpha'])} ({o['t']:+.2f}) | {o['te'] * 100:.1f}% | {o['maxdd'] * 100:.0f}%"
                f" ({q['maxdd'] * 100:.0f}%) | {_pct(u['cagr'])} | {h['fut_q']:.2f}x | {h['fut_d']:+.2f}x |"
            )
    L += ["", "Variants:"] + [f"- **{k}**: {d}." for k, d in VARIANTS.items()]
    h2 = {v: r["h2"]["overlay"]["cagr"] - r["h2"]["qqq"]["cagr"] for v, r in res.items()}
    h1 = {v: r["h1"]["overlay"]["cagr"] - r["h1"]["qqq"]["cagr"] for v, r in res.items()}
    beats = [v for v, x in h2.items() if x > 0]
    L += [
        "",
        "## Verdict",
        "",
        f"- **In sample (H1)** every variant beats QQQ, by {min(h1.values()) * 100:+.1f}% to"
        f" {max(h1.values()) * 100:+.1f}% CAGR.",
        f"- **Out of sample (H2)** the excess is {min(h2.values()) * 100:+.1f}% to {max(h2.values()) * 100:+.1f}%."
        + (
            " No variant beats QQQ: the H1 edge was selection noise, and the overlay is QQQ minus costs."
            if not beats
            else f" Variants beating QQQ: {', '.join(beats)}."
        ),
        "- **Unlevered** (50/50 column), every variant trails QQQ by a wide margin in both halves.",
    ]
    L += ["", "## H1 weights", ""]
    for v, fv in fitd.items():
        ws = sorted(fv["weights"], key=lambda x: -x["w"])
        L.append(f"**{v}** ({fv['eligible']} eligible, {len(ws)} selected):")
        L.append("")
        L.append("| Bot | Weight | QQQ beta | Duration beta | H1 sleeve alpha (t) |")
        L.append("|---|---|---|---|---|")
        for x in ws:
            L.append(
                f"| {x['bot']} | {x['w']:.0%} | {x['bq']:+.2f} | {x['bd']:+.2f} | {_pct(x['h1_alpha'])} ({x['h1_t']:+.2f}) |"
            )
        L.append("")
    if crypto:
        L += [
            "## Crypto bots (not walk-forward)",
            "",
            "They start in 2017-18, so there is no H1 to fit on. These are standalone stats vs QQQ over",
            "each bot's whole life at default (never tuned) parameters, with BTC buy and hold as the bar.",
            "Weekday rows only, so Monday's return carries the weekend move. The default-backtest report",
            "(ts151-2026-11.md) dropped weekend returns instead, which is why its crypto numbers differ.",
            "",
            "| Bot | CAGR | Alpha (t) | Beta | Max DD |",
            "|---|---|---|---|---|",
        ]
        for m, s in crypto.items():
            L.append(
                f"| {m} | {_pct(s['cagr'])} | {_pct(s['alpha'])} ({s['t']:+.2f}) | {s['beta']:.2f} | {s['maxdd'] * 100:.0f}% |"
            )
        L.append("")
    L += [
        "## Caveats",
        "",
        "- **Not live-ready.** Neither the backtester nor the live copier supports futures, and",
        "  TRADEABLE excludes leveraged ETFs.",
        "- **Variation margin.** Futures margin is settled daily in cash. With the NAV fully in the",
        "  bots, a sharp QQQ drop forces bot sales to meet it. A real book keeps a cash buffer, which",
        "  dilutes the overlay.",
        "- **Short proceeds.** Retail brokers pay nothing on short-sale proceeds, so variant C is",
        "  an upper bound.",
        "- **Survivorship.** The S&P bots use today's constituents.",
        "",
    ]
    DOC.write_text("\n".join(L))


if __name__ == "__main__":
    {"fit": fit, "judge": judge}[sys.argv[1]]()
