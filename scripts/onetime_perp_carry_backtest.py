"""
Equity-perp funding carry on real Hyperliquid (trade.xyz) data.
Writes docs/backtests/perp-carry-2026-12.md. No database needed.

    uv run python scripts/onetime_perp_carry_backtest.py            # reuses data/perp_carry/
    uv run python scripts/onetime_perp_carry_backtest.py --refresh  # downloads again
"""

import argparse
import logging
import os
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

os.environ.setdefault("POSTGRES_URI", "unused:unused@localhost:5432/unused")

import numpy as np
import pandas as pd
import yfinance as yf

from tradingbot.perpcarrypaperbot import PAPER_RULES
from tradingbot.utils import perp_data
from tradingbot.utils.alpha_report import alpha_stats
from tradingbot.utils.perp_carry import CarryRules, after_tax_gmbh, simulate, split_adjust

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "perp_carry"
DOC = ROOT / "docs" / "backtests" / "perp-carry-2026-12.md"
CAPITAL = 10_000.0
START = date(2025, 12, 1)
SPLIT = date(2026, 5, 15)
HISTORY_FROM = datetime(2025, 10, 1)
GROWTH_FEE = 0.00009  # assumed HIP-3 growth-mode taker; NOT verified on a real account
ALWAYS_ON = [
    "NVDA",
    "GOOGL",
    "MU",
    "AMZN",
    "ORCL",
    "TSLA",
    "META",
    "MSFT",
    "AAPL",
    "MSTR",
    "COIN",
    "AMD",
    "PLTR",
    "HOOD",
]
GRID = [(entry, exit_, window) for entry in (0.06, 0.08, 0.12) for exit_ in (0.0, 0.04) for window in (72, 168, 336)]

log = logging.getLogger("perp_carry_study")


def cached(path: Path, fetch, refresh: bool) -> pd.DataFrame:
    if path.exists() and not refresh:
        return pd.read_csv(path, index_col="ts", parse_dates=["ts"], date_format="ISO8601")
    rows = fetch()
    frame = pd.DataFrame(rows).set_index("ts").sort_index() if rows else pd.DataFrame(columns=["ts"]).set_index("ts")
    frame.to_csv(path)
    return frame


def load(refresh: bool):
    CACHE.mkdir(parents=True, exist_ok=True)
    funding, candles, failed = {}, {}, {}
    for coin, ticker in perp_data.PERP_EQUITY_UNIVERSE.items():
        try:
            f = cached(
                CACHE / f"funding_{ticker}.csv",
                lambda c=coin: [r for page in perp_data.funding_pages(c) for r in page],
                refresh,
            )
            k = cached(CACHE / f"candles4h_{ticker}.csv", lambda c=coin: perp_data.fetch_candles(c, "4h"), refresh)
        except Exception as e:  # listed in the doc, never silently dropped
            failed[ticker] = f"download: {e}"
            continue
        if f.empty or k.empty:
            failed[ticker] = "no history"
            continue
        funding[coin] = f[["funding_rate", "premium"]]
        candles[coin] = k[["open", "high", "low", "close", "volume"]]
        log.info("%s: %d funding rows", ticker, len(f))
    return funding, candles, failed


def stock_closes(coins) -> pd.DataFrame:
    tickers = [perp_data.PERP_EQUITY_UNIVERSE[c] for c in coins] + ["QQQ"]
    closes = yf.download(tickers, start=HISTORY_FROM, auto_adjust=False, progress=False)["Close"]
    closes.index = pd.DatetimeIndex(closes.index).tz_localize(None)
    return closes


def at_nyse_close(candles: pd.DataFrame) -> pd.Series:
    """Perp close of the 4h bar ending 20:00 UTC (the NYSE close in summer), by date."""
    bars = candles[candles.index.hour == 16]["close"]
    bars.index = bars.index.normalize()
    return bars


def metrics(result, qqq: pd.Series) -> dict:
    d = result.daily
    years = (d.index[-1] - d.index[0]).days / 365.0
    stats = alpha_stats(d["excess_return"].iloc[1:], qqq.reindex(d.index).pct_change().iloc[1:])
    curve = pd.concat([pd.Series([CAPITAL]), d["excess_nav"]])
    return {
        "CAGR %": ((d["nav"].iloc[-1] / CAPITAL) ** (1 / years) - 1) * 100,
        "over T-bills %": ((d["excess_nav"].iloc[-1] / CAPITAL) ** (1 / years) - 1) * 100,
        "alpha %/yr": stats.alpha * 100,
        "t": stats.t,
        "beta": stats.beta,
        "corr": stats.corr,
        "max DD %": (curve / curve.cummax() - 1).min() * 100,
        "fees %/yr": d["fees"].sum() / CAPITAL / years * 100,
        "basis P&L %/yr": d["basis_pnl"].sum() / CAPITAL / years * 100,
        "funding %/yr": d["funding"].sum() / CAPITAL / years * 100,
        "of it baseline": d["baseline_funding"].sum() / CAPITAL / years * 100,
        "avg positions": d["n_positions"].mean(),
        "trades": len(result.positions),
        "liquidations": len(result.liquidations),
    }


def table(rows: dict[str, dict], columns: list[str]) -> str:
    out = ["| variant | " + " | ".join(columns) + " |", "|---" * (len(columns) + 1) + "|"]
    for name, row in rows.items():
        cells = [f"{row[c]:.0f}" if c in ("trades", "liquidations") else f"{row[c]:.2f}" for c in columns]
        out.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(out)


MAIN = ["CAGR %", "over T-bills %", "alpha %/yr", "t", "beta", "corr", "max DD %", "trades", "liquidations"]
FLOWS = ["funding %/yr", "of it baseline", "basis P&L %/yr", "fees %/yr", "avg positions"]


def weekend_moves(candles) -> pd.DataFrame:
    """Highest perp price from Friday's 20:00 UTC bar close to Monday 12:00, over that close."""
    rows = []
    for coin, bars in candles.items():
        ends = bars.index + pd.Timedelta(hours=4)
        for friday_close_end in ends[(ends.weekday == 4) & (ends.hour == 20)]:
            base = bars.loc[friday_close_end - pd.Timedelta(hours=4), "close"]
            window = bars[(ends > friday_close_end) & (ends <= friday_close_end + pd.Timedelta(hours=64))]
            if len(window):
                rows.append((coin, friday_close_end.date(), window["high"].max() / base - 1))
    return pd.DataFrame(rows, columns=["coin", "friday", "move"])


def delisted_dexes() -> str:
    lines = []
    for dex in ("flx", "cash", "km"):
        for name in ("NVDA", "TSLA"):
            try:
                rows = [r for page in perp_data.funding_pages(f"{dex}:{name}") for r in page]
            except Exception as e:
                lines.append(f"- `{dex}:{name}`: not available ({type(e).__name__})")
                continue
            rows = [r for r in rows if r["funding_rate"] or r["premium"]]  # zeros after delisting
            if not rows:
                lines.append(f"- `{dex}:{name}`: no history served")
                continue
            apr = np.mean([r["funding_rate"] for r in rows]) * 24 * 365 * 100
            lines.append(f"- `{dex}:{name}`: {rows[0]['ts']:%Y-%m-%d} to {rows[-1]['ts']:%Y-%m-%d}, {apr:.1f}%/yr")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    funding, candles, failed = load(args.refresh)
    coins = list(funding)
    dividends, splits = perp_data.stock_events(coins, HISTORY_FROM)
    rf = perp_data.tbill_yield(HISTORY_FROM)
    leverage = perp_data.fetch_max_leverage()
    closes = stock_closes(coins)
    qqq = closes["QQQ"].dropna()

    # Apply splits, then drop any perp that does not track its mapped stock.
    noise = {}
    for coin in coins:
        ticker = perp_data.PERP_EQUITY_UNIVERSE[coin]
        candles[coin], unmatched = split_adjust(candles[coin], splits[coin])
        if unmatched:
            log.warning("%s: split %s without a perp jump", ticker, unmatched)
        gap = (at_nyse_close(candles[coin]) / closes[ticker] - 1).dropna()
        if len(gap) < 10:
            failed[ticker] = f"too new: {len(gap)} closes to check the mapping against"
            del funding[coin], candles[coin]
            continue
        if gap.abs().median() > 0.03:
            failed[ticker] = f"perp does not track the stock (median gap {gap.abs().median():.1%}, n={len(gap)})"
            del funding[coin], candles[coin]
            continue
        summer = gap[[d for d in gap.index if 3 < d.month < 11]]
        if len(summer) >= 20:
            noise[ticker] = (summer.std() * 1e4, funding[coin]["funding_rate"].mean() * 24 * 1e4)

    end = max(c.index[-1] for c in candles.values()).date()

    def go(rules, first=START, last=end, only=None):
        picked = {c: funding[c] for c in (only or funding)}
        return simulate(picked, candles, leverage, dividends, rf, rules, first, last, capital=CAPITAL)

    default = CarryRules()

    # The books must add up: with no T-bill yield, NAV change equals the positions' P&L.
    check = simulate(funding, candles, leverage, dividends, rf * 0, default, START, end, capital=CAPITAL)
    booked = after_tax_gmbh(check.positions)["pre_tax"]
    drift = check.daily["nav"].iloc[-1] - CAPITAL - booked
    if abs(drift) > 0.01:
        raise AssertionError(f"Accounting does not reconcile: {drift:.4f}")

    log.info("Walk-forward")
    first_half = {}
    for entry, exit_, window in GRID:
        rules = replace(default, entry_apr=entry, exit_apr=exit_, window_hours=window)
        first_half[(entry, exit_, window)] = metrics(go(rules, last=SPLIT), qqq)
    best_key = max(first_half, key=lambda k: first_half[k]["t"])
    best = replace(default, entry_apr=best_key[0], exit_apr=best_key[1], window_hours=best_key[2])
    walk = {
        "defaults, first half": metrics(go(default, last=SPLIT), qqq),
        f"best of {len(GRID)} {best_key}, first half": first_half[best_key],
        "defaults, second half": metrics(go(default, first=SPLIT), qqq),
        f"best {best_key}, second half": metrics(go(best, first=SPLIT), qqq),
    }
    oos_default = walk["defaults, second half"]
    oos_best = walk[f"best {best_key}, second half"]
    best_ships = oos_best["t"] > oos_default["t"] and oos_best["over T-bills %"] > oos_default["over T-bills %"]

    log.info("Variants")
    full_default = go(default)
    variants = {
        "defaults (3x, 5 names, base fee)": metrics(full_default, qqq),
        "2x": metrics(go(replace(default, leverage=2.0)), qqq),
        "5x": metrics(go(replace(default, leverage=5.0)), qqq),
        "growth-mode fee": metrics(go(replace(default, perp_fee=GROWTH_FEE)), qqq),
        "double slippage": metrics(go(replace(default, slippage=default.slippage * 2)), qqq),
        "2 names": metrics(go(replace(default, max_positions=2)), qqq),
        "10 names": metrics(go(replace(default, max_positions=10)), qqq),
    }
    always = replace(default, entry_apr=-1e9, exit_apr=-1e9, max_positions=1, min_daily_volume_usd=0.0)
    singles = {}
    for ticker in ALWAYS_ON:
        coin = f"{perp_data.DEX}:{ticker}"
        if coin in funding:
            singles[ticker] = metrics(go(always, only=[coin]), qqq)

    margin_rows = {}
    for name, rules in {
        "3x, 2-day top-up (default)": default,
        "3x, same-day top-up": replace(default, transfer_delay_days=0),
        "3x, tighter band 0.05": replace(default, rebalance_band=0.05),
        "2x": replace(default, leverage=2.0),
        "1.5x": replace(default, leverage=1.5),
        "paper bot: 1.5x, 14-day window": PAPER_RULES,
    }.items():
        halves = [metrics(go(rules, last=SPLIT), qqq), metrics(go(rules, first=SPLIT), qqq)]
        whole = metrics(go(rules), qqq)
        margin_rows[name] = {
            "first half": halves[0]["over T-bills %"],
            "second half": halves[1]["over T-bills %"],
            "whole": whole["over T-bills %"],
            "max DD %": whole["max DD %"],
            "liquidations": whole["liquidations"],
        }

    liquidation_lines = ["| name | when | opened | position result |", "|---|---|---|---|"]
    for coin, when, _ in full_default.liquidations:
        p = next(p for p in full_default.positions if p.coin == coin and p.entry <= when <= p.exit)
        result = p.stock_pnl + p.perp_pnl + p.funding + p.dividends - p.fees
        liquidation_lines.append(
            f"| {coin[4:]} | {when:%Y-%m-%d} | {p.entry:%Y-%m-%d} | {result / CAPITAL:+.2%} of capital |"
        )

    tax = after_tax_gmbh(full_default.positions)
    held = pd.Series([perp_data.PERP_EQUITY_UNIVERSE[p.coin] for p in full_default.positions]).value_counts()
    moves = weekend_moves(candles)
    worst = moves.nlargest(5, "move")
    noise_std = np.median([v[0] for v in noise.values()])
    noise_funding = np.median([v[1] for v in noise.values()])

    tested = oos_best if best_ships else oos_default
    paper = margin_rows["paper bot: 1.5x, 14-day window"]
    if tested["over T-bills %"] <= 0:
        verdict = "**No edge in the pre-set test**"
    elif tested["t"] < 2:
        verdict = "**Unproven in the pre-set test**"
    else:
        verdict = "**Positive in the pre-set test**"
    verdict += (
        f": the best 3x rules returned {tested['over T-bills %']:+.1f}%/yr against T-bills out of sample "
        f"(t = {tested['t']:.2f}).\n\n**The paper bot's 1.5x rules** returned {paper['whole']:+.1f}%/yr over T-bills "
        f"({paper['first half']:+.1f}% and {paper['second half']:+.1f}% in the halves, {paper['liquidations']} "
        "liquidations). The leverage was picked after seeing this data, so that is a hypothesis, not a result."
    )

    tax_rows = "\n".join(f"| {k} | {v / CAPITAL * 100:+.2f}% |" for k, v in tax.items())
    doc = f"""# Equity-perp funding carry (long stock, short Hyperliquid perp)

Generated by `scripts/onetime_perp_carry_backtest.py` on {date.today()}. Real funding and 4h
candles from trade.xyz, {START} to {end}, {len(funding)} US stocks. Capital ${CAPITAL:,.0f}.

## Verdict

{verdict}

{"The first-half winner beat the defaults out of sample, so the paper bot uses its thresholds, at 1.5x instead of 3x (see the margin section)." if best_ships else "The first-half winner did not beat the defaults out of sample."}

**CAGR** is what the money did, idle cash earning T-bills. **Over T-bills** is what the trade
added, and it is what the paper bot records.

## Walk-forward (grid chosen before {SPLIT}, judged after)

{table(walk, MAIN)}

## Whole period

{table(variants, MAIN)}

Where the return came from, in % of capital per year:

{table(variants, FLOWS)}

Names the default book traded (positions opened): {", ".join(f"{k} {v}" for k, v in held.items())}.

## Margin management decides the result

Return over T-bills, %/yr. These runs were added after seeing the liquidations, so they
explain the result; they are not a pre-registered test.

{table(margin_rows, ["first half", "second half", "whole", "max DD %", "liquidations"])}

The default run's liquidations:

{chr(10).join(liquidation_lines)}

Ranking by funding picks volatile names. After a rally the top-up is still in transit, the next
leg up liquidates the short, and the shares then sit unhedged until the next session. The model
forfeits all remaining margin and triggers on 4h trade-price highs. How Hyperliquid actually
liquidates (which price, how much margin comes back) was not checked.

## One name, always on

No entry or exit rule. Which names to show was chosen today, so this table is descriptive, not a test.

{table(singles, ["CAGR %", "over T-bills %", "t", "max DD %", "funding %/yr", "liquidations"])}

## Weekend risk to the short

Perp high between Friday 20:00 UTC and Monday 12:00 UTC over Friday's 20:00 price,
{len(moves):,} stock-weekends: median {moves["move"].median():.1%}, 99th percentile {moves["move"].quantile(0.99):.1%}.
Worst: {", ".join(f"{r.coin[4:]} {r.move:+.0%} ({r.friday})" for r in worst.itertuples())}.
A freshly sized 3x short liquidates after roughly a +27% move (10x-max names); one waiting for a
top-up liquidates much sooner.

## How noisy are the marks?

The simulator prices the stock from the perp and its recorded premium. Against real closes
(summer days, when a 4h bar ends at the NYSE close), the median name's perp-to-stock gap has a
standard deviation of {noise_std:.1f} bp, against {noise_funding:.1f} bp of funding per day. The
simulation does not include that noise, so **real daily marks are noisier and the daily
t-statistic above is optimistic**. Whether the gap averages out over a holding period was not
measured.

## After German corporate tax (30%, UNVERIFIED, ask a Steuerberater)

Default rules, whole period, P&L of the positions only, as % of capital. Not part of the verdict.

| | |
|---|---|
{tax_rows}

`separate`: share gains 95% exempt, share losses not deductible (§8b KStG), derivatives netted
among themselves (§15(4) EStG). `one_bucket`: everything nets. The `separate` figure depends on
how stock prices happened to move, so it can differ widely from year to year.

## What this does not cover

- About one year of history, one venue, one deployer. The other equity dexes delisted:
{delisted_dexes()}
- The venue and deployer can halt a market, change the funding multiplier or fail. None of that
  is priced here, and it is the main reason to size this small.
- USD results. A EUR book also carries EUR/USD.
- Fills assume {default.slippage:.2%} slippage per leg; IBKR borrow and USDC on/off-ramp costs are ignored.
- The universe is the stocks listed today.

Not loaded or excluded: {", ".join(f"{k} ({v})" for k, v in failed.items()) or "none"}.
"""
    DOC.write_text(doc)
    print(doc)


if __name__ == "__main__":
    main()
