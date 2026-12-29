# Satellite outage alerts for fertilizer stocks — negative result, 2026-12-29

**Not built.** Even assuming every outage is known before the news, trading CF
and NTR on it shows no reliable alpha against QQQ, and free satellite data
detects only the large shutdowns.

## Trading test (2022-01 → 2026-12)

Six events: EU gas cuts (2022-08-23), Achema (2022-09-01), Egypt gas halt
(2025-06-13), Nutrien Trinidad (2025-10-23), CF Yazoo City (2025-11-05), Qatar
(2026-03-02). Long CF+NTR when a rival stops, short the owner when its own plant
stops, exit 10 trading days after the news, 5 bps per unit of turnover.
In the market about 5% of days; idle cash earns 0 here.

| Entry | Alpha/yr vs QQQ | t | Beta | Corr | Max DD | Raw return/yr |
|---|---|---|---|---|---|---|
| 5 days before the news | +3.8% | 0.83 | -0.01 | -0.03 | -20% | +3.1% |
| 1 day before | +3.6% | 0.81 | -0.01 | -0.03 | -20% | +3.0% |
| At the news-day close | +1.4% | 0.34 | -0.01 | -0.03 | -23% | +0.9% |

Over the same window QQQ returned +71%. Holding CF: alpha +15.1% (t 0.89);
holding NTR: -0.1% (t -0.01).

Why the best row is still too kind:
- It leans on Qatar (+17.6% abnormal). Without it the mean per event is -1.5%.
- Entering 5 days before Qatar is before the war that caused the halt.
- Entering before the Yazoo City fire means predicting an accident.

## Detection test (7 outage sites, 6 methods)

AUC = chance that a normal image reads higher than an outage image (0.5 = coin
flip). "Clear" = AUC ≥ 0.7 and placebo p ≤ 0.05 against same-length windows at
the same site. Placebo p could not be computed for the two long outages
(Trinidad, Yazoo City).

| Data and method | Mean AUC | Clear detections |
|---|---|---|
| Sentinel-5P NO2, 15 km core minus ring | 0.62 | 2 |
| Sentinel-2 heat, loose rule | 0.52 | 2 (one may be roofs) |
| Sentinel-2 heat, strict rule | 0.46 | 1 |
| Sentinel-2 steam plumes (4 sites) | 0.44 | 0 |
| Sentinel-2 heat, static pixels removed (2 variants) | 0.39–0.40 | 0 |

About 40 tests were run, so a couple of hits can be chance. Control sites also
crossed the thresholds, which points at seasonality.

NO2 season check (core minus ring, ×1e-6 mol/m²):

| Site | During outage | Comparison |
|---|---|---|
| Mesaieed, Qatar | 22 | 55 (same weeks 2025) |
| Ras Laffan, Qatar | 25 | 62 (same weeks 2025) |
| Abu Qir, Egypt | 9 | 14 (30 days before and after) |
| Puławy, Poland | 5 | 5 (same weeks 2021) |
| Jonava, Lithuania | 2 | 1 (same weeks 2021) |
| Yazoo City, US | 0 | 1 (year before) |
| Point Lisas, Trinidad | 15 | 13 (same weeks 2026, after closure), 20 (Jan–Oct 2025) |

So NO2 sees big industrial areas stopping, not a single mid-size plant. Those
areas also hold other emitters, and only whole-outage averages were compared, so
timely alerting is untested.

## First pass: can plant heat be seen at all? (2025)

Strict flame rule, 3×3 km box: 12 ammonia plant sites showed a hot pixel in
7–100% of clear images (median 1–9 pixels per hit), Berlin city centre in 89%
(5.5), farmland in 4% (1), and the Ras Laffan gas flares in 100% (137).

## Limits

- Six events, some overlapping (EU gas cuts and Achema).
- Site coordinates are approximate. Outage end dates for Qatar, Puławy and
  Achema are approximations.
- Landsat thermal (requester-pays) was not tested.

## Reproduce

Scripts in `scripts/onetime_satellite_outages/` need `rasterio mgrs numpy pandas
requests pillow`. Run them from an empty data directory:
`scan_heat.py`, `fetch_s2.py`, `fetch_no2.py`, `score.py`, then
`trade.py prices.csv`. `prices.csv` is daily closes with columns
`date,CF,NTR,QQQ`; the run used IBKR data, which is not committed.

Event sources:
[Egypt](https://egyptoil-gas.com/news/egypt-resumes-natural-gas-supply-to-factories-after-disruption-linked-to-israel-iran-tensions/),
[Trinidad](https://www.nutrien.com/news/press-releases/nutrien-commences-a-controlled-shut-down-of-its-trinidad-nitrogen-operations-1735),
[Qatar](https://www.arabnews.com/node/2635105/amp),
[Poland](https://icis.com/explore/resources/news/2022/08/23/10798349/poland-s-azoty-stops-capro-pa6-nitrogen-ferts-production-on-gas-pricing),
[Lithuania](https://en.wikipedia.org/wiki/Achema),
[Yazoo City](https://ir.cfindustries.com/Investors/news/news-details/2026/CF-Industries-Holdings-Inc--Reports-Full-Year-2025-Net-Earnings-of-1-46-Billion-Adjusted-EBITDA-of-2-89-Billion/default.aspx).
