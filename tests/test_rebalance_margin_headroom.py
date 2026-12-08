"""A short-capable book sized exactly at its leverage limit must still trade, costs included."""

from unittest.mock import MagicMock

import pytest

from tradingbot.utils.bot_repository import BotRepository
from tradingbot.utils.config import ExecutionConfig
from tradingbot.utils.db import Trade
from tradingbot.utils.portfolio_manager import PortfolioManager


@pytest.mark.parametrize("max_gross,leg", [(1.0, 0.5), (2.5, 1.25)])
def test_full_size_long_short_book_trades_with_costs(sqlite_db, db_session, test_bot, max_gross, leg):
    prices = {"AAPL": 97.3, "QQQ": 100.0}  # whole shorts: rounding gives no slack
    data = MagicMock()
    data.get_latest_prices_batch.return_value = prices
    data.get_latest_price.side_effect = lambda sym, cached=None: prices[sym]
    costs = ExecutionConfig(commission_pct=0.0, slippage_pct=0.0005)
    pm = PortfolioManager(test_bot.name, data, BotRepository, execution_config=costs)

    pm.rebalance_portfolio({"AAPL": leg, "QQQ": -leg, "USD": 1.0}, allow_short=True, max_gross=max_gross)

    db_session.expire_all()
    book = db_session.query(type(test_bot)).filter_by(name=test_bot.name).one().portfolio
    assert book["AAPL"] > 0 > book["QQQ"]


def test_drift_inside_the_band_at_the_limit_trades_nothing(sqlite_db, db_session, test_bot):
    """Nothing to refuse when no leg is traded, so the band must keep holding."""
    test_bot.portfolio = {"USD": 10000.0, "AAPL": 50.0, "QQQ": -50.0}
    BotRepository.update_bot(test_bot, session=db_session)
    prices = {"AAPL": 100.5, "QQQ": 100.5}  # gross 10050 on 10000 equity
    data = MagicMock()
    data.get_latest_prices_batch.return_value = prices
    data.get_latest_price.side_effect = lambda sym, cached=None: prices[sym]
    pm = PortfolioManager(test_bot.name, data, BotRepository)

    pm.rebalance_portfolio({"AAPL": 0.5, "QQQ": -0.5, "USD": 1.0}, allow_short=True, max_gross=1.0)

    assert db_session.query(Trade).filter_by(bot_name=test_bot.name).count() == 0
