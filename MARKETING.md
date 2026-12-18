The decisive finding
Gold went nowhere over this period (GLD −0.85%). So XAUZenbotTreeBot's 16.7% CAGR is not gold beta — its beta to gold is 0.14. Its alpha is positive against every benchmark I can construct:

XAUZenbotTreeBot vs corr beta alpha (ann.) t
GLD 0.28 0.14 +17.0% 0.99
Gold futures 0.14 0.06 +16.9% 0.96
FTWD −0.11 −0.14 +20.2% 1.14
QQQ 0.06 0.05 +15.5% 0.87
SPY 0.13 0.15 +14.3% 0.81
Positive against all five, in a flat gold market, with near-zero beta to everything. That's the only thing in the fleet that looks like genuine skill rather than repackaged index exposure.

Ranking by potential

1. XAUZenbotTreeBot — clear first. Everything above, plus max DD −4.5% (Calmar 3.70), 20 real trades, and the best recent form in the fleet (+7.5pp vs QQQ over the last 60 days). The scaling headroom is the key part: it's out of the market 92% of days, so you can increase size or exposure without touching the signal. Caveat: t ≈ 1.0 over 140 days — it needs roughly 2–3× more data to reach significance.

2. KronosTraderBot — the best risk container. 729 trades in just 76 days, max DD −1.61%, vol 5.2%, beta 0.10–0.21. Alpha is ~0, so there's no edge yet. But two things make it interesting: it's the only genuinely active bot that's positive in its second half against both QQQ and SPY, and its risk profile means that if alpha does turn positive you could run it at 3–4× and still have a smaller drawdown than SPY. It's also the youngest — give it runway.

3. EarningsInsiderTiltBot — the best candidate for iteration. 1,179 trades, 0% flat days (real continuous exposure), Sortino 1.66, max DD −4.84%, Calmar 3.90, highest daily win rate in the fleet (45.9%). Alpha is −1.0% vs SPY with t = −0.07, i.e. indistinguishable from beta — not losing, just not winning. Its value is breadth: with that many trades, alpha estimates converge fastest and small per-trade improvements compound. If you want something to actively work on, this one gives you the most signal per week of effort.

Retail / Copier candidate: InstitutionalFlowBot — honest retail framing:
- **Strategy classification:** Describe it as "large-cap momentum with a trend filter" (top 20 of S&P 100, weekly rebalance).
- **Data inputs:** Plainly state that it uses price and volume only — no 13F, dark-pool, ETF-flow, or options-flow data. The bot name, DB name, and schedule stay as `InstitutionalFlowBot` so historical tracking and database records are not orphaned.
- **Live copier note:** Gate-off periods are 100% cash (SHV) and look idle on copy platforms (eToro, MT5, Collective2). When QQQ is below its 200-day MA, the bot sits completely in cash, which can make it appear frozen to retail subscribers unless communicated in advance.
- **Statistical bar:** Low beta (~0.4) and positive alpha vs QQQ in both halves (+9.3% in H2), but out-of-sample t = 1.52, so it remains strictly unproven (does not clear t ≥ 2).

Watch but don't scale: TARegimeAdaptiveBot. It has the highest positive t-stat in the fleet (1.70, +15.2% vs QQQ) — closest thing to significance you have. But that's 4 trades. Four bets. It's either real regime timing or luck, and nothing in the data can separate those yet.

Kill list. EURUSDTreeBot is now clearly dead — it has negative alpha against EURUSD itself (t = −1.26), so it's not an FX edge, it's just losing. Same for SynthesizedHyperConvexityBot (−26%), GptBasedStrategyBTCTabased (−28%, frozen since April), DeepSeekToolBot (−14%), SqueezeMomentumBot. Also note XAUSyntheticMetalTreeBot is not a second XAUZenbot — its gold alpha is only +5.8% (t 0.24) and it's negative vs SPY.

Two things that would actually raise your confidence
The reason everything reads n.s. is sample size — 76 to 141 days. The fleet has been dead for 5 weeks, which is 5 weeks of statistical power you didn't accumulate. Restarting it is the single highest-value action for answering this question properly, and that needs the numpy commit pushed.

Second: the site only benchmarks against SPY/QQQ/FTWD, which is why the gold test above isn't visible anywhere in your UI. I'd add GLD and BTC-USD as benchmark series in portfolio_worth so the generator measures asset-class alpha the same way I just did by hand. Want me to wire that in?


---

## Meta ads for ai-investing-bots.com: numbers as of 16 Dec 2026

Account 929229471945003, campaign 120253316133800374 (`aiinvesting | trial leads | US | 2026-12`),
EUR 10/day, US only. Launched 14 Dec. 16 Dec is a partial day.

| Ad | Ad ID | Spend | Impressions | Clicks | CTR (all) | Link clicks | Link CTR |
|---|---|---|---|---|---|---|---|
| ad1 gold | 120253317974460374 | EUR 10.75 | 124 | 13 | 10.5% | 12 | 9.7% |
| ad2 blend | 120253317974700374 | EUR 7.22 | 83 | 3 | 3.6% | 1 | 1.2% |
| ad3 research | 120253317974850374 | EUR 14.47 | 190 | 14 | 7.4% | 9 | 4.7% |
| **Total** | | **EUR 32.44** | **397** | **30** | **7.6%** | **22** | **5.5%** |

| Day | Spend | Impressions | CTR (all) | Link CTR |
|---|---|---|---|---|
| 14 Dec | EUR 7.88 | 98 | 13.3% | 11.2% |
| 15 Dec | EUR 14.76 | 184 | 7.6% | 5.4% |
| 16 Dec (until the pause) | EUR 9.81 | 116 | 2.6% | 0.9% |

Final campaign total after the pause: EUR 32.45, 398 impressions, 30 clicks (7.5% CTR),
22 link clicks, 1 landing page view, 0 leads. The per-ad table was read shortly before.

- Cost per link click about EUR 1.47, CPM about EUR 82.
- Meta recorded **1 landing page view from 22 link clicks and 0 leads**. The trial page's pixel
  only loads after the visitor presses "Allow" on the cookie banner, so Meta misses everyone
  else. Actual signups in the funnel backend were not checked.
- Sample is too small to judge single ads or the day-to-day drop.

**Changed 16 Dec:** switched to a Meta instant form (leads counted inside Meta, no pixel).

- Old campaign 120253316133800374 (website, optimised on pixel Lead): **paused**.
- New campaign 120253345491370374 `aiinvesting | instant form | US | 2026-12`, EUR 10/day, US,
  no Audience Network. A new campaign was needed: Meta refused a second optimisation goal
  inside the old campaign budget.
- Ad set 120253345491710374. Ads: gold 120253345494680374, blend 120253345494670374,
  research 120253345494750374 (same images and text as above). All three passed Meta review
  and are active.
- First results, 16 Dec about 10:13 UTC (partial day): EUR 0.65, 7 impressions, 0 clicks,
  0 leads (gold 0 impressions, blend 2, research 5). Too early to read anything.
- Instant form 1127017536872657 `aiinvesting trial | US | 2026-12` on the DataFortress page.
- **Leads do not reach the funnel backend.** Read them in Business Suite > Leads Center, or
  "Download" on the Instant Forms page. Meta keeps them for a limited time (about 90 days).

## Investor cold email (Harvey): as of 16 Dec 2026

Campaigns 28 (family office), 29 (multi family office) and 30 (private investment firm).

| Drafts | Count |
|---|---|
| Sent (all on 14 Dec) | 3 |
| Approved, not sent | 111 |
| Waiting for manual review | 11 |
| Rejected | 1 |

- All Harvey campaigns by UTC day: 48 emails on 14 Dec, 0 on 15 Dec, 10 on 16 Dec so far.
  The 16 Dec emails all came from campaigns 1 and 2, none from the investor campaigns.
- On 15 Dec the bounce brake was pausing sends. The scheduled job sent again on 16 Dec.
- The extra send scripts on the local PC (hourly loop, one-off send) are no longer running.
- Why the approved investor drafts get no send slot has not been checked.

## Ad check log

### 2026-12-18
- Numbers (30d): Meta €57.20, Meta says 2 instant-form leads.
- Observed: Instant form €12.37 per lead; second lead arrived. Form leads not read this time.
- Changed: instant form budget €3 to €5/day. It is the only active aiinvesting campaign.
- Next check: Are the instant-form leads real people who reply? Compare cost per lead with the site trial form.

### 2026-12-17
- Numbers (30d): Meta €43.40, Meta says 1 lead, 1 ad trial signup plus 1 instant-form lead.
- Observed: Instant-form leads stay in Meta; download them from the leads centre.
- Changed: instant form campaign €10 to €3/day. Trial campaign stays paused.
- Next check: Are the instant-form leads real people who reply? Compare cost per lead with the site trial form.
