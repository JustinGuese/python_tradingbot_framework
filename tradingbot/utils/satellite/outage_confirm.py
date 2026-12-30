"""NO2 outage alerts that had to persist, plus a news veto for live entries.

Spec: docs/backtests/satellite-improvements-spec-2026-12.md. ``CONFIRM_DAYS`` was
chosen on detection only (scripts/onetime_satellite_improvements.py outage).
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping
from datetime import date

import pandas as pd
import requests

from tradingbot.utils.satellite import rules, store

logger = logging.getLogger(__name__)

CONFIRM_DAYS = 14
CONFIRM_SLACK_DAYS = 14  # the confirming reading may arrive this much later (clouds)

SITE_NEWS_QUERY: dict[str, str] = {
    "PointLisas": '"Point Lisas" ammonia plant',
    "Mesaieed": "QAFCO Mesaieed fertiliser plant",
    "RasLaffan": "Ras Laffan ammonia plant",
    "AbuQir": '"Abu Qir Fertilizers" plant',
    "Pulawy": '"Azoty Pulawy" plant',
    "Jonava": "Achema Jonava fertiliser plant",
    "Yazoo": '"Yazoo City" CF Industries plant',
}
VETO_SOURCE = "news_veto"  # a veto is remembered, so a later run cannot undo it
NEWS_URL = "https://news.google.com/rss/search"
MAX_HEADLINES = 12

VETO_PROMPT = (
    "You check whether a fertiliser plant has really stopped unexpectedly. You get recent news headlines. "
    "Answer with exactly one word. Answer VETO only if a headline shows that this plant is running normally, "
    "or that its stop was planned maintenance announced in advance. Answer TRADE in every other case, "
    "including when the headlines say nothing about it."
)


def confirmed_alerts(series: pd.Series | None, as_of=None, *, days: int = CONFIRM_DAYS) -> list[date]:
    """Dates on which an alert was still true ``days`` after it first fired."""
    alerts = rules.detect_outage_alerts(series, as_of=as_of)
    if days <= 0:
        return alerts
    dates, condition = rules.outage_condition(series, as_of=as_of)
    confirmed: list[date] = []
    for alert in alerts:
        later = next(
            ((d, c) for d, c in zip(dates, condition, strict=True) if c is not None and (d - alert).days >= days),
            None,
        )
        if later and later[1] and (later[0] - alert).days <= days + CONFIRM_SLACK_DAYS:
            confirmed.append(later[0])
    return confirmed


def active_sites(data: Mapping[str, pd.Series], as_of, *, days: int = CONFIRM_DAYS) -> dict[str, date] | None:
    """Site -> date of its confirmed alert still inside the holding window; None without any data."""
    as_of_ts = rules._as_of_ts(as_of)
    any_data = False
    active: dict[str, date] = {}
    for site in rules.OUTAGE_SITES:
        series = rules._get_series(data, site, rules.OUTAGE_NO2_VARIABLE, as_of=as_of_ts)
        if series.empty:
            continue
        any_data = True
        held = [
            d
            for d in confirmed_alerts(series, as_of=as_of_ts, days=days)
            if 0 <= rules.sessions_between(d, as_of_ts.date()) < rules.OUTAGE_HOLD_SESSIONS
        ]
        if held:
            active[site] = held[-1]
    return active if any_data else None


def site_legs(site: str) -> dict[str, float]:
    """What an outage at ``site`` means: long the rivals, or short the owner."""
    if site in rules.OUTAGE_OWN_SITES:
        return {rules.OUTAGE_OWN_SITES[site]: -1.0}
    return dict(rules.OUTAGE_RIVAL_WEIGHTS)


def weights_for(sites: Iterable[str]) -> dict[str, float]:
    raw: dict[str, float] = {}
    for site in sites:
        for sym, w in site_legs(site).items():
            raw[sym] = raw.get(sym, 0.0) + w
    return rules.scale_to_gross(raw)


def headlines(site: str, http_get: Callable | None = None) -> list[str]:
    resp = (http_get or requests.get)(
        NEWS_URL,
        params={"q": f"{SITE_NEWS_QUERY[site]} when:21d", "hl": "en-US", "gl": "US", "ceid": "US:en"},
        timeout=30,
    )
    resp.raise_for_status()
    return [t.text for t in ET.fromstring(resp.content).findall("./channel/item/title") if t.text][:MAX_HEADLINES]


def news_vetoes(site: str, ask: Callable[[str, str], str] | None = None, http_get: Callable | None = None) -> bool:
    """True only when the news positively says there is nothing to trade. Failures do not veto."""
    try:
        titles = headlines(site, http_get=http_get)
        if not titles:
            return False
        if ask is None:
            from tradingbot.utils.aitools import run_ai_simple as ask
        answer = ask(VETO_PROMPT, f"Plant: {SITE_NEWS_QUERY[site]}\n" + "\n".join(f"- {t}" for t in titles))
    except Exception:
        logger.warning("News check for %s failed; trading without a veto", site, exc_info=True)
        return False
    logger.info("News check for %s: %s", site, answer.strip()[:80])
    return answer.strip().upper().startswith("VETO")


def vetoed(
    site: str, alert: date, ask: Callable[[str, str], str] | None = None, http_get: Callable | None = None
) -> bool:
    """``news_vetoes``, asked until it vetoes once; that veto then holds for this alert."""
    if pd.Timestamp(alert) in store.observations(VETO_SOURCE, site, "veto", date.today()).index:
        return True
    if not news_vetoes(site, ask=ask, http_get=http_get):
        return False
    store.add_observations(VETO_SOURCE, [{"region": site, "variable": "veto", "obs_date": alert, "value": 1.0}])
    return True
