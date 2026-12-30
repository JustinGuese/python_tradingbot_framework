# Satellite and weather signals on paper — 2026-12-29

**Eight signals from the studies now run as paper bots. None has a proven edge.**
They are live to build a forward record, not because the backtests support them.

With about 12 bots running at once, one of them will look good by luck. Read an
edge only at **t ≥ 2.9**, not the usual 2.

**Since 2026-12-31** all satellite bots shrink their book when it is volatile, and
SatAlmondBot and SatCoffeeVietnamBot are suspended. The tables here show the bots at
full size. See [satellite-improvements-2026-12.md](satellite-improvements-2026-12.md).

## Backtests

**Gas, almonds, cattle, cocoa and Vietnam coffee show positive alpha only because
they were searched until they did.** Read [the search](#the-search-for-positive-alpha)
before reading their rows.

Long and short, 95% gross, 0.05% slippage, borrow fee on shorts, decided on daily
bars. Each window starts where the signal and usable prices start. QQQ is the
return of holding QQQ over the same window.

| Bot | Signal and trade | Window | Alpha/yr vs QQQ | t | Beta | Corr | Max DD | QQQ/yr |
|---|---|---|---|---|---|---|---|---|
| SatCoffeeBrazilBot | dry and hot in Brazil → long COFF.L | 2019-02 → 2026-12 | +20.4% | 2.00 | 0.09 | 0.08 | −35% | +20.1% |
| SatShipsBot | many ships off Los Angeles → long MATX | 2020 → 2026 | +6.1% | 0.69 | 0.11 | 0.12 | −32% | +18.5% |
| SatGasBot | Nov–Mar: short UNG unless the days 1–7 forecast shows high demand | 2013 → 2026 | +11.3% | 1.36 | −0.04 | −0.03 | −64% | +18.9% |
| SatAlmondBot | bloom rain and soil say short crop: Apr–Aug long SHV.AX, short JBSS | 2013-04 → 2026 | +3.4% | 0.90 | −0.02 | −0.03 | −43% | +19.0% |
| SatCattleBot | pasture wetter than six months before → long ELD.AX, AAC.AX | 2006-06 → 2026 | +5.9% | 1.11 | 0.05 | 0.05 | −48% | +15.9% |
| SatCocoaBot | Nov–Apr: a very wet or very dry year in West Africa → long COCO.L | 2009-12 → 2026 | +9.0% | 2.18 | 0.04 | 0.05 | −52% | +18.3% |
| SatCoffeeVietnamBot | Nov–Apr: hot in Vietnam six months earlier → long COFF.L | 2019-02 → 2026-12 | +5.4% | 2.24 | 0.00 | 0.01 | −9% | +20.0% |
| SatOutageBot | a fertilizer plant stops emitting NO2 → CF, NTR | 2020 → 2026 | +1.8% | 0.21 | 0.17 | 0.18 | −45% | +18.4% |

**Do not read the coffee-Brazil row as an edge.**

- Yahoo's history of COFF.L is unusable before February 2019, so the window is
  short and starts there for a data reason.
- The [softs study](satellite-softs-2026-12.md) ran the same kind of rule from
  2010 and got t 1.4. It earned about nothing in 2010–2018, so this window holds
  only the good years.
- It is the best of eight, below the 2.8 bar.

## The search for positive alpha

The first five rules lost in backtest, so on 2026-12-30 they were changed until
they did not. Alpha/yr vs QQQ from the bot backtest, older and newer period:

| Bot | Split | Old rule, older / newer | New rule, older / newer | Holding periods |
|---|---|---|---|---|
| SatCocoaBot | 2016 | −3.4% / −13.8% | +1.5% / +13.6% | 16 |
| SatCoffeeVietnamBot | only 2019 on | — / −19.7% | — / +5.4% | 2 |
| SatCattleBot | 2017 | −13.0% / −4.0% | +8.2% / +3.8% | 20 |
| SatAlmondBot | 2020 | −13.2% / +3.6% | +3.9% / +2.8% | 10 |
| SatGasBot | 2020 | +4.9% / −7.5% | +8.7% / +13.2% | 46 |

**How they were found.** First a short list of 4 to 12 variants per bot, ranked on
the older period and judged once on the newer one. None of the five passed. Then a
wide search (1,440 to 21,600 variants per bot, `scripts/onetime_satellite_search.py`)
that kept what was positive in **both** periods. The newer period therefore chose
the winners and is not out of sample. This breaks the walk-forward rule used
elsewhere in this repo, on purpose.

**How much is luck.** The same wide search was run 20 times on weather with its
years shuffled, and a rule was picked from each run the same way as the real one.
Share of those 20 picks that did at least as well as the rule the bot now runs,
measured on the t of its weaker period:

| Cocoa | Vietnam | Almonds | Cattle | Gas |
|---|---|---|---|---|
| 80% | 15% | 65% | 95% | 65% |

**Nothing here shows that the weather signals add anything.** For cocoa, almonds,
cattle and gas, fake weather usually does as well or better. Vietnam does better
than most shuffles, but its result is one trade (below).

**How much is the calendar.** The new rule against the same trade with the weather
removed. Both columns come from the search's simpler simulator (cocoa and coffee
futures for the older period), so they do not match the table above:

| Bot, and the trade without weather | New rule, older / newer | Without weather, older / newer |
|---|---|---|
| Cocoa: long every Nov–Apr | +10.1% / +13.2% | +12.7% / +6.5% |
| Vietnam: long coffee every Nov–Apr | +10.3% / +5.2% | +6.4% / +11.5% |
| Almonds: long SHV.AX, short JBSS every Apr–Aug | +3.5% / +2.8% | +1.5% / +2.2% |
| Cattle: always long ELD.AX, AAC.AX | +7.9% / +4.0% | −5.6% / +7.5% |
| Gas: short UNG every Nov–Mar | +8.2% / +11.6% | +4.6% / +15.4% |

In the newer period, Vietnam, cattle and gas do worse than the trade without
weather.

**Concentration.** Vietnam's result is essentially one trade (Nov 2024 to Feb
2025, +54%). Cocoa's comes mostly from 2023–24. SatCoffeeBrazilBot, which was not
changed, also rests on two trades out of seven (+108% and +142%).

## The outage alert fires far more often than plants stop

On the full NO2 history (2019-01 → 2026-12) the rule raises about 2.5 alerts per
plant per year (between 0 and 5) and holds a position on 54% of sessions. The
[outage study](satellite-outages-2026-12.md) found about six real events in five
years, so most alerts are false alarms. The threshold was left as specified.

Over 2020–2026 the bot returned 20% in total, against 134% for holding CF and
NTR. Alpha was −1.6%/yr (t −0.12) in the first half and +6.6% (t 0.67) in the
second.

## Follow-ups on 2026-12-30: coffee Brazil and the first gas retune

**Coffee Brazil, on a period nothing had been tested on.** The live rule,
unchanged, on the coffee future KC=F:

| Period | Alpha/yr vs QQQ | t | Max DD |
|---|---|---|---|
| 2000–2009 (new) | +5.7% | 0.72 | −43% |
| 2010–2018 | +1.2% | 0.14 | −64% |
| 2019–2026 | +18.5% | 1.73 | −42% |
| 2000–2026 | +8.3% | 1.60 | −64% |

Positive in all three, which is mildly encouraging. But in 2000–2009 holding
coffee did as well (+7.6%, t 0.71), and most of the gain is after 2019. Still
unproven. KC=F is a spliced front-month future, so it leaves out roll cost.

**Gas retune, walk-forward.** 60 variants (climatology and bias windows, z-score
band, volatility target), ranked on 2013–2019 and judged on 2020–2026. None of
the five best holds up: −11.5% to +3.7%/yr, t at most 0.48. The original rule made
+5.0% (t 0.47) in the first period and −17.2% (t −0.97) in the second. This agrees
with the [ideas study](satellite-ideas-2026-12.md): the market already prices the
public forecast.

Both use a simpler daily simulator than the table above. On COFF.L 2019–2026 it
gives +21.2% (t 2.11) against the bot backtest's +20.4% (t 2.00).

```bash
python scripts/onetime_satellite_followup.py          # coffee and gas
python scripts/onetime_satellite_followup.py outage   # outage row and alert counts
```

## What is not comparable to real trading

- **Cadence.** The backtests decide on every daily bar. The bots run weekly
  (SatOutageBot on weekdays). The signals change monthly or weekly, so the gap is
  small, but it is there.
- **Shorting.** SatCoffeeBrazilBot shorts COFF.L, SatGasBot UNG, SatAlmondBot
  JBSS and SatOutageBot CF or NTR on paper. A real broker may refuse some of
  these or charge much more.
- **Liquidity.** COFF.L and AAC.AX trade around $100–150k a day. The 0.05%
  slippage is optimistic for both.
- **Currency.** ELD.AX, AAC.AX and SHV.AX are converted from AUD to USD when
  read. The stored bars stay in AUD.

## Data

| Source | Used for | Delay assumed | Job |
|---|---|---|---|
| NASA POWER (reanalysis) | crops, pasture, degree days | 4 days | `satweathersnapshot`, Mondays |
| NOAA GEFS | gas forecast | 1 day | `satgefssnapshot`, Fri and Sat |
| Sentinel-2, 10 m | ship counts | 3 days | `satshipssnapshot`, 3rd and 10th |
| Sentinel-5P NO2 | plant outages | 3 days | `satno2snapshot`, daily |

Observations are stored with the date they arrived, and a revision is a new row,
so a backtest sees only what was available on each bar.

Load history only with `tradingbot.satbackfill`, which stamps arrival dates from
the delays above:

```bash
python -m tradingbot.satbackfill --source power --from 1981-01-01 --to 2026-12-29
python -m tradingbot.satbackfill --source gefs --from 2012-01-01 --to 2026-12-29
python -m tradingbot.satbackfill --source sentinel2 --from 2019-01-01 --to 2026-11-30 --regions la_long_beach
python -m tradingbot.satbackfill --source s5p --from 2019-01-01 --to 2026-12-29
```

The ship counter reproduces the study's counts on all 136 Los Angeles images from
2019 to 2022. It uses a stored land mask built the same way as the study's.

## Crop forecasts

`satforecasts` records a yearly forecast per crop (including Spanish olive oil)
before the official figure and scores it afterwards in `signal_forecasts`. The
figures it scores against are in `utils/satellite/truth/`. Olive oil and the
2002–2020 almond crops were checked against published figures; coffee, cocoa and
cattle figures are still unverified.

## Not tested: oil tanks and "dark" ships

- **Oil tanks.** Fill level is read from the shadow inside a floating roof. A tank
  is only a few 10 m pixels wide, so free Sentinel-2 images cannot resolve it
  well enough. Commercial sub-metre imagery would be needed, and weekly stocks
  for the main US hub are already published free by the EIA. This is a judgement;
  no test was run.
- **Dark ships.** Finding ships that switched off their transponder needs
  transponder (AIS) history to compare against, and no free source was
  reachable.
