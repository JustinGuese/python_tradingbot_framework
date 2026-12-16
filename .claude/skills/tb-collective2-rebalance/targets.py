"""Compute the whole-share orders that bring the C2 strategy to target. Never trades.

    PYTHONPATH=. uv run python .claude/skills/tb-collective2-rebalance/targets.py

Runs the real LiveTradeCopier on: bot books from the prod `bots` table, config from
the suspended copier CronJob, live C2 equity/positions, yfinance prices. Working
orders are netted into positions, so only what is still missing gets listed.
Writes .playwright-mcp/c2_orders.js, which places exactly those orders in WebTrader.
"""

import base64
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

NS = "tradingbots-2025"
CRONJOB = "livetrade-collective2-xauzerifine"
ROOT = Path(__file__).resolve().parents[3]


def kubectl(*args: str) -> str:
    # -n goes first: after `exec ... --` it would be handed to the command in the pod.
    return subprocess.run(["kubectl", "-n", NS, *args], check=True, capture_output=True, text=True, timeout=400).stdout


spec = json.loads(kubectl("get", "cronjob", CRONJOB, "-o", "json"))
for e in spec["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]:
    if "value" in e and e["name"].startswith(("LIVETRADE_", "COLLECTIVE2_")):
        os.environ[e["name"]] = e["value"]
secret = kubectl("get", "secret", "tradingbot-secrets", "-o", "jsonpath={.data.COLLECTIVE2_API_KEY}")
os.environ.update(LIVETRADE_DRY_RUN="true", LIVETRADE_MIN_AFTER_OPEN="-900")
# db.py wants a URI at import time; no connection is ever opened.
os.environ["POSTGRES_URI"] = "x:x@localhost:5432/x"

sys.path.insert(0, str(ROOT))
import yfinance as yf  # noqa: E402

from tradingbot.livetrade.collective2 import Collective2Broker  # noqa: E402
from tradingbot.livetrade.copier import LiveTradeCopier  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(message)s")
for name in ("httpx", "yfinance"):
    logging.getLogger(name).setLevel(logging.WARNING)

weights = json.loads(os.environ["LIVETRADE_BOT_WEIGHTS"])
system_id = os.environ["COLLECTIVE2_SYSTEM_ID"]
names = ",".join(f"'{n}'" for n in weights)
pod = next(p for p in kubectl("get", "pods", "-o", "name").split() if "psql" in p)


def sql(query: str) -> str:
    return kubectl("exec", pod.split("/")[1], "--", "psql", "-U", "postgres", "-d", "postgres", "-At", "-c", query)


books = json.loads(sql(f"select json_object_agg(name, portfolio) from bots where name in ({names})"))
print("Last successful run per source bot (UTC):")
print(sql(f"select bot_name, max(start_time) from run_logs where success and bot_name in ({names}) group by 1"))

prices: dict[str, float] = {}


def price(symbol: str) -> float:
    if symbol not in prices:
        prices[symbol] = float(yf.Ticker(symbol).history(period="5d")["Close"].dropna().iloc[-1])
    return prices[symbol]


broker = Collective2Broker(base64.b64decode(secret).decode(), system_id)
held = broker.get_positions()
working = broker.get_active_orders()
effective = dict(held)
for order in working:
    symbol = order["C2Symbol"]["FullSymbol"]
    sign = {"1": 1, "2": -1}[str(order["Side"])]
    effective[symbol] = effective.get(symbol, 0.0) + sign * float(order["OrderQuantity"])
    print(f"WORKING {'BUY' if sign > 0 else 'SELL'} {order['OrderQuantity']} {symbol}")

equity = broker.get_total_equity()
broker.get_total_equity = lambda: equity
broker.get_positions = lambda: {s: q for s, q in effective.items() if q}
broker.get_latest_price = price
# The real method DELETES every working order, even in a dry run.
broker.cancel_open_orders = lambda: 0


def refuse(*_args, **_kwargs):
    raise RuntimeError("targets.py must never submit an order")


broker.place_order = refuse


class Repo:
    """Books as stored. Bot runs and the worth job have already applied splits."""

    def apply_splits(self, _name):
        pass

    def read_portfolio(self, name):
        return dict(books[name]) if name in books else None


class Prices:
    def get_latest_prices_batch(self, symbols):
        return {s: price(s) for s in symbols}


copier = LiveTradeCopier(
    broker=broker,
    bot_weights=weights,
    min_order_usd=float(os.environ["LIVETRADE_MIN_ORDER_USD"]),
    dry_run=True,
    portfolio_fraction=float(os.environ.get("LIVETRADE_PORTFOLIO_FRACTION", "1")),
)
copier.bot_repo, copier.data_service = Repo(), Prices()
planned: list[list[dict]] = []
copier._execute_orders = planned.append
copier.sync()
if not planned:
    sys.exit("Copier aborted before sizing orders; see the log above.")

orders = []
for o in sorted(planned[0], key=lambda o: o["side"] != "SELL"):
    qty = round(o["quantity"])  # same rounding as Collective2Broker.place_order
    if o["side"] not in ("BUY", "SELL"):
        sys.exit(f"Unexpected side {o['side']} on a long-only strategy: {o}")
    if qty:
        orders.append([o["symbol"], o["side"], qty])

invested = sum(q * price(s) for s, q in effective.items() if q)
net_buys = sum((1 if side == "BUY" else -1) * qty * price(s) for s, side, qty in orders)
print(f"\nEquity ${equity:,.0f} | cash after orders ~${equity - invested - net_buys:,.0f}")
for symbol, side, qty in orders:
    print(f"ORDER {side} {qty} {symbol} (~${qty * price(symbol):,.0f})")
if not orders:
    print("No orders needed.")

out = ROOT / ".playwright-mcp" / "c2_orders.js"
out.unlink(missing_ok=True)  # a stale file must never be replayed
if orders:
    template = (Path(__file__).parent / "place_orders.js").read_text()
    out.parent.mkdir(exist_ok=True)
    out.write_text(
        template.replace("__ORDERS__", json.dumps(orders))
        .replace("__WORKING__", str(len(working)))
        .replace("__STRATEGY__", system_id)
    )
    print(f"Wrote {out.relative_to(ROOT)}")
