"""MentionSpikeBot: spike + mood rules on a mocked 7-day AssetFeed response. No network."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from tradingbot import mentionspikebot as msb
from tradingbot.utils.db import Trade

# The newest point is the day before yesterday: Wednesday 2026-09-16.
TODAY = date(2026, 9, 18)
END = TODAY - timedelta(days=2)
QUIET = [100, 110, 40, 35, 105, 95]  # Thu, Fri, Sat, Sun, Mon, Tue


def series(values, end=END):
    start = end - timedelta(days=len(values) - 1)
    return [{"date": (start + timedelta(days=i)).isoformat(), "value": v} for i, v in enumerate(values)]


def as_dict(values, end=END):
    return {date.fromisoformat(p["date"]): p["value"] for p in series(values, end) if p["value"] is not None}


class FakeAPI:
    """Stands in for httpx.get; answers with per-kind 7-day series."""

    def __init__(self, mentions, index, broken=()):
        self.series = {"mentions": series(mentions), "index": series(index)}
        self.broken = set(broken)
        self.calls = []

    def __call__(self, url, params, headers, timeout):
        self.calls.append((url, params, headers))
        request = httpx.Request("GET", url)
        if params["identifier"] in self.broken:
            return httpx.Response(500, request=request)
        body = {"success": True, "data": {"kind": params["kind"], "series": self.series[params["kind"]]}}
        return httpx.Response(200, json=body, request=request)


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(TODAY.year, TODAY.month, TODAY.day, 17, 0, tzinfo=tz or UTC)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    monkeypatch.setattr(msb, "datetime", FixedClock)


def make_bot(portfolio, last_buy=None, tickers=("AAPL",)):
    # Bypass Bot.__init__: it runs DDL and inserts a portfolio row.
    bot = msb.MentionSpikeBot.__new__(msb.MentionSpikeBot)
    bot.bot_name = "MentionSpikeBot"
    bot.tickers = list(tickers)
    bot._bot_repository = SimpleNamespace(read_portfolio=lambda name: dict(portfolio))
    bot.buy = MagicMock()
    bot.sell = MagicMock()
    bot._last_buy = lambda ticker: last_buy
    return bot


def run(monkeypatch, bot, api):
    monkeypatch.setattr(msb.httpx, "get", api)
    return bot.makeOneIteration()


def test_buys_a_slice_on_a_spike_with_good_mood(monkeypatch):
    api = FakeAPI(mentions=[*QUIET, 320], index=[50] * 6 + [64])
    bot = make_bot({"USD": 10_000})

    assert run(monkeypatch, bot, api) == 1
    bot.buy.assert_called_once_with("AAPL", quantity_usd=1000.0)

    url, params, headers = api.calls[0]
    assert url == "https://api.assetfeed.com/api/v2/get_chart_data"
    assert params == {"class": "stock", "identifier": "AAPL", "kind": "mentions", "days": 7}
    assert headers == {"Authorization": "Bearer test-key"}
    assert [c[1]["kind"] for c in api.calls] == ["mentions", "index"]


@pytest.mark.parametrize("mood", [30, msb.MIN_MOOD - 1, None])
def test_no_buy_when_mood_is_not_good_or_unknown(monkeypatch, mood):
    bot = make_bot({"USD": 10_000})
    assert run(monkeypatch, bot, FakeAPI([*QUIET, 320], [60] * 6 + [mood])) == 0
    bot.buy.assert_not_called()


def test_no_spike_means_no_index_request(monkeypatch):
    api = FakeAPI(mentions=[*QUIET, 130], index=[80] * 7)
    bot = make_bot({"USD": 10_000})

    assert run(monkeypatch, bot, api) == 0
    bot.buy.assert_not_called()
    assert [c[1]["kind"] for c in api.calls] == ["mentions"]


@pytest.mark.parametrize("days_back", range(7))
def test_ordinary_week_with_quiet_weekends_never_spikes(days_back):
    # Windows ending on every weekday and on both weekend days.
    end = END - timedelta(days=days_back)
    values = [30 if (end - timedelta(days=6 - i)).weekday() >= 5 else 100 for i in range(7)]
    assert msb.find_spike(as_dict(values, end), end + timedelta(days=2)) is None


def test_weekend_as_newest_day_still_compares_the_last_weekday():
    # Window ends on Sunday; the jump was on Friday.
    sunday = date(2026, 9, 20)
    mentions = as_dict([100, 110, 95, 105, 400, 40, 35], sunday)
    assert msb.find_spike(mentions, sunday + timedelta(days=1)) == (date(2026, 9, 18), 400 / 102.5)


def test_loud_weekend_is_not_a_spike():
    sunday = date(2026, 9, 20)
    assert msb.find_spike(as_dict([100, 100, 100, 100, 100, 500, 500], sunday), sunday) is None


def test_null_days_are_left_out_not_counted_as_zero():
    # Counted as zeros, the two nulls would pull the median to 50 and fake a spike.
    mentions = as_dict([100, None, 40, 35, None, 100, 150])
    assert msb.find_spike(mentions, TODAY) is None


def test_too_few_earlier_weekdays_gives_no_comparison():
    assert msb.find_spike(as_dict([None, None, 40, 35, 100, 100, 900]), TODAY) is None


def test_stale_data_is_ignored():
    assert msb.find_spike(as_dict([*QUIET, 320]), END + timedelta(days=5)) is None


@pytest.mark.parametrize(("held_days", "sold"), [(msb.HOLD_DAYS - 1, False), (msb.HOLD_DAYS, True)])
def test_sells_after_the_hold_period(monkeypatch, held_days, sold):
    api = FakeAPI([*QUIET, 320], [80] * 7)
    bot = make_bot({"USD": 9_000, "AAPL": 4.0}, last_buy=FixedClock.now() - timedelta(days=held_days))

    assert run(monkeypatch, bot, api) == (-1 if sold else 0)
    assert bot.sell.called == sold
    bot.buy.assert_not_called()


def test_exits_happen_even_without_a_key(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY")
    bot = make_bot({"USD": 0, "AAPL": 4.0}, last_buy=FixedClock.now() - timedelta(days=30))

    with pytest.raises(RuntimeError, match="ASSETFEED_API_KEY"):
        bot.makeOneIteration()
    bot.sell.assert_called_once_with("AAPL")


def test_one_failing_ticker_does_not_stop_the_others(monkeypatch):
    api = FakeAPI([*QUIET, 320], [70] * 7, broken={"AAPL"})
    bot = make_bot({"USD": 10_000}, tickers=("AAPL", "NVDA"))

    assert run(monkeypatch, bot, api) == 1
    bot.buy.assert_called_once_with("NVDA", quantity_usd=1000.0)


def test_run_fails_when_every_request_fails(monkeypatch):
    bot = make_bot({"USD": 10_000})
    with pytest.raises(RuntimeError, match="every ticker"):
        run(monkeypatch, bot, FakeAPI([*QUIET, 320], [70] * 7, broken={"AAPL"}))


def test_last_buy_reads_this_bots_newest_buy(monkeypatch, sqlite_db):
    monkeypatch.setattr(msb, "get_db_session", sqlite_db)
    with sqlite_db() as session:
        for bot_name, symbol, is_buy, day in [
            ("MentionSpikeBot", "AAPL", True, 1),
            ("MentionSpikeBot", "AAPL", True, 8),
            ("MentionSpikeBot", "AAPL", False, 12),
            ("OtherBot", "AAPL", True, 14),
            ("MentionSpikeBot", "NVDA", True, 15),
        ]:
            session.add(Trade(bot_name=bot_name, symbol=symbol, isBuy=is_buy, timestamp=datetime(2026, 9, day)))

    bot = msb.MentionSpikeBot.__new__(msb.MentionSpikeBot)
    bot.bot_name = "MentionSpikeBot"
    assert bot._last_buy("AAPL") == datetime(2026, 9, 8)
    assert bot._last_buy("TSLA") is None


@pytest.mark.parametrize(
    "status, code, expected",
    [
        (401, "invalid_api_key", "was not accepted"),
        (403, "tier_restricted", "does not include that many days"),
        (429, "credits_exhausted", "no requests left"),
    ],
)
def test_refused_or_used_up_key_stops_the_run_and_says_why(monkeypatch, status, code, expected):
    calls = []

    def get(url, params, headers, timeout):
        calls.append(params)
        body = {"success": False, "error": {"code": code, "message": "server text"}}
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    bot = make_bot({"USD": 1000.0}, tickers=("AAPL", "NVDA"))
    with pytest.raises(msb.KeyRefused, match=expected):
        run(monkeypatch, bot, get)
    assert len(calls) == 1
    bot.buy.assert_not_called()


@pytest.mark.parametrize("value, sent", [(None, 7), ("30", 30), ("10", 7)])
def test_days_setting(monkeypatch, value, sent):
    if value is None:
        monkeypatch.delenv("ASSETFEED_DAYS", raising=False)
    else:
        monkeypatch.setenv("ASSETFEED_DAYS", value)
    api = FakeAPI(mentions=[*QUIET, 100], index=[50] * 7)
    run(monkeypatch, make_bot({"USD": 1000.0}), api)
    assert api.calls[0][1]["days"] == sent
