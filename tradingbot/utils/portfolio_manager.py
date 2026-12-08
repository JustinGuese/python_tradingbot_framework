import logging
import math

import pandas as pd
from sqlalchemy.orm import Session

from . import option_math as om
from . import options
from .bot_repository import BotRepository
from .config import EXECUTION_CONFIG, PORTFOLIO_CONFIG, SHORTABLE, ExecutionConfig
from .data_service import DataService
from .db import get_db_session
from .margin import MissingPriceError, initial_ok
from .weights import require_normalized

logger = logging.getLogger(__name__)

# Below this USD amount a "full exit" is just float residue, not a position.
DUST_USD = 0.01


def should_trade(
    diff_usd: float,
    reference_usd: float,
    cfg: ExecutionConfig | None = None,
    *,
    is_full_exit: bool = False,
) -> bool:
    """
    Decide whether a rebalancing adjustment of `diff_usd` clears the no-trade band.

    Full exits ALWAYS trade. Without that bypass a position smaller than the band
    could never be liquidated, so sub-band positions would accumulate forever with
    nothing to alert on. Worse, rebalance_portfolio's min_asset_value_usd filter
    works *by* dropping a symbol from the target so it becomes a full exit —
    banding full exits would silently turn that filter into a no-op for exactly
    the small positions it exists to clear.

    A new position entering from zero does NOT bypass: easy to exit, hard to
    enter, so position count trends down rather than up.
    """
    cfg = cfg or EXECUTION_CONFIG
    magnitude = abs(diff_usd)
    if is_full_exit:
        return magnitude > DUST_USD
    return magnitude >= cfg.no_trade_threshold(reference_usd)


class PortfolioManager:
    """Manages portfolio operations including buying, selling, and rebalancing."""

    def __init__(
        self,
        bot_name: str,
        data_service: DataService,
        bot_repository: type[BotRepository],
        execution_config: ExecutionConfig | None = None,
    ):
        """
        Initialize portfolio manager.

        No ORM row is ever kept on the instance. Writers lock the bot's row
        inside their own transaction and let it go with the session; readers
        take a plain dict (_portfolio). A row held across sessions is expired
        at commit and detached at close, and reading it raises
        DetachedInstanceError at whichever call happens to come next.

        Args:
            bot_name: Name of the bot whose `bots` row this manages
            data_service: DataService instance for fetching prices
            bot_repository: BotRepository class (used via its staticmethods, never instantiated)
            execution_config: Costs and no-trade band. Injected rather than read
                from the module singleton so tests can vary it: this module did
                `from .config import EXECUTION_CONFIG`, binding the reference at
                import, so monkeypatching config.EXECUTION_CONFIG would be
                silently invisible here. Bots override via env vars instead.
        """
        self.bot_name = bot_name
        self.data_service = data_service
        self.bot_repository = bot_repository
        self.execution_config = execution_config or EXECUTION_CONFIG

    def _portfolio(self, session: Session | None = None) -> dict:
        """The bot's portfolio as a plain dict, read now (inside `session` if given)."""
        portfolio = self.bot_repository.read_portfolio(self.bot_name, session=session)
        if portfolio is None:
            raise LookupError(f"Bot {self.bot_name!r} has no row in `bots`")
        return portfolio

    def _option_fill(self, contract: str, ref_price: float, *, is_buy: bool) -> float:
        """Buys fill at the ask, sells at the bid; ref_price +/- option slippage without a market."""
        if options.parse_occ(contract).expiry < options.utc_today():
            return ref_price  # expired: ref_price is already the settlement value
        quote = options.latest_quote(contract, max_age=None)
        side = (quote.ask if is_buy else quote.bid) if quote else 0.0
        if side > 0:
            return side
        slip = self.execution_config.option_slippage_pct
        return ref_price * (1.0 + slip) if is_buy else ref_price * (1.0 - slip)

    def _leg_fill(self, key: str, ref_price: float, *, is_buy: bool) -> float:
        """Execution price of one structure leg: option quote side, or the stock cost model."""
        if options.is_option_symbol(key):
            return self._option_fill(key, ref_price, is_buy=is_buy)
        cfg = self.execution_config
        return cfg.buy_execution_price(ref_price) if is_buy else cfg.sell_execution_price(ref_price)

    def buy(
        self,
        symbol: str,
        quantity_usd: float = -1,
        cached_data: pd.DataFrame | None = None,
        session: Session | None = None,
        option: bool | str | None = None,
        target_dte: int = 30,
        target_delta: float | None = None,
    ) -> None:
        """
        Buy a quantity of the specified symbol.

        Args:
            symbol: Trading symbol to buy — for options, the UNDERLYING
            quantity_usd: Amount in USD to spend (-1 means use all available cash)
            cached_data: Optional cached DataFrame for price lookup
            session: Optional existing database session
            option: None/False buys the symbol itself. True / "call" / "put"
                buys a contract on it instead, chosen by options.select_contract
                (first expiry >= target_dte days out, strike nearest spot).
            target_dte: Minimum days to expiry for the selected contract.
            target_delta: Pick the strike nearest this delta (e.g. 0.70)
                instead of the one nearest spot.

        Cash reserved as margin for short option legs (see
        options.margin_requirement) is never spendable here. That is 0 for any
        bot without short options.
        """
        right = options.normalize_right(option)
        if right is None and options.is_option_symbol(symbol):
            # Contract strings are an internal key, not the bot-facing API: a bot
            # that has one in hand got it from its own portfolio, and buying it
            # back directly would skip contract selection and liquidity checks.
            raise ValueError(f"Buy options by underlying: buy({options.parse_occ(symbol).underlying!r}, option=...)")
        if right is not None:
            # Resolved BEFORE any row lock: selection is several yfinance calls.
            try:
                spot = self.data_service.get_latest_price(symbol)
            except Exception:
                spot = None  # select_contract falls back to the chain's own spot
            symbol = options.select_contract(symbol, right, target_dte, spot=spot, delta=target_delta)

        def _execute_buy(sess: Session):
            row = self.bot_repository.get_bot_locked(sess, self.bot_name)
            cfg = self.execution_config
            cash = row.portfolio.get("USD", 0)
            spendable = cash - options.margin_requirement(row.portfolio)

            # `quantity_usd` is the GROSS cash budget; commission comes out of it
            # rather than on top. That is what makes the spend-all-cash case
            # incapable of overdrawing at any commission rate: the debit is the
            # budget itself, so USD lands on exactly 0.0.
            qty_usd = spendable if quantity_usd == -1 else quantity_usd

            if qty_usd > spendable:
                # A fully-invested rebalance routinely lands here by a few bps,
                # because sells now raise slightly less than their notional. Only
                # a materially short buy is worth a warning.
                shortfall = qty_usd - spendable
                level = logging.INFO if shortfall <= max(1.0, 0.01 * qty_usd) else logging.WARNING
                logger.log(
                    level,
                    "Trimming buy of %s to available cash: have $%.2f, wanted $%.2f",
                    symbol,
                    spendable,
                    qty_usd,
                )
                qty_usd = spendable

            if qty_usd <= 0:
                logger.warning(f"Insufficient cash to buy {symbol}")
                return

            price = self.data_service.get_latest_price(symbol, cached_data)
            if price <= 0:
                # Guard the division: a ZeroDivisionError raised inside
                # rebalance_portfolio aborts the locked transaction after the
                # sells have run but before the buys, leaving the book in cash.
                logger.warning("Non-positive price %s for %s; skipping buy", price, symbol)
                return

            commission_cost = qty_usd * cfg.commission_pct
            available = qty_usd - commission_cost
            debit = qty_usd
            if options.is_option_symbol(symbol):
                execution_price = self._option_fill(symbol, price, is_buy=True)
                quantity = options.whole_contract_qty(available / execution_price)
                if quantity <= 0:
                    logger.warning(
                        "$%.2f buys less than one %s contract (%.2f per contract); skipping",
                        qty_usd,
                        symbol,
                        execution_price * options.CONTRACT_MULTIPLIER,
                    )
                    return
                # Whole contracts leave change: debit only what was spent. Still
                # <= qty_usd, since quantity was floored from the post-commission budget.
                commission_cost = quantity * execution_price * cfg.commission_pct
                debit = quantity * execution_price + commission_cost
            else:
                execution_price = cfg.buy_execution_price(price)
                quantity = available / execution_price

            if quantity <= 0:
                logger.warning(f"Calculated quantity for {symbol} is <= 0")
                return

            portfolio = row.portfolio.copy()
            portfolio["USD"] = cash - debit  # stocks: the full gross budget; options: exact spend
            portfolio[symbol] = portfolio.get(symbol, 0) + quantity

            row.portfolio = portfolio
            self.bot_repository.update_bot(row, session=sess)
            self.bot_repository.log_trade(
                bot_name=self.bot_name,
                symbol=symbol,
                quantity=quantity,
                # Execution price, not the reference price: quantity * price must
                # explain the cash movement. The reference price stays recoverable
                # from historic_data; the execution price is recorded nowhere else.
                price=execution_price,
                is_buy=True,
                action="BUY",
                session=sess,
            )
            logger.info(
                "BOUGHT %.6f of %s at %.4f (ref %.4f, commission %.4f) for gross %.2f",
                quantity,
                symbol,
                execution_price,
                price,
                commission_cost,
                debit,
            )

        if session:
            _execute_buy(session)
        else:
            with get_db_session() as sess:
                _execute_buy(sess)

    def sell(
        self,
        symbol: str,
        quantity_usd: float = -1,
        cached_data: pd.DataFrame | None = None,
        session: Session | None = None,
        option: bool | str | None = None,
    ) -> float:
        """
        Sell a quantity of the specified symbol.

        Args:
            symbol: Trading symbol to sell — for options, the UNDERLYING
            quantity_usd: Amount in USD to sell (-1 means sell all holdings)
            cached_data: Optional cached DataFrame for price lookup
            session: Optional existing database session
            option: None/False sells the symbol itself. True sells every option
                held on it; "call" / "put" only that side. Earliest expiry first.

        Returns:
            Net cash credited (0.0 if nothing was sold).
        """
        if option is not None and option is not False:
            right = None if option is True else options.normalize_right(option)
            return self._sell_options(symbol, right, quantity_usd, session)

        def _execute_sell(sess: Session) -> float:
            row = self.bot_repository.get_bot_locked(sess, self.bot_name)
            cfg = self.execution_config
            holding = row.portfolio.get(symbol, 0)
            if holding <= 0:
                logger.warning(f"No holdings of {symbol} to sell")
                return 0.0

            price = self.data_service.get_latest_price(symbol, cached_data)
            if price <= 0:
                logger.warning("Non-positive price %s for %s; skipping sell", price, symbol)
                return 0.0
            is_option = options.is_option_symbol(symbol)

            # On a sell, `quantity_usd` is the POSITION NOTIONAL to shed valued at
            # the reference price — not the cash to raise. rebalance_portfolio
            # computes it as (current_value - target_value) from a mid-price
            # snapshot, so sizing the share count off that same price is what lands
            # the post-trade position exactly on target and converges in one step.
            # Sizing off the execution price instead would shed ~5bps too many
            # shares, undershoot, and hand the next rebalance a fresh diff to
            # correct — generating precisely the churn this model exists to remove.
            quantity = holding if quantity_usd == -1 else quantity_usd / price

            if quantity > holding:
                logger.warning(f"Insufficient holdings of {symbol} to sell requested amount. Selling all.")
                quantity = holding
            if is_option and quantity < holding:
                quantity = options.whole_contract_qty(quantity)

            if quantity <= 0:
                return 0.0

            # Proceeds are derived AFTER the clamp, so the clamp stays a pure
            # share-count comparison that slippage cannot influence.
            if is_option:
                execution_price = self._option_fill(symbol, price, is_buy=False)
            else:
                execution_price = cfg.sell_execution_price(price)
            gross_proceeds = quantity * execution_price
            commission_cost = gross_proceeds * cfg.commission_pct
            net_proceeds = gross_proceeds - commission_cost

            portfolio = row.portfolio.copy()
            portfolio["USD"] = portfolio.get("USD", 0) + net_proceeds
            portfolio[symbol] = holding - quantity

            # Remove zero holdings
            if portfolio[symbol] <= 0.000001:
                del portfolio[symbol]

            # Shares under a short call (a covered call, a collar) are part of a
            # structure: selling them would leave the call naked. The margin of
            # the resulting book says whether they are still needed.
            if not is_option and options.option_legs(portfolio, symbol):
                required = options.margin_requirement(portfolio)
                if portfolio["USD"] + 1e-6 < required:
                    logger.warning(
                        "Refused selling %s %s: it covers option legs (margin $%.2f > cash $%.2f); "
                        "close the structure instead",
                        quantity,
                        symbol,
                        required,
                        portfolio["USD"],
                    )
                    return 0.0

            row.portfolio = portfolio
            self.bot_repository.update_bot(row, session=sess)
            self.bot_repository.log_trade(
                bot_name=self.bot_name,
                symbol=symbol,
                quantity=quantity,
                price=execution_price,
                is_buy=False,
                profit=net_proceeds,  # net cash credited, NOT realized P&L
                action="SELL",
                session=sess,
            )
            logger.info(
                "SOLD %.6f of %s at %.4f (ref %.4f, commission %.4f) for net proceeds %.2f",
                quantity,
                symbol,
                execution_price,
                price,
                commission_cost,
                net_proceeds,
            )
            return net_proceeds

        if session:
            return _execute_sell(session)
        with get_db_session() as sess:
            return _execute_sell(sess)

    def _sell_options(self, underlying: str, right: str | None, quantity_usd: float, session: Session | None) -> float:
        """Sell option holdings on `underlying`, earliest expiry first, up to quantity_usd."""
        # One snapshot for the whole loop: each sell() below commits (without a
        # session) and nothing read before it may be touched afterwards.
        held = self._portfolio(session)
        keys = options.held_option_keys(held, underlying, right)
        if not keys:
            logger.warning("No %s option holdings to sell", underlying)
            return 0.0
        proceeds = 0.0
        remaining = quantity_usd
        for key in keys:
            if quantity_usd == -1:
                proceeds += self.sell(key, session=session)
                continue
            if remaining <= 0:
                break
            value = held.get(key, 0) * self.data_service.get_latest_price(key)
            part = min(remaining, value)
            proceeds += self.sell(key, quantity_usd=part, session=session)
            remaining -= part
        return proceeds

    def roll_and_settle_options(
        self,
        roll_dte: int | None,
        target_dte: int,
        target_delta: float | None = None,
        settlement: str = "cash",
    ) -> None:
        """
        Keep option positions alive without the bot having to think about expiry.

        - Contracts already past expiry are settled off the underlying's close on
          the expiry date, long and short alike. settlement="cash" pays the
          intrinsic value. settlement="physical" does what a broker does: an ITM
          contract becomes shares at the strike (a short put is assigned 100
          shares per contract, a short call delivers them), except any part that
          would leave the book short stock, which is cash-settled instead.
        - Long contracts with <= roll_dte days left are sold and the proceeds
          rebought in a fresh contract on the same underlying and side (at
          target_delta if given), so "I hold an AAPL call" stays true across
          expiries. roll_dte=None disables rolling.
        - An underlying with any SHORT leg is never rolled: rolling one wing of
          a spread alone would leave the short side uncovered. Strategies that
          sell options manage their own exits.
        - A short ITM call is assigned EARLY on the last session before its
          underlying goes ex-dividend when its extrinsic value is below the
          dividend: that is when a rational holder exercises to collect it
          (assign_before_dividends). Physical bots deliver shares, cash bots
          settle at intrinsic. Bots avoid it by closing the call first
          (option_rules.ex_dividend_close_reason).

        A no-op for a bot holding no options.
        """
        today = options.utc_today()
        for key in options.option_legs(self._portfolio()):
            contract = options.parse_occ(key)
            if contract.expiry < today:
                self._settle_expired(key, contract, physical=settlement == "physical")
        self.assign_before_dividends(physical=settlement == "physical", today=today)
        if roll_dte is None:
            return

        portfolio = self._portfolio()
        shorted = {options.parse_occ(k).underlying for k, q in options.option_legs(portfolio).items() if q < 0}
        for key in options.held_option_keys(portfolio):
            contract = options.parse_occ(key)
            if contract.underlying in shorted or (contract.expiry - today).days > roll_dte:
                continue
            proceeds = self.sell(key)
            if proceeds <= 0:
                continue
            try:
                self.buy(
                    contract.underlying,
                    proceeds,
                    option=contract.right,
                    target_dte=target_dte,
                    target_delta=target_delta,
                )
            except Exception as e:
                # The sell already committed; the proceeds simply stay cash.
                logger.warning("Rolled out of %s but could not roll into a new contract: %s", key, e)

    def assign_before_dividends(self, physical: bool, today=None) -> list[str]:
        """
        Early assignment of short ITM calls whose extrinsic value is below the
        next dividend, on the session before the ex-date (or the ex-date itself,
        if the bot did not run the day before). Returns the keys assigned.
        """
        today = today or options.utc_today()
        assigned = []
        for key, qty in options.option_legs(self._portfolio()).items():
            contract = options.parse_occ(key)
            if qty >= 0 or contract.right != "C" or contract.expiry < today:
                continue
            div = options.next_dividend(contract.underlying, today)
            if div is None or not 0 <= options.business_days_between(today, div[0]) <= 1:
                continue
            try:
                spot = self.data_service.get_latest_price(contract.underlying)
                mark = self.data_service.get_latest_price(key)
            except Exception as e:
                logger.warning("Early-assignment check for %s skipped: %s", key, e)
                continue
            intrinsic = options.intrinsic_value(contract, spot)
            if not om.early_exercise_likely(mark - intrinsic, div[1], intrinsic):
                continue
            logger.info(
                "EARLY ASSIGNMENT %s: ex-dividend %s pays %.2f, extrinsic only %.2f",
                key,
                div[0],
                div[1],
                mark - intrinsic,
            )
            if physical:
                self._exercise(key, contract, intrinsic, "assigned early")
            else:
                self._cash_settle(key, intrinsic, "assigned early")
            assigned.append(key)
        return assigned

    def _settle_expired(self, key: str, contract: options.OptionContract, physical: bool = False) -> None:
        close = options.underlying_close_on(contract.underlying, contract.expiry)
        settle_price = options.intrinsic_value(contract, close)
        if physical and settle_price > 0:
            self._exercise(key, contract, settle_price, "expired")
            return
        self._cash_settle(key, settle_price, "expired")

    def _cash_settle(self, key: str, settle_price: float, reason: str) -> None:
        with get_db_session() as sess:
            row = self.bot_repository.get_bot_locked(sess, self.bot_name)
            qty = row.portfolio.get(key, 0)
            if abs(qty) < 1e-6:
                return
            # Signed: a long ITM leg is credited, a short ITM leg debited (the
            # cash for that was reserved as margin when it was opened).
            proceeds = qty * settle_price
            portfolio = row.portfolio.copy()
            portfolio["USD"] = portfolio.get("USD", 0) + proceeds
            del portfolio[key]
            row.portfolio = portfolio
            self.bot_repository.update_bot(row, session=sess)
            self.bot_repository.log_trade(
                bot_name=self.bot_name,
                symbol=key,
                quantity=abs(qty),
                price=settle_price,
                is_buy=qty < 0,  # a short is closed by buying it back
                profit=proceeds if qty > 0 else None,
                action="COVER" if qty < 0 else "SELL",
                session=sess,
            )
        logger.info("SETTLED %s %s: %.0f units at %.4f -> $%.2f", reason, key, qty, settle_price, proceeds)

    def _exercise(self, key: str, contract: options.OptionContract, intrinsic: float, reason: str) -> None:
        """
        Physical settlement of an ITM leg (at expiry, or an early assignment):
        shares change hands at the strike, and the contract leaves the book at
        price 0 (how a broker records exercise and assignment). Calls move
        shares with the sign of the position, puts against it. Any part that
        would make the share count negative is cash-settled at `intrinsic`.
        """
        u = contract.underlying
        with get_db_session() as sess:
            row = self.bot_repository.get_bot_locked(sess, self.bot_name)
            qty = row.portfolio.get(key, 0)
            if abs(qty) < 1e-6:
                return
            portfolio = row.portfolio.copy()
            shares = float(portfolio.get(u, 0.0))
            delta_shares = qty if contract.right == "C" else -qty
            physical_shares = (
                -shares if shares + delta_shares < -1e-6 else delta_shares
            )  # deliver what is held, no more
            cash_part = (delta_shares - physical_shares) / delta_shares * qty if delta_shares else 0.0
            cash = -physical_shares * contract.strike + cash_part * intrinsic
            portfolio["USD"] = portfolio.get("USD", 0) + cash
            new_shares = shares + physical_shares
            if abs(new_shares) < 1e-6:
                portfolio.pop(u, None)
            else:
                portfolio[u] = new_shares
            del portfolio[key]
            row.portfolio = portfolio
            self.bot_repository.update_bot(row, session=sess)
            self.bot_repository.log_trade(
                bot_name=self.bot_name,
                symbol=key,
                quantity=abs(qty),
                price=0.0 if not cash_part else intrinsic * cash_part / qty,
                is_buy=qty < 0,
                profit=None,
                action="COVER" if qty < 0 else "SELL",
                session=sess,
            )
            if abs(physical_shares) > 1e-6:
                self.bot_repository.log_trade(
                    bot_name=self.bot_name,
                    symbol=u,
                    quantity=abs(physical_shares),
                    price=contract.strike,
                    is_buy=physical_shares > 0,
                    profit=-physical_shares * contract.strike if physical_shares < 0 else None,
                    action="BUY" if physical_shares > 0 else "SELL",
                    session=sess,
                )
        logger.info(
            "EXERCISED %s %s (%s %.0f): %+.0f %s shares at %.2f, cash %+.2f%s",
            reason,
            key,
            "long" if qty > 0 else "short",
            abs(qty),
            physical_shares,
            u,
            contract.strike,
            cash,
            f" ({cash_part:.0f} units cash-settled: no shares to deliver)" if cash_part else "",
        )

    # ------------------------------------------------------------------
    # Multi-leg options: spreads, condors, closing a whole book
    # ------------------------------------------------------------------

    def trade_legs(
        self,
        legs: list[tuple[str, float]],
        session: Session | None = None,
        *,
        max_gross: float = 1.0,
        shortable: tuple[str, ...] | list[str] | set[str] | None = None,
    ) -> float:
        """
        Change several positions in ONE locked transaction.

        Args:
            legs: (symbol, signed share-equivalent change). For an OCC contract
                +200 buys two contracts, -200 sells two; whole contracts only.
                For stock symbols, positive buys shares, negative sells or shorts.
                Whole shares only on the short side.
            session: Optional existing database session.
            max_gross: Maximum gross leverage ratio allowed (default: 1.0).
            shortable: Optional allowlist of shortable symbols (default: config.SHORTABLE).

        Returns:
            Net cash flow: positive for a net credit, negative for a net debit.
        """
        legs = [(k, float(q)) for k, q in legs if abs(q) > 1e-9]
        if not legs:
            return 0.0

        for key, qty in legs:
            if key == "USD":
                raise ValueError("trade_legs cannot trade USD")
            if options.is_option_symbol(key) and options.whole_contract_qty(abs(qty)) != round(abs(qty)):
                raise ValueError(f"{key}: {qty} is not a whole number of contracts")

        allowed_shortable = set(shortable) if shortable is not None else set(SHORTABLE)

        # Pre-fetch reference prices before row lock
        refs = {}
        for key, _ in legs:
            price = self.data_service.get_latest_price(key)
            if price is None or price <= 0:
                raise MissingPriceError(f"Missing or non-positive price for {key!r}: {price}")
            refs[key] = price

        def _execute(sess: Session) -> float:
            row = self.bot_repository.get_bot_locked(sess, self.bot_name)
            cfg = self.execution_config
            portfolio = row.portfolio.copy()
            cash = portfolio.get("USD", 0.0)
            fills = []
            grows = False

            for key, qty in legs:
                is_option = options.is_option_symbol(key)
                is_buy = qty > 0
                price = self._leg_fill(key, refs[key], is_buy=is_buy)
                notional = abs(qty) * price
                flow = (-notional if is_buy else notional) - notional * cfg.commission_pct
                old = portfolio.get(key, 0.0)
                new = old + qty

                # Check whole shares and shortable allowlist on the short side for stock
                if not is_option and (new < -1e-9 or (old < -1e-9 and qty < 0)):
                    if abs(qty - round(qty)) > 1e-6 or abs(new - round(new)) > 1e-6:
                        raise ValueError(f"Whole shares only on the short side for {key}: got qty={qty}, new={new}")
                    if new < -1e-9 and new < old and key not in allowed_shortable:
                        raise ValueError(f"Symbol {key!r} is not shortable")

                if abs(new) > abs(old) + 1e-9:
                    grows = True

                if abs(new) < 1e-6:
                    portfolio.pop(key, None)
                else:
                    portfolio[key] = new

                cash += flow
                fills.append((key, qty, price, flow, old, new))

            portfolio["USD"] = cash

            # Margin checks:
            # 1. Options margin for option structures
            option_unders = options.option_underlyings(portfolio)
            if option_unders:
                opt_req = sum(
                    om.max_loss(options.payoff_legs(options.structure_positions(portfolio, u))) for u in option_unders
                )
                if grows and cash + 1e-6 < opt_req:
                    raise ValueError(
                        f"Refused option trade {[(k, q) for k, q in legs]}: cash after ${cash:,.2f} "
                        f"< margin required ${opt_req:,.2f}"
                    )

            # 2. Reg T / gross margin for unstructured stocks
            if grows:
                held_stocks = [
                    s
                    for s, q in portfolio.items()
                    if s != "USD" and abs(q) > 1e-6 and not options.is_option_symbol(s) and s not in option_unders
                ]
                if held_stocks:
                    prices_for_margin = dict(refs)
                    missing_prices = [s for s in held_stocks if s not in prices_for_margin]
                    if missing_prices:
                        prices_for_margin.update(self.data_service.get_latest_prices_batch(missing_prices))
                    if not initial_ok(portfolio, prices_for_margin, max_gross=max_gross):
                        raise ValueError(f"Refused trade: margin check failed (max_gross={max_gross})")

            row.portfolio = portfolio
            self.bot_repository.update_bot(row, session=sess)

            for key, qty, price, flow, old, new in fills:
                is_option = options.is_option_symbol(key)
                if is_option:
                    action = "BUY" if qty > 0 else "SELL"
                    self.bot_repository.log_trade(
                        bot_name=self.bot_name,
                        symbol=key,
                        quantity=abs(qty),
                        price=price,
                        is_buy=qty > 0,
                        profit=flow if qty < 0 else None,
                        action=action,
                        session=sess,
                    )
                else:
                    if old >= -1e-9 and new >= -1e-9:
                        action = "BUY" if qty > 0 else "SELL"
                        self.bot_repository.log_trade(
                            bot_name=self.bot_name,
                            symbol=key,
                            quantity=abs(qty),
                            price=price,
                            is_buy=qty > 0,
                            profit=flow if qty < 0 else None,
                            action=action,
                            session=sess,
                        )
                    elif old <= 1e-9 and new <= 1e-9:
                        action = "COVER" if qty > 0 else "SHORT"
                        self.bot_repository.log_trade(
                            bot_name=self.bot_name,
                            symbol=key,
                            quantity=abs(qty),
                            price=price,
                            is_buy=qty > 0,
                            profit=flow if qty < 0 else None,
                            action=action,
                            session=sess,
                        )
                    else:
                        # Crossing zero
                        if old > 0 and new < 0:
                            sell_flow = abs(old) * price * (1.0 - cfg.commission_pct)
                            self.bot_repository.log_trade(
                                bot_name=self.bot_name,
                                symbol=key,
                                quantity=abs(old),
                                price=price,
                                is_buy=False,
                                profit=sell_flow,
                                action="SELL",
                                session=sess,
                            )
                            short_flow = abs(new) * price * (1.0 - cfg.commission_pct)
                            self.bot_repository.log_trade(
                                bot_name=self.bot_name,
                                symbol=key,
                                quantity=abs(new),
                                price=price,
                                is_buy=False,
                                profit=short_flow,
                                action="SHORT",
                                session=sess,
                            )
                        elif old < 0 and new > 0:
                            self.bot_repository.log_trade(
                                bot_name=self.bot_name,
                                symbol=key,
                                quantity=abs(old),
                                price=price,
                                is_buy=True,
                                profit=None,
                                action="COVER",
                                session=sess,
                            )
                            self.bot_repository.log_trade(
                                bot_name=self.bot_name,
                                symbol=key,
                                quantity=abs(new),
                                price=price,
                                is_buy=True,
                                profit=None,
                                action="BUY",
                                session=sess,
                            )
                logger.info(
                    "%s %.4f of %s at %.4f (cash %+.2f)",
                    "BOUGHT" if qty > 0 else "SOLD",
                    abs(qty),
                    key,
                    price,
                    flow,
                )
            return sum(f[3] for f in fills)

        if session:
            return _execute(session)
        with get_db_session() as sess:
            return _execute(sess)

    def trade_option_legs(self, legs: list[tuple[str, float]], session: Session | None = None) -> float:
        """
        Change several option positions in ONE locked transaction.
        Options wrapper around trade_legs; enforces that stock is traded only beside options on it.
        """
        legs = [(k, float(q)) for k, q in legs if abs(q) > 1e-9]
        if not legs:
            return 0.0
        traded_underlyings = {options.parse_occ(k).underlying for k, _ in legs if options.is_option_symbol(k)}
        stock_keys = [k for k, _ in legs if not options.is_option_symbol(k)]
        portfolio = self._portfolio(session)
        allowed = traded_underlyings | options.option_underlyings(portfolio)
        naked = [k for k in stock_keys if k not in allowed]
        if naked:
            raise ValueError(f"trade_option_legs trades stock only beside options on it, got {naked}")
        return self.trade_legs(legs, session=session)

    def short(
        self,
        symbol: str,
        quantity_usd: float,
        cached_data: pd.DataFrame | None = None,
        session: Session | None = None,
        *,
        shortable: tuple[str, ...] | list[str] | set[str] | None = None,
        max_gross: float = 1.0,
    ) -> float:
        """
        Short a quantity of the specified symbol.

        Args:
            symbol: Trading symbol to short
            quantity_usd: Dollar amount of the short position to open
            cached_data: Optional cached DataFrame for price lookup
            session: Optional existing database session
            shortable: Optional allowlist of shortable symbols (default: config.SHORTABLE)
            max_gross: Maximum gross leverage ratio (default: 1.0)

        Returns:
            Net cash proceeds credited.
        """
        if options.is_option_symbol(symbol):
            raise ValueError(f"Cannot short option contract {symbol!r} with short(); use trade_option_legs")

        allowed_shortable = set(shortable) if shortable is not None else set(SHORTABLE)
        if symbol not in allowed_shortable:
            raise ValueError(f"Symbol {symbol!r} is not shortable")

        price = self.data_service.get_latest_price(symbol, cached_data)
        if price is None or price <= 0:
            raise MissingPriceError(f"Missing or non-positive price for {symbol!r}: {price}")

        shares = math.floor(quantity_usd / price)
        if shares <= 0:
            logger.warning(f"Calculated short quantity for {symbol} is <= 0")
            return 0.0

        return self.trade_legs(
            [(symbol, -float(shares))],
            session=session,
            max_gross=max_gross,
            shortable=allowed_shortable,
        )

    def cover(
        self,
        symbol: str,
        quantity_usd: float = -1,
        cached_data: pd.DataFrame | None = None,
        session: Session | None = None,
    ) -> float:
        """
        Cover a short position in the specified symbol.

        Args:
            symbol: Trading symbol to cover
            quantity_usd: Amount in USD to cover (-1 means cover entire short position)
            cached_data: Optional cached DataFrame for price lookup
            session: Optional existing database session

        Returns:
            Net cash flow (negative, cost of covering).
        """
        portfolio = self._portfolio(session)
        holding = portfolio.get(symbol, 0.0)
        if holding >= -1e-9:
            logger.warning(f"No short position in {symbol} to cover")
            return 0.0

        price = self.data_service.get_latest_price(symbol, cached_data)
        if price is None or price <= 0:
            raise MissingPriceError(f"Missing or non-positive price for {symbol!r}: {price}")

        abs_holding = abs(holding)
        shares = abs_holding if quantity_usd == -1 else min(abs_holding, float(math.floor(quantity_usd / price)))

        if shares <= 0:
            return 0.0

        return self.trade_legs([(symbol, float(shares))], session=session)

    def open_structure(self, pick: options.StructurePick, max_risk_usd: float) -> int:
        """
        Open as many units of `pick` as `max_risk_usd` of worst-case loss allows.

        One unit is one contract per option leg, 100 shares per stock leg (signs
        from the pick). Max loss per unit is taken from the prices it would fill
        at (ask on the long legs, bid on the short), so for a credit spread it
        is width - credit, for a collar stock - put strike + net debit. Refuses when
        the chain was not live: off-hours last prices on different legs are from
        different moments, and a "credit" built from them is fiction.

        Returns:
            Units opened (0 when refused or unaffordable).
        """
        if not pick.live:
            logger.warning("Not opening %s structure off-hours (no live chain)", pick.underlying)
            return 0
        unit_legs = []
        for key, unit in pick.legs:
            fill = self._leg_fill(key, self.data_service.get_latest_price(key), is_buy=unit > 0)
            if options.is_option_symbol(key):
                c = options.parse_occ(key)
                unit_legs.append(om.Leg(c.right, c.strike, unit, fill))
            else:
                unit_legs.append(om.stock_leg(unit, fill))
        per_unit = om.max_loss(unit_legs) * options.CONTRACT_MULTIPLIER
        if math.isinf(per_unit):
            raise ValueError(f"Refusing unbounded-risk structure {pick.legs}")
        if per_unit <= 0:
            logger.warning("Structure %s shows no risk at fill prices (bad quotes?); skipping", pick.legs)
            return 0

        portfolio = self._portfolio()
        free = portfolio.get("USD", 0) - options.margin_requirement(portfolio)
        units = options.units_for_risk(per_unit, max_risk_usd, free)
        if units < 1:
            logger.warning(
                "One %s unit risks $%.2f; budget $%.2f, free cash $%.2f — skipping",
                pick.underlying,
                per_unit,
                max_risk_usd,
                free,
            )
            return 0
        self.trade_option_legs([(k, u * units * options.CONTRACT_MULTIPLIER) for k, u in pick.legs])
        logger.info("Opened %d x %s (max loss $%.2f each)", units, [k for k, _ in pick.legs], per_unit)
        return units

    def close_options(self, underlying: str, session: Session | None = None, include_stock: bool = False) -> float:
        """
        Flatten every option leg on `underlying`, long and short, in one
        transaction. include_stock also flattens the shares held beside them
        (the hedge of a straddle, the stock of a collar).
        """
        portfolio = self._portfolio(session)
        legs = options.option_legs(portfolio, underlying)
        shares = float(portfolio.get(underlying, 0.0) or 0.0) if include_stock else 0.0
        if not legs:
            return self._flatten_stock(underlying, shares, session) if abs(shares) > 1e-9 else 0.0
        if abs(shares) > 1e-9:
            legs = {**legs, underlying: shares}
        return self.trade_option_legs([(k, -q) for k, q in legs.items()], session=session)

    def _flatten_stock(self, symbol: str, qty: float, session: Session | None) -> float:
        """Shares left over once the options are gone: sell a long, buy back a short."""
        if qty > 0:
            return self.sell(symbol, session=session)
        # A short with no options left cannot exist through trade_option_legs'
        # margin check; this is the repair path if one ever does.
        ref = self.data_service.get_latest_price(symbol)
        price = self.execution_config.buy_execution_price(ref)

        def _execute(sess: Session) -> float:
            row = self.bot_repository.get_bot_locked(sess, self.bot_name)
            portfolio = row.portfolio.copy()
            cost = -qty * price * (1 + self.execution_config.commission_pct)
            portfolio["USD"] = portfolio.get("USD", 0) - cost
            portfolio.pop(symbol, None)
            row.portfolio = portfolio
            self.bot_repository.update_bot(row, session=sess)
            self.bot_repository.log_trade(
                bot_name=self.bot_name,
                symbol=symbol,
                quantity=-qty,
                price=price,
                is_buy=True,
                action="COVER",
                session=sess,
            )
            return -cost

        if session:
            return _execute(session)
        with get_db_session() as sess:
            return _execute(sess)

    def delta_hedge(self, underlying: str, band_usd: float, ww: tuple[float, float] | None = None) -> float:
        """
        Trade whole shares so the net delta of the options plus shares on
        `underlying` returns to about zero, once its dollar value exceeds
        `band_usd`. Returns the shares traded (signed). Gamma scalping is this,
        run every day on a long straddle: it sells rallies and buys dips.

        ww=(cost_frac, risk_aversion) uses the Whalley-Wilmott band instead
        (option_rules.hedge_trade): rehedge only outside it, and only to its edge.
        """
        from .option_rules import delta_hedge_shares

        book = self.option_book(underlying)
        if book.empty:
            return 0.0
        net = book.net_delta
        shares = delta_hedge_shares(net, book.spot, book.greeks.gamma, band_usd, ww)
        if shares == 0:
            return 0.0
        self.trade_option_legs([(underlying, shares)])
        logger.info("Delta hedge %s: net delta %.1f shares -> traded %+.0f", underlying, net, shares)
        return shares

    def option_book(self, underlying: str) -> options.OptionBook:
        """Positions, marks, entry value, P&L and net greeks of the options on `underlying`."""
        portfolio = self._portfolio()
        legs = options.option_legs(portfolio, underlying)
        spot = self.data_service.get_latest_price(underlying)
        prices = {k: self.data_service.get_latest_price(k) for k in legs}
        entries = {k: options.entry_value(self.bot_name, k) for k in legs}
        shares = float(portfolio.get(underlying, 0.0) or 0.0)
        return options.build_book(underlying, legs, prices, spot, entries, shares=shares)

    def total_value(self) -> float:
        """Cash plus every holding (short positions negative) at the latest price."""
        portfolio = self._portfolio()
        held = [s for s, q in portfolio.items() if s != "USD" and abs(q) > 1e-6]
        prices = self.data_service.get_latest_prices_batch(held) if held else {}
        val = float(portfolio.get("USD", 0.0))
        for s in held:
            qty = portfolio[s]
            p = prices.get(s)
            if qty < -1e-9 and (p is None or p <= 0):
                raise MissingPriceError(f"Missing price for short holding {s!r}")
            val += qty * (p or 0.0)
        return val

    def rebalance_portfolio(
        self,
        target_portfolio: dict[str, float],
        only_over_50_usd: bool = False,
        *,
        allow_short: bool = False,
        max_gross: float = 1.0,
        shortable: tuple[str, ...] | list[str] | set[str] | None = None,
    ) -> None:
        """
        Rebalance portfolio to match target weights in a single transaction with row locking.

        Args:
            target_portfolio: Dictionary mapping symbols to target weights (e.g., {"VWCE": 0.8, "GLD": 0.1, "USD": 0.1})
                           Weights must sum to 1.0 (100%)
            only_over_50_usd: If True, filter out assets with target value <= $50
            allow_short: Whether short positions are allowed (default False)
            max_gross: Maximum gross leverage ratio allowed (default 1.0)
            shortable: Optional allowlist of shortable symbols (default config.SHORTABLE)
        """
        # Step 1: Validate weights sum to 1.0. Caller-supplied input, so reject
        # rather than silently rescale — a target that does not sum to 1 means the
        # caller's own maths is wrong and rescaling would hide it.
        require_normalized(target_portfolio)
        contracts = [s for s in target_portfolio if options.is_option_symbol(s)]
        if contracts:
            # Weights are per symbol; an option target would need contract
            # selection and rolling inside the rebalance. Not supported — held
            # contracts absent from the target are sold like any other exit.
            raise ValueError(f"rebalancePortfolio cannot target option contracts {contracts}; use buy/sell(option=...)")

        # Short option legs (spreads, condors) are never rebalanced by weight: a weight-based rebalance
        # would ignore them in the total and "exit" them via buy() of a raw contract. Spread books are
        # managed with close_options. Short STOCK positions are handled below only for opted-in bots.
        held_shorts = [k for k, q in self._portfolio().items() if k != "USD" and q < -1e-9]
        short_option_legs = [k for k in held_shorts if options.is_option_symbol(k)]
        if short_option_legs:
            raise ValueError(f"rebalancePortfolio cannot run on a book with short option legs {short_option_legs}")
        if held_shorts and not allow_short:
            raise ValueError(
                f"rebalancePortfolio cannot run on a book with short positions {held_shorts} unless allow_short"
            )

        if not allow_short:
            for s, w in target_portfolio.items():
                if w < -1e-9:
                    raise ValueError(f"Target portfolio contains negative weight for {s} but allow_short is False")

        allowed_shortable = set(shortable) if shortable is not None else set(SHORTABLE)
        if allow_short:
            for s, w in target_portfolio.items():
                if s != "USD" and w < -1e-9 and s not in allowed_shortable:
                    raise ValueError(f"Symbol {s!r} is not shortable")

        # Step 2: Resolve prices BEFORE taking the row lock.
        #
        # get_latest_prices_batch opens its own session and, on a cache miss, calls
        # yfinance over the network. Doing that inside the locked block held
        # SELECT ... FOR UPDATE on this bot's row across an external HTTP request,
        # so every other writer for the same bot — the copier, the worth
        # calculator, a concurrent run — blocked for as long as a third party took
        # to respond, with the statement timeout as the only ceiling.
        current_book = self._portfolio()
        preview_symbols = sorted(set(target_portfolio) | set(current_book))
        prices = self.data_service.get_latest_prices_batch([s for s in preview_symbols if s != "USD"])

        # Fail closed if a short holding lacks a price
        for s in preview_symbols:
            if s != "USD" and current_book.get(s, 0.0) < -1e-9:
                p = prices.get(s)
                if p is None or p <= 0:
                    raise MissingPriceError(f"Missing price for short holding {s!r}")

        with get_db_session() as session:
            # Lock bot row for the entire duration of rebalance
            row = self.bot_repository.get_bot_locked(session, self.bot_name)

            # Step 3: Calculate current portfolio value
            current_usd = row.portfolio.get("USD", 0)

            # Get all symbols involved. Sorted, not set-ordered: buys are sized
            # against the pre-trade snapshot, so whichever symbol comes last
            # absorbs any cash shortfall. Hash-order would make that symbol vary
            # between processes — invisible before costs existed, visible now.
            all_involved_symbols = sorted(set(list(target_portfolio.keys()) + list(row.portfolio.keys())))
            all_involved_symbols = [s for s in all_involved_symbols if s != "USD"]

            # The unlocked snapshot above can be stale: another writer may have
            # added a holding between the two reads. Fetch only what that missed,
            # so the common case still costs zero network time under the lock.
            missing = [s for s in all_involved_symbols if s not in prices]
            if missing:
                logger.debug(f"Prices for {missing} appeared after the pre-lock snapshot; fetching under lock")
                prices.update(self.data_service.get_latest_prices_batch(missing))

            # Calculate total portfolio value
            total_portfolio_value = current_usd
            current_values = {"USD": current_usd}

            for symbol in all_involved_symbols:
                qty = row.portfolio.get(symbol, 0)
                if abs(qty) < 1e-9:
                    current_values[symbol] = 0.0
                elif qty > 0:
                    price = prices.get(symbol)
                    if price:
                        val = qty * price
                        current_values[symbol] = val
                        total_portfolio_value += val
                    else:
                        logger.warning(f"Could not get price for {symbol}, assuming zero value")
                        current_values[symbol] = 0.0
                else:
                    price = prices.get(symbol)
                    if price is None or price <= 0:
                        raise MissingPriceError(f"Missing price for short holding {symbol!r}")
                    val = qty * price
                    current_values[symbol] = val
                    total_portfolio_value += val

            if total_portfolio_value <= 0:
                logger.warning("Portfolio worth is zero, cannot rebalance")
                return

            # Step 3: Apply $50 threshold if requested
            actual_targets = target_portfolio.copy()
            if only_over_50_usd:
                filtered_weights = {}
                excluded_weight = 0.0

                for sym, weight in actual_targets.items():
                    if sym == "USD" or abs(weight * total_portfolio_value) > PORTFOLIO_CONFIG.min_asset_value_usd:
                        filtered_weights[sym] = weight
                    else:
                        excluded_weight += weight

                if excluded_weight > 0:
                    # Redistribute to remaining non-USD assets
                    non_usd_remaining = [s for s in filtered_weights if s != "USD"]
                    if non_usd_remaining:
                        redist_per_asset = excluded_weight / len(non_usd_remaining)
                        for s in non_usd_remaining:
                            filtered_weights[s] += redist_per_asset
                        actual_targets = filtered_weights
                    else:
                        # Put all in USD if no assets left
                        actual_targets = {"USD": 1.0}

            # Step 4: Calculate target values and differences
            target_values = {s: total_portfolio_value * w for s, w in actual_targets.items()}
            cfg = self.execution_config

            if not allow_short:
                trades_to_sell = {}  # symbol -> USD amount
                trades_to_buy = {}
                skipped = 0
                skipped_usd = 0.0

                for symbol in all_involved_symbols:
                    target_val = target_values.get(symbol, 0)
                    current_val = current_values.get(symbol, 0)
                    diff = target_val - current_val

                    # No target but a live position == full liquidation, never banded.
                    # This is also how the min_asset_value_usd filter above expresses
                    # "close this position": it drops the symbol from actual_targets.
                    is_full_exit = target_val <= 0 < current_val
                    reference_val = max(target_val, current_val)

                    if not should_trade(diff, reference_val, cfg, is_full_exit=is_full_exit):
                        if abs(diff) > 0:
                            skipped += 1
                            skipped_usd += abs(diff)
                        continue

                    if diff < 0:
                        trades_to_sell[symbol] = abs(diff)
                    else:
                        trades_to_buy[symbol] = diff

                logger.info(
                    "Rebalancing %s: Total Value $%.2f, %d sells, %d buys, "
                    "%d skipped inside no-trade band ($%.2f notional; band = max($%.2f, %.1f%% of position))",
                    self.bot_name,
                    total_portfolio_value,
                    len(trades_to_sell),
                    len(trades_to_buy),
                    skipped,
                    skipped_usd,
                    cfg.min_trade_usd,
                    cfg.rebalance_band_pct * 100,
                )

                # Step 5: Execute trades (Sells first)
                for symbol, usd_amt in trades_to_sell.items():
                    self.sell(symbol, quantity_usd=usd_amt, session=session)

                # Re-read cash after sells
                for symbol, usd_amt in trades_to_buy.items():
                    self.buy(symbol, quantity_usd=usd_amt, session=session)

                logger.info("Rebalance complete")
            else:
                # trade_legs refuses a book over max_gross (or Reg T's 2x), and trading
                # costs alone push a target sized exactly at the limit over it. Shrink
                # such a target by the costs; one above max_gross is still refused whole.
                limit = min(max_gross, 2.0)
                budget = limit * total_portfolio_value / (1.0 + 2.0 * (cfg.slippage_pct + cfg.commission_pct) * limit)
                gross = sum(abs(v) for s, v in target_values.items() if s != "USD")
                fits = gross <= max_gross * total_portfolio_value * (1.0 + 1e-9)
                if fits and gross > budget:
                    target_values = {s: v * budget / gross for s, v in target_values.items() if s != "USD"}

                def plan(banded: bool):
                    legs, skipped, resulting_gross = [], 0, 0.0
                    for symbol in all_involved_symbols:
                        target_val = target_values.get(symbol, 0.0)
                        current_val = current_values.get(symbol, 0.0)
                        current_qty = row.portfolio.get(symbol, 0.0)
                        diff = target_val - current_val
                        price = prices.get(symbol)
                        if price is None or price <= 0:
                            if target_val < -1e-9 or current_qty < -1e-9:
                                raise MissingPriceError(f"Missing price for short symbol {symbol!r}")
                            logger.warning(f"Could not get price for {symbol}, skipping")
                            continue
                        is_full_exit = abs(target_val) <= 1e-9 and abs(current_qty) > 1e-9
                        reference_val = max(abs(target_val), abs(current_val))
                        if banded and not should_trade(diff, reference_val, cfg, is_full_exit=is_full_exit):
                            skipped += abs(diff) > 0
                            resulting_gross += abs(current_val)
                            continue
                        if target_val > 1e-9:
                            target_shares = target_val / price
                        elif target_val < -1e-9:
                            target_shares = float(int(target_val / price))  # toward zero
                        else:
                            target_shares = 0.0
                        resulting_gross += abs(target_shares * price)
                        delta = target_shares - current_qty
                        if abs(delta) > 1e-9:
                            legs.append((symbol, delta))
                    return legs, skipped, resulting_gross

                legs, skipped, resulting_gross = plan(banded=True)
                if legs and fits and resulting_gross > budget * (1.0 + 1e-9):
                    # drifted positions left inside the band would breach: trade them all
                    legs, skipped, resulting_gross = plan(banded=False)
                logger.info(
                    "Rebalancing %s (shorts allowed): Total Value $%.2f, %d legs, %d skipped inside no-trade band",
                    self.bot_name,
                    total_portfolio_value,
                    len(legs),
                    skipped,
                )

                if legs:
                    self.trade_legs(
                        legs,
                        session=session,
                        max_gross=max_gross,
                        shortable=allowed_shortable,
                    )

                logger.info("Rebalance complete")
