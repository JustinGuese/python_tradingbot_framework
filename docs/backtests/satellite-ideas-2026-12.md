# Satellite ideas: which are worth pursuing? (2026-12-29)

**Result:** none gives a trading edge. No signal built from information available at the time reaches
t ≥ 2 alpha against QQQ. One gives a usable forecast that could be sold as data: the Spanish olive crop.

## Ranking

| Rank | Idea | Does free data predict it? | Trading vs QQQ | Verdict |
|---|---|---|---|---|
| 1 | Spanish olive crop | **Yes**: rain Oct–May, rank corr +0.76, n 21 | no liquid instrument | the one worth a customer test |
| 2 | Ships at ports | Yes for a big queue: rank corr +0.70, n 30 | t 0.4–0.6 | works, but Kpler sells it |
| 3 | Weather → natural gas | forecasts are good (+0.63 at 8–14 days) | real forecasts t 0.15; perfect foresight t 3.9 | already priced |
| 4 | Australian cattle | right direction, not significant (n 13) | best t 0.45; with hindsight t 1.1 | no |
| 5 | [Ammonia outage alerts](satellite-outages-2026-12.md) | no | t 0.8 | no |
| 6 | [Coffee and cocoa](satellite-softs-2026-12.md) | no (weak hint for Brazil) | best of 18 tests t 1.5 | no |
| 7 | California almonds | **no**: worse than "same as last year" | t < 0 | no |
| – | Oil tanks | not tested | not tested | skipped |

Competition notes (Kpler, Spire, Cibo Labs, "oil tanks taken") come from the original idea list and
were not re-checked.

## Spanish olives

Target: season production against the mean of the four seasons before. Walk-forward ridge model,
13 out-of-sample seasons:

| Model | Mean error | Right direction |
|---|---|---|
| Rain and flowering heat, data to end of May | 0.212 | 69% (9 of 13) |
| "Average crop" | 0.276 | – |
| Alternate bearing (last season only) | 0.275 | – |

- The forecast is ready about four months before harvest.
- It comes from reanalysis weather, **not satellite imagery**. Satellite greenness (NDVI) added
  nothing (rank corr +0.18).
- Rain driving the olive crop is well known. The open question is whether a bottler or trader would pay
  for a number, not whether it can be computed.

## Ships (Sentinel-2, 10 m)

- LA/Long Beach: monthly ship counts against the reported container queue, rank corr +0.53 over
  2019–2022 and +0.70 before the queue was moved offshore (Nov 2021).
- The first run gave only +0.22: choppy sea counted as ships (712 in one image). A hull-shape filter
  (long and thin) was then added. It was chosen on physical grounds and tried once, but **after** seeing
  the first result.
- Much of the correlation is one step, from no queue to dozens. It does not show fine resolution.
- Trading MATX or ZIM on it: t 0.6 or lower (negative for momentum). Even knowing the true queue a
  month early gives only t 1.6 on MATX.
- Hormuz closure (Mar 2026): median count 5 → 1 in Mar–Apr, but only 4 clear images. Not reliable.
- "Dark" ships were not tested. That needs AIS data to compare against, and none was reachable.

## Weather and natural gas (UNG, weekly, 2012–2026)

This tests the value of weather forecasts to a gas trader. It is **not** a test of solar or wind
nowcasting as a product.

| Position held next week, based on | Alpha/yr | t |
|---|---|---|
| Actual temperatures of the week after (perfect foresight) | +39% | 3.9 |
| Real NOAA GEFS forecast for days 8–14, issued the Friday before | +1.5% | 0.15 |
| Real forecast for days 1–7 | +0.1% | 0.0 |
| Change from last week's forecast | −11% | −1.2 |

The market already prices the public forecast. Profit needs a better forecast than the market's.
The 2012–2019 forecasts are NOAA's reforecast (today's model, so better than what existed then), which
favours the strategy.

## Cattle and almonds

- **Cattle:** wetter years had less slaughter (rank corr −0.3 to −0.4, p 0.14–0.29). Trading Elders
  (ELD) or Australian Agricultural Co (AAC) on soil moisture, rain or NDVI earns nothing.
- **Almonds:** bloom warmth, frost, rain, soil moisture, summer heat and NDVI all have p > 0.2. The
  walk-forward model is worse than assuming no change. Knowing the crop in advance would give t 2.0 on
  Select Harvests, all of it in the first half, with a −92% drawdown.

## Limits

- **Crop, slaughter and queue figures are unverified.** They were read from web-search summaries because
  the official sites are blocked here. Several are preliminary or single-day snapshots. See the header
  of each CSV.
- Samples are small (13–25 seasons, 42 months). Many variants were tried; a single p 0.05 means little.
- Stock returns are monthly, ASX prices converted to USD, costs 0.2% per unit of turnover. No borrow
  or ETF financing cost.
- Data ends 2026-12-01 for monthly series and 2026-11-27 for gas.

## Rerun

Scripts are in `scripts/onetime_satellite_ideas/`. Run from an empty data directory:

```bash
D=/path/to/repo/scripts/onetime_satellite_ideas
export PYTHONPATH=$D
python -P $D/../onetime_soft_commodities/fetch_power.py
python -P $D/../onetime_soft_commodities/fetch_ndvi.py
python $D/ships.py        # or copy $D/ships_counts.csv to ships.csv
python $D/fetch_gefs.py   # needs eccodes
python $D/analyze.py
```

`analyze.py` also needs price files (`date,close`), which are not committed: `UNG.csv` and `QQQ_W.csv`
(weekly), `JBSS SHV_AX ELD AAC MATX ZIM AUDUSD QQQ_M` (monthly).
