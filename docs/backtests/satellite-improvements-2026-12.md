# Six satellite improvements — results, 2026-12-31

**None of the new ideas shows an edge.** The rules were fixed and committed before
any result ([spec](satellite-improvements-spec-2026-12.md)) and run once. The new
bots run on paper to build a forward record. **UNPROVEN**, read an edge only at
t ≥ 2.9.

Reproduce with `python scripts/onetime_satellite_improvements.py
load|harvest|crops|veg|gas|outage|sizing`.

## New bots

Alpha vs QQQ from the bot backtest, after slippage and volatility sizing.

| Bot | What it does | Window | Alpha/yr | t | Beta | Max DD |
|---|---|---|---|---|---|---|
| SatCropBot | the coffee-Brazil weather rule on CORN, SOYB, WEAT, CANE | 2011-10 → 2026 | −0.2% | −0.10 | 0.00 | −29% |
| SatVegBot | the same rule on satellite greenness | 2011-10 → 2026 | −1.9% | −1.05 | −0.01 | −41% |
| SatGasStorageBot | storage report against the week's weather | 2013-02 → 2026 | +1.9% | 0.43 | −0.01 | −55% |
| SatOutageConfirmedBot | outage alerts that lasted 14 days, news veto | 2020 → 2026 | −1.2% | −0.99 | 0.00 | −13% |

### 1 and 5. Four untouched crops

Controls use a simpler daily simulator without volatility sizing.

| | Weather | Greenness |
|---|---|---|
| Rule, alpha/yr (t) | −0.3% (−0.15) | −2.4% (−1.30) |
| Long every in-season month instead | −3.5% (−1.41) | −3.5% (−1.41) |
| Year-shuffled data at least as good (of 200) | 26% | 92% |

This was the cleanest test of the whole approach: a rule chosen elsewhere, crops
never looked at, about fifteen seasons of each. It found nothing.

Greenness with a 56-day delay instead of 14 gives −0.2%/yr (t −0.15). NOAA smooths
the series and the history is today's version, so live values may differ.

### 3. Gas storage

Degree days and season explain 93% of the weekly storage change. Trading the rest
gave −6.1%/yr (t −0.92) to 2019 and +9.9% (t 1.65) from 2020, so +1.9% overall.
EIA's history file may contain later revisions. The expected figure is this model,
not the market's consensus, which has no free history.

### 4. Confirmed outage alerts

| Days the drop had to last | Alerts | Per plant-year | Events caught (of 7) | Alerts on an event |
|---|---|---|---|---|
| 0 (`SatOutageBot`) | 97 | 2.1 | 3 | 3% |
| 7 | 23 | 0.5 | 2 | 9% |
| **14** | **6** | **0.1** | **2** | **33%** |
| 21 | 10 | 0.2 | 1 | 10% |

Far fewer false alarms, still no money. The two caught plants are both in Qatar in
March 2026, so it is really one event. The news veto cannot be backtested. Once it
vetoes an alert, that alert stays vetoed.

## 2. Harvest check

Correlation between the signal a bot trades and the harvest, in the direction its
thesis claims.

| Signal | Seasons | Correlation | t | Result |
|---|---|---|---|---|
| Cocoa, unusual rain | 34 | +0.24 | 1.41 | keep |
| Cattle, pasture getting wetter | 9 | +0.09 | 0.23 | keep |
| Coffee Brazil, dry and hot | 35 | +0.05 | 0.30 | keep |
| Coffee Vietnam, heat | 35 | −0.03 | −0.18 | **suspended** |
| Almonds, bloom rain and soil | 13 | −0.51 | −1.95 | **suspended** |

"Keep" means not contradicted. None of the three is evidence that the signal works.

**Vietnam is a close call.** The spec matched May–October heat to the FAO crop of
the following year. The same year is probably right (our own figures match FAO's
year for year, correlation +0.67), and then it reads +0.10 (t 0.60). That was
noticed after seeing the drop, and +0.10 is no evidence either, so the committed
rule stands. To bring the bot back, remove `suspend` in `values.yaml`.

New bots, for information:

| Crop | Weather (t) | Greenness (t) |
|---|---|---|
| Wheat | +0.25 (1.53) | +0.41 (2.48) |
| Sugar cane | +0.33 (1.98) | −0.19 (−1.05) |
| Corn | −0.05 (−0.32) | +0.00 (0.02) |
| Soybeans | −0.09 (−0.51) | +0.13 (0.72) |

Wheat greenness is the best of eight, which is about what one lucky draw looks
like. It is not a reason to build a wheat-only bot.

The coffee and cocoa figures in `utils/satellite/truth/production.csv` were checked
against FAO's year-on-year changes (Brazil +0.97, Vietnam +0.67, West African
cocoa +0.63 one year shifted). The cattle figures are still unverified.

## 6. Volatility sizing

Each bot's backtest at full size and sized to 20% volatility:

| Bot | Alpha/yr, full → sized | t, full → sized | Max DD, full → sized |
|---|---|---|---|
| SatCoffeeBrazilBot | +20.4% → +15.1% | 2.00 → 2.30 | −35% → −23% |
| SatShipsBot | +6.1% → +1.4% | 0.70 → 0.32 | −32% → −21% |
| SatGasBot | +11.4% → +3.3% | 1.38 → 0.98 | −64% → −33% |
| SatAlmondBot (suspended) | +3.4% → +1.8% | 0.90 → 0.59 | −43% → −38% |
| SatCattleBot | +5.9% → +2.3% | 1.11 → 0.73 | −48% → −36% |
| SatCocoaBot | +8.8% → +5.8% | 2.12 → 1.90 | −52% → −47% |
| SatCoffeeVietnamBot (suspended) | +5.4% → +3.1% | 2.24 → 2.13 | −9% → −6% |
| SatOutageBot | +2.1% → +3.0% | 0.28 → 0.66 | −44% → −26% |

Every worst drop shrinks. Alpha shrinks too in seven of eight, mostly because the
positions are smaller. It is risk control, not an improvement in the signals: t is
lower for five and higher for three.

## Data added

| Source | Used for | Delay assumed | Job |
|---|---|---|---|
| NASA POWER, four crop belts | SatCropBot | 4 days | `satweathersnapshot`, Mondays and Fridays |
| NOAA STAR greenness (SMN) | SatVegBot | 14 days | `satvegsnapshot`, Mondays |
| EIA weekly storage | SatGasStorageBot | 7 days | `sateiasnapshot`, Thursdays and Fridays |
| Google News headlines | outage veto, live only | none | inside the bot |
