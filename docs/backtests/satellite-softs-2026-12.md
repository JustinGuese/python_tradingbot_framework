# Weather and satellite signals for coffee and cocoa — not built, 2026-12-29

**No result reaches t ≥ 2 as specified.** Cocoa and Vietnam signals fail. Brazil
weather signals on arabica are a weak, unproven lead.

## Setup

- **Traded:** WisdomTree COFF (arabica) and COCO ETCs, weekly, 2010-01 → 2026-12.
  These include roll cost. There is no long robusta series, so Vietnam is tested
  on arabica.
- **Signals:** NASA POWER (MERRA-2 reanalysis) rain, root-zone soil moisture and
  max temperature; NOAA CDR satellite NDVI. 3-month values, z-scored against past
  years only. Long above +0.5, short below -0.5, monthly, known 14 days after
  month end, 20 bps per unit of turnover.
- **Placebo p:** share of time-shifted copies of the same positions that earn as
  much.

Benchmarks: QQQ returned +17.8%/yr. Holding cocoa: alpha +5.9% (t 0.70), max DD
-74%. Holding coffee: alpha +4.8% (t 0.62), max DD -88%.

## Signals vs QQQ (6 methods × 3 regions)

| Region | Alpha/yr range | Best result |
|---|---|---|
| West African cocoa | -14.6% to -2.9% | none positive |
| Vietnam coffee | -10.0% to +0.4% | none useful |
| Brazil coffee | -0.8% to +10.1% | walk-forward regression: +9.9%, t 1.48, beta 0.00, max DD -49%, +6.4%/yr, placebo p 0.04 |

Brazil heat (+10.1%, t 1.43, p 0.05) and composite (+9.6%, t 1.41, p 0.06) share
inputs with the regression, so these are not three separate findings. About one
p ≤ 0.05 in 18 tests is expected by chance.

Brazil robustness (heat and composite; windows 1/3/6 months, bands 0/0.5/1, lags
14/45 days, two climatologies; 72 variants): median alpha +6% to +10%, t ≥ 2 in
8%, positive in both halves in 53%. A rolling 10-year climatology, which removes
most of the warming trend, does not weaken it. Heat and composite earned about
nothing in 2010–2018 as specified; most of their alpha is 2018–2026.

## Hindsight test: know the crop in advance

Long if the crop is below its prior 3-season mean, short if above, held 12 months.

| Entry | Cocoa | Brazil arabica | Vietnam |
|---|---|---|---|
| 6 months before season | +14.1% (t 1.87) | +5.1% (t 0.72) | +5.0% (t 0.70) |
| At season start | +9.3% (t 1.18) | -8.4% (t -1.17) | +4.3% (t 0.60) |
| After the season | +8.8% (t 1.12) | -1.2% (t -0.17) | +5.8% (t 0.82) |

Without the 2023/24 and 2024/25 windows, the best cocoa row falls to +4.4%
(t 0.66).

## Detection: did the signal point the right way for the crop? (14 seasons)

- Brazil: right direction, weak (rank correlation -0.16 to -0.34, p ≥ 0.11).
- Cocoa: mostly wrong direction (+0.42 to +0.64). 2023 was unusually wet, and the
  signals treat only dryness and heat as stress.
- Vietnam: wrong direction or nothing.

Flipping a losing sign after seeing this would be fitting to the answer.

## Limits

- `production.csv` is **unverified**: ICCO and USDA sites were blocked, so the
  values come from web-search summaries. Only the hindsight and detection tests
  use it.
- Reanalysis and production figures are revised data, not what was known then.
- Growing-region coordinates are approximate.

Scripts: `scripts/onetime_soft_commodities/`. `prices.csv` came from IBKR and is
not committed.
