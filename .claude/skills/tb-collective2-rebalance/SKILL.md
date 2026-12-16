---
name: tb-collective2-rebalance
description: Manually rebalance the Collective2 strategy (All-Weather Alpha, 158349932) in WebTrader with the Playwright browser - compute the orders, place them, verify. Use when asked to rebalance, sync or check "collective2" / "collectiv2" / C2.
---

# Rebalance Collective2 by hand

C2's API cannot submit orders on the free plan. **You place the orders yourself in
WebTrader with `mcp__playwright__*`.** Do not submit through the API and do not hand
the order list to the user as the result (the user's rule, 2026-12-14). API *reads*
are fine and are how you verify. A request to rebalance is authorisation to place
the computed orders; ask only if they look wrong (see Stop).

## 1. Compute (read-only)

Usually a minute or two, but the single node can make `kubectl exec` take minutes
while bots are running (85 s for one query on 2026-12-14). Give it time.

```bash
date -u   # Mondays: GoldenButterflyMomBot runs 14:00 UTC, logs up to ~15 min later
PYTHONPATH=. uv run python .claude/skills/tb-collective2-rebalance/targets.py
```

- Orders listed: go on. "No orders needed": say so and finish.
- Check the printed last-run times. A source bot that has missed its schedule
  means the target is stale: report it before trading on it.
- On a Monday before GoldenButterfly has logged today's run, you may place orders
  in symbols outside its universe (`UNIVERSE` in `goldenbutterflymombot.py`, plus
  SHV), then rerun this for the rest.

**Stop and ask** if it wants to liquidate most of the book, the buys exceed
available cash, or a bot book or price is missing.

## 2. Sign in

Open `https://collective2.com/webtrader/158349932` in your **own new tab**. If it
lands on `/securelogin/`, click `#showEmailPasswordBtn`, ask the user to sign in
in that window (no credentials are stored), then wait in the same turn:

```js
async (page) => {
  await page.bringToFront();
  await page.waitForURL(u => u.href.includes('/webtrader/'), {timeout: 600000});
  return page.url();
}
```

## 3. Place

`browser_run_code_unsafe` with `filename: ".playwright-mcp/c2_orders.js"` (written
by step 1). It checks the order summary line before every click and stops on the
first surprise. After a stop, rerun step 1: it nets working orders, so only the
missing ones are listed. Never replay an old file or click Place again by hand
without doing that.

WebTrader notes: the trade form is in an iframe; symbol, side and quantity fields
have hidden duplicates; a hidden or minimised window stalls clicks (use `focus()` /
`dispatchEvent('click')`). Placing needs no confirmation dialog.

## 4. Verify

Rerun step 1. Every order must appear as `WORKING`, with no duplicates and
"No orders needed". Before the 14:30 UTC open (13:30 during US summer time) they
queue as day market orders; after the open, check positions instead.

Report: orders placed, whether they are working or filled, and cash afterwards.

## Do not

- Unsuspend `livetrade-collective2-xauzerifine`: it immediately runs the missed
  schedule and submits on top of your orders.
- Run that copier as a job, even with `LIVETRADE_DRY_RUN=true`, while orders are
  working: a dry run still **cancels** them.
- Copy share counts from `manual_portfolio` or the Telegram message: that is a
  virtual book, not the C2 account.
- `pkill -f` anything: it kills your own shell. Kill explicit PIDs.
