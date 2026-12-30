# Six satellite improvements — rules fixed before any result, 2026-12-30

Written and committed before any of the tests below was run. Each rule is run
once. No parameter search. Results go to
[satellite-improvements-2026-12.md](satellite-improvements-2026-12.md), good or bad.

With about 12 satellite bots running, read an edge only at **t ≥ 2.9**.

## 1. One rule across four untested crops (`SatCropBot`)

- **Rule:** the coffee-Brazil rule, unchanged. Three-month rain, soil-moisture and
  max-temperature z-scores, past years only; composite above +0.5 long, below −0.5
  short; 14-day publication lag.
- **Season:** a signal month counts only inside the crop's growing season,
  otherwise flat.
- **Size:** a quarter of the book per crop.

| ETF | Belt (one point per state) | Season (signal month) |
|---|---|---|
| CORN | Iowa, Illinois, Nebraska, Minnesota | Apr–Sep |
| SOYB | Illinois, Iowa, Minnesota, Indiana | May–Sep |
| WEAT | Kansas, Oklahoma | Mar–Jun |
| CANE | São Paulo state, three points | Oct–Mar |

- **Reported:** alpha and t of the combined book, against (a) the same seasonal
  book long every in-season month and (b) 200 runs on year-shuffled weather, the
  same year order for all crops.

## 2. Harvest check

Does the signal each bot **trades** say anything about the harvest?

- **Outcome:** log production or yield minus its trend over the previous 8 years
  only. Brazilian coffee alternates, so its outcome is log of this year over the
  mean of the two before.
- **Test:** correlation between the signal, signed the way the bot's thesis says,
  and the outcome.
- **Drop rule:** correlation ≤ 0 means the bot is flattened and suspended.

| Bot | Signal for year y | Thesis | Outcome |
|---|---|---|---|
| Coffee Brazil | mean composite, Jul y−1 to Jun y | stress → smaller crop | Brazil coffee, year y |
| Coffee Vietnam | mean heat z, May–Oct y | heat → smaller crop | Vietnam coffee, year y+1 |
| Cocoa | \|12-month rain z\| to Sep y | unusual rain → smaller crop | Côte d'Ivoire + Ghana cocoa, year y+1 |
| Cattle | mean of the wetness change, year y | wetter → less slaughter | Australian slaughter, year y |
| Almonds | the bot's forecast for y | forecast short → short | California almonds, year y |

Cocoa and Vietnam harvests open in October, so the crop mostly lands in the next
calendar year. FAO figures are calendar years.

The new crop bot (1) and vegetation bot (5) get the same correlation per crop,
as information.

Gas, ships and outages have no harvest and are not checked.

## 3. Gas storage (`SatGasStorageBot`)

- **Expected figure:** a model of the weekly EIA storage change from that week's
  heating and cooling degree days plus season, refitted each week on earlier
  weeks only (at least 156).
- **Signal:** actual minus expected, divided by the standard deviation of earlier
  residuals. Above +0.5 (more gas left over than the weather explains) short UNG;
  below −0.5 long; else flat.
- **Timing:** a week's figure is used from 7 days after the week ends (the report
  is out at 6 days). Held until the next report.

## 4. Confirmed outage alerts (`SatOutageConfirmedBot`, separate from `SatOutageBot`)

- **Persistence:** the alert condition must still hold N days after it first did,
  N chosen from 0, 7, 14, 21 **on detection only**: among the N that catch at
  least half as many of the documented events as N = 0, take the highest share of
  alerts that match an event. No P&L is looked at.
- **News veto:** before a new position, a language model reads recent headlines
  for that plant and vetoes only if they show it is running normally or that the
  stop was planned. No news, or a model failure, means trade. The veto cannot be
  backtested.

## 5. Vegetation (`SatVegBot`)

- **Data:** NOAA weekly raw greenness (SMN), cropland, by state. Not VCI/VHI,
  which are scaled with the whole record and so see the future.
- **Signal:** minus the past-only z-score of the three-month mean greenness
  (poor crops → long). Same four ETFs, seasons, band and sizing as (1).
- **Delay:** 14 days; repeated at 56 days, because NOAA smooths the series.

## 6. Volatility sizing (all satellite bots)

The whole book is scaled by `min(1, 20% / realised volatility)`, volatility
measured over the last 60 daily bars. It only ever shrinks positions, and keeps
the ratio between legs. Applied to the running bots now: they have no track record
to lose.
