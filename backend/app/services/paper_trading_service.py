"""
QuantX — Realistic Paper Trading Service & Fill Simulator.

Simulates order execution with a slippage model, virtual wallet balances,
fees, and position PnL tracking for both BUY and SELL.

MARKET orders fill immediately. LIMIT, STOP_LOSS and TAKE_PROFIT orders rest as
PENDING until the market reaches their level; ``process_pending_orders`` is what
moves them, and it is driven by a periodic worker.

Every BUY passes the deterministic risk engine, at placement and again when a
resting order triggers, with the account's real equity, exposure and position
count. SELLs are not gated: paper trading is spot-only, so a sell can only
reduce exposure, and a halt must never trap an account in a losing position.

The daily-loss limit is per account: each SELL fill records its realised P&L,
and the gate sums today's (UTC) fills. Hitting the limit stops that account's
buys until midnight UTC; it does not trip the user's shared circuit breaker,
which would also halt live trading.

Every account-scoped operation verifies ``account.user_id == user_id``. Without
that check any authenticated user can read or trade another user's account
simply by supplying its UUID.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.connectors.binance_client import BinanceClient, get_binance_client
from app.core.exceptions import AuthorizationError, NotFoundError, RiskLimitExceededError, ValidationError
from app.core.logging import get_logger
from app.engines.risk.manager import RiskManager, oversize_reason
from app.models.paper_trading import PaperAccount, PaperOrder, PaperPosition
from app.schemas.paper_trading import (
    CreatePaperAccountRequest,
    SubmitPaperOrderRequest,
)
from app.schemas.risk import TradeRiskRequest
from app.services.risk_state_service import RiskStateService

logger = get_logger(__name__)

SLIPPAGE_PCT = 0.0005  # 0.05%
FEE_RATE = 0.00075  # 0.075% taker

# Ceilings on what one user can park in shared state. The fill sweep visits
# every pending order of every user each minute.
MAX_ACCOUNTS_PER_USER = 10
MAX_PENDING_ORDERS_PER_ACCOUNT = 50


class PaperTradingService:
    """Service handling paper trading accounts, order fills, and positions."""

    def __init__(self, session: AsyncSession, client: BinanceClient | None = None) -> None:
        self._session = session
        self._client = client or get_binance_client()
        self._risk_state = RiskStateService(session)

    async def create_account(self, user_id: uuid.UUID, req: CreatePaperAccountRequest) -> PaperAccount:
        """Create a new virtual paper account.

        Raises:
            ValidationError: If the user already has the maximum number of accounts.
        """
        existing = await self._session.scalar(
            select(func.count()).select_from(PaperAccount).where(PaperAccount.user_id == user_id)
        )
        if (existing or 0) >= MAX_ACCOUNTS_PER_USER:
            raise ValidationError(f"A user can have at most {MAX_ACCOUNTS_PER_USER} paper accounts")
        account = PaperAccount(
            user_id=user_id,
            name=req.name,
            initial_balance=req.initial_balance,
            current_balance=req.initial_balance,
        )
        self._session.add(account)
        await self._session.commit()
        await self._session.refresh(account)
        return account

    async def list_accounts(self, user_id: uuid.UUID) -> list[PaperAccount]:
        """List the caller's paper accounts."""
        stmt = select(PaperAccount).where(PaperAccount.user_id == user_id)
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_account(
        self, user_id: uuid.UUID, account_id: uuid.UUID, *, for_update: bool = False
    ) -> PaperAccount:
        """Fetch a paper account, enforcing ownership.

        ``for_update`` takes a row lock held until the transaction ends.

        Raises:
            NotFoundError: If no such account exists.
            AuthorizationError: If the account belongs to a different user.
        """
        stmt = select(PaperAccount).where(PaperAccount.id == account_id)
        if for_update:
            stmt = stmt.with_for_update()
        account = (await self._session.execute(stmt)).scalar_one_or_none()
        if account is None:
            raise NotFoundError("Paper account", str(account_id))
        if account.user_id != user_id:
            logger.warning(
                "paper_account_access_denied",
                account_id=str(account_id),
                requesting_user=str(user_id),
            )
            raise AuthorizationError("You do not have access to this paper account")
        return account

    async def submit_order(
        self,
        user_id: uuid.UUID,
        req: SubmitPaperOrderRequest,
        market_price: float | None = None,
    ) -> PaperOrder:
        """Submit and immediately simulate the fill of a paper order.

        Args:
            market_price: Override for the reference price. When omitted the
                live price is fetched from Binance rather than assumed.
        """
        # Lock the account row until this order commits, so two simultaneous
        # orders cannot both pass the balance and risk checks against the same
        # pre-order state.
        account = await self.get_account(user_id, req.account_id, for_update=True)
        symbol = req.symbol.upper()
        side = req.side.upper()
        order_type = req.order_type.upper()

        if market_price is None:
            market_price = await self._client.get_reference_price(symbol)

        # A resting order does not touch balance or position until it triggers.
        if order_type != "MARKET":
            return await self._place_resting_order(account, req, symbol, side, market_price)

        # Slippage always works against the taker.
        fill_price = market_price * (1 + SLIPPAGE_PCT) if side == "BUY" else market_price * (1 - SLIPPAGE_PCT)
        notional = fill_price * req.quantity
        fee = notional * FEE_RATE

        position = await self._get_open_position(account.id, symbol)
        realized: float | None = None

        if side == "BUY":
            total_cost = notional + fee
            if account.current_balance < total_cost:
                raise ValidationError(
                    f"Insufficient virtual balance: ${account.current_balance:.2f} < ${total_cost:.2f}"
                )
            await self._enforce_risk(account, symbol, notional, fill_price, req.stop_loss)
            account.current_balance -= total_cost
            self._apply_buy(account, position, symbol, req, fill_price)
        else:
            if position is None or position.quantity <= 0:
                raise ValidationError(f"No open position in {symbol} to sell")
            if req.quantity > position.quantity + 1e-12:
                raise ValidationError(
                    f"Cannot sell {req.quantity} {symbol}: position holds only {position.quantity}"
                )
            account.current_balance += notional - fee
            realized = self._apply_sell(account, position, req.quantity, fill_price, fee)

        order = PaperOrder(
            account_id=account.id,
            symbol=symbol,
            side=side,
            order_type="MARKET",
            quantity=req.quantity,
            price=market_price,
            filled_price=fill_price,
            filled_quantity=req.quantity,
            status="FILLED",
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
            filled_at=datetime.now(UTC),
            realized_pnl=realized,
        )
        self._session.add(order)

        await self._session.commit()
        await self._session.refresh(order)
        return order

    async def _place_resting_order(
        self,
        account: PaperAccount,
        req: SubmitPaperOrderRequest,
        symbol: str,
        side: str,
        market_price: float,
    ) -> PaperOrder:
        """Record a LIMIT / STOP_LOSS / TAKE_PROFIT order as PENDING.

        Balance is not debited here. Reserving funds would need a margin ledger
        the platform does not have, so the check happens again at trigger time
        and the order is rejected then if the account can no longer afford it.
        """
        trigger = req.price if req.order_type.upper() == "LIMIT" else req.stop_price
        if trigger is None or not trigger > 0:
            raise ValidationError(f"{req.order_type} orders require a positive trigger price")

        # Every resting order costs the shared fill sweep a price lookup and a
        # trigger check each minute, for every user, so the backlog is capped.
        resting = await self._session.scalar(
            select(func.count())
            .select_from(PaperOrder)
            .where(PaperOrder.account_id == account.id, PaperOrder.status == "PENDING")
        )
        if (resting or 0) >= MAX_PENDING_ORDERS_PER_ACCOUNT:
            raise ValidationError(
                f"An account can have at most {MAX_PENDING_ORDERS_PER_ACCOUNT} resting orders; cancel some first"
            )

        if side == "BUY":
            await self._enforce_risk(account, symbol, trigger * req.quantity, trigger, req.stop_loss)
        else:
            position = await self._get_open_position(account.id, symbol)
            if position is None or position.quantity + 1e-12 < req.quantity:
                raise ValidationError(
                    f"Cannot rest a SELL for {req.quantity} {symbol}: "
                    f"position holds {position.quantity if position else 0}"
                )

        order = PaperOrder(
            account_id=account.id,
            symbol=symbol,
            side=side,
            order_type=req.order_type.upper(),
            quantity=req.quantity,
            price=req.price if req.price is not None else market_price,
            stop_price=req.stop_price,
            filled_quantity=0.0,
            status="PENDING",
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
        )
        self._session.add(order)
        await self._session.commit()
        await self._session.refresh(order)
        logger.info(
            "paper_order_resting",
            order_id=str(order.id),
            symbol=symbol,
            side=side,
            order_type=order.order_type,
            trigger=trigger,
        )
        return order

    async def process_pending_orders(self, account_id: uuid.UUID | None = None) -> dict[str, int]:
        """Trigger any resting orders the market has reached.

        Args:
            account_id: Restrict to one account, or None to sweep all of them.

        Returns:
            Counts of triggered, rejected and still-pending orders.
        """
        stmt = select(PaperOrder).where(PaperOrder.status == "PENDING")
        if account_id is not None:
            stmt = stmt.where(PaperOrder.account_id == account_id)
        pending = list((await self._session.execute(stmt)).scalars().all())

        if not pending:
            return {"triggered": 0, "rejected": 0, "still_pending": 0}

        # One price lookup per symbol, not per order.
        prices: dict[str, float] = {}
        for symbol in {o.symbol for o in pending}:
            try:
                prices[symbol] = await self._client.get_reference_price(symbol)
            except Exception as exc:
                logger.warning("pending_order_price_failed", symbol=symbol, error=str(exc))

        triggered = rejected = still_pending = failed = 0
        for order in pending:
            price = prices.get(order.symbol)
            if price is None:
                still_pending += 1
                continue
            if not self._is_triggered(order, price):
                still_pending += 1
                continue

            # Read before the savepoint: a rollback expires the object, and
            # touching it afterwards would need a lazy load.
            order_id = order.id
            try:
                # Each fill is its own savepoint and is flushed before the next
                # one starts. Without the flush a later order in the same sweep
                # could not see this fill, so it slipped past the risk limits
                # and opened a second position row for the same symbol.
                async with self._session.begin_nested():
                    filled = await self._fill_resting_order(order, price)
                    await self._session.flush()
                if filled:
                    triggered += 1
                else:
                    still_pending += 1
            except (ValidationError, RiskLimitExceededError) as exc:
                await self._session.execute(
                    update(PaperOrder).where(PaperOrder.id == order_id).values(status="REJECTED")
                )
                rejected += 1
                logger.warning("pending_order_rejected", order_id=str(order_id), reason=exc.message)
            except Exception as exc:
                # One order must never abort the sweep: this job fills every
                # user's resting orders, so an unhandled error here used to
                # stop all of them, on every run, for as long as it recurred.
                failed += 1
                logger.error("pending_order_fill_failed", order_id=str(order_id), error=str(exc))

        await self._session.commit()
        return {
            "triggered": triggered,
            "rejected": rejected,
            "still_pending": still_pending,
            "failed": failed,
        }

    @staticmethod
    def _is_triggered(order: PaperOrder, price: float) -> bool:
        """Whether the market has reached this order's level."""
        if order.order_type == "LIMIT":
            # Buy limits rest below the market, sell limits above.
            return price <= order.price if order.side == "BUY" else price >= order.price

        trigger = order.stop_price
        if trigger is None:
            return False
        if order.order_type == "STOP_LOSS":
            # Protective stop: sell when price falls to it, buy when it rises.
            return price <= trigger if order.side == "SELL" else price >= trigger
        if order.order_type == "TAKE_PROFIT":
            return price >= trigger if order.side == "SELL" else price <= trigger
        return False

    async def _fill_resting_order(self, order: PaperOrder, market_price: float) -> bool:
        """Execute a triggered order against the account and its position.

        Returns:
            False when the order was no longer pending by the time the account
            lock was held (cancelled, or filled by a concurrent sweep).

        Raises:
            ValidationError: If the account can no longer afford the fill, or
                the position it would close no longer exists.
        """
        account = await self._session.get(PaperAccount, order.account_id, with_for_update=True)
        if account is None:
            raise ValidationError("Paper account no longer exists")

        # The order was read before the lock was taken; look again now that no
        # other sweep or cancel can change it.
        await self._session.refresh(order)
        if order.status != "PENDING":
            return False

        # A stop fills at the market it triggered into, not at its trigger
        # price; a limit fills at its resting price or better.
        reference = order.price if order.order_type == "LIMIT" else market_price
        fill_price = (
            reference * (1 + SLIPPAGE_PCT) if order.side == "BUY" else reference * (1 - SLIPPAGE_PCT)
        )
        notional = fill_price * order.quantity
        fee = notional * FEE_RATE

        position = await self._get_open_position(account.id, order.symbol)

        if order.side == "BUY":
            if account.current_balance < notional + fee:
                raise ValidationError(
                    f"Insufficient virtual balance at trigger: "
                    f"${account.current_balance:.2f} < ${notional + fee:.2f}"
                )
            # Conditions may have changed since the order was placed.
            await self._enforce_risk(account, order.symbol, notional, fill_price, order.stop_loss)
            account.current_balance -= notional + fee
            self._apply_buy_to_position(account, position, order.symbol, order.quantity, fill_price)
        else:
            if position is None or position.quantity + 1e-12 < order.quantity:
                raise ValidationError(
                    f"Position in {order.symbol} no longer covers this order"
                )
            account.current_balance += notional - fee
            order.realized_pnl = self._apply_sell(account, position, order.quantity, fill_price, fee)

        order.status = "FILLED"
        order.filled_at = datetime.now(UTC)
        order.filled_price = fill_price
        order.filled_quantity = order.quantity
        logger.info(
            "paper_order_triggered",
            order_id=str(order.id),
            order_type=order.order_type,
            fill_price=fill_price,
        )
        return True

    async def cancel_order(self, user_id: uuid.UUID, order_id: uuid.UUID) -> PaperOrder:
        """Cancel a resting order the caller owns.

        Raises:
            NotFoundError: If no such order exists.
            AuthorizationError: If it belongs to another user.
            ValidationError: If it has already filled or been cancelled.
        """
        order = (
            await self._session.execute(select(PaperOrder).where(PaperOrder.id == order_id))
        ).scalar_one_or_none()
        if order is None:
            raise NotFoundError("Paper order", str(order_id))

        # Ownership is checked through the account, which is where it lives.
        await self.get_account(user_id, order.account_id)

        if order.status != "PENDING":
            raise ValidationError(f"Order is {order.status} and cannot be cancelled")

        order.status = "CANCELLED"
        await self._session.commit()
        await self._session.refresh(order)
        return order

    async def get_pending_orders(
        self, user_id: uuid.UUID, account_id: uuid.UUID
    ) -> list[PaperOrder]:
        """List resting orders for an account the caller owns."""
        await self.get_account(user_id, account_id)
        stmt = (
            select(PaperOrder)
            .where(PaperOrder.account_id == account_id, PaperOrder.status == "PENDING")
            .order_by(PaperOrder.created_at.desc())
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_positions(self, user_id: uuid.UUID, account_id: uuid.UUID) -> list[PaperPosition]:
        """Fetch open positions for an account the caller owns."""
        await self.get_account(user_id, account_id)
        stmt = select(PaperPosition).where(
            PaperPosition.account_id == account_id,
            PaperPosition.status == "OPEN",
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_orders(
        self,
        user_id: uuid.UUID,
        account_id: uuid.UUID,
        limit: int = 100,
    ) -> list[PaperOrder]:
        """Fetch recent orders for an account the caller owns."""
        await self.get_account(user_id, account_id)
        stmt = (
            select(PaperOrder)
            .where(PaperOrder.account_id == account_id)
            .order_by(PaperOrder.created_at.desc())
            .limit(min(max(1, limit), 500))
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def mark_to_market(self, user_id: uuid.UUID, account_id: uuid.UUID) -> list[PaperPosition]:
        """Refresh current prices and unrealized PnL for all open positions."""
        positions = await self.get_positions(user_id, account_id)
        for position in positions:
            try:
                price = await self._client.get_reference_price(position.symbol)
            except Exception as exc:
                logger.warning("mark_to_market_price_failed", symbol=position.symbol, error=str(exc))
                continue
            position.current_price = price
            position.unrealized_pnl = (price - position.entry_price) * position.quantity
        await self._session.commit()
        return positions

    # ── Internals ────────────────────────────────────────────────────

    async def _enforce_risk(
        self,
        account: PaperAccount,
        symbol: str,
        notional: float,
        entry_price: float,
        stop_loss: float | None,
    ) -> None:
        """Reject a BUY the risk engine would not allow on this account.

        The engine is given the account's actual equity, open exposure and
        position count, so the exposure and concurrency limits measure the real
        book rather than a single order in isolation. Risk per trade is
        enforced too: an order larger than the engine's recommended size for
        its stop distance is refused rather than silently filled.

        Exposure is valued at current market prices, and a symbol closed at a
        loss cannot be bought again until the cooldown has passed.

        Raises:
            RiskLimitExceededError: If any rule rejects the order.
        """
        config = await self._risk_state.load_config(account.user_id)
        stmt = select(PaperPosition).where(
            PaperPosition.account_id == account.id, PaperPosition.status == "OPEN"
        )
        positions = list((await self._session.execute(stmt)).scalars().all())
        exposure = 0.0
        for p in positions:
            exposure += await self._mark(p) * p.quantity
        # Adding to an existing position does not open a new one.
        adds_to_existing = any(p.symbol == symbol for p in positions)

        request = TradeRiskRequest(
            symbol=symbol,
            action="BUY",
            account_balance=account.current_balance + exposure,
            order_amount_usd=notional,
            entry_price=entry_price,
            stop_loss_price=stop_loss,
            current_daily_loss_usd=await self._daily_realized_loss(account.id),
            active_positions_count=len(positions) - (1 if adds_to_existing else 0),
            current_exposure_usd=exposure,
            minutes_since_loss_on_symbol=await self._minutes_since_loss(account.id, symbol),
        )
        result = RiskManager(config).validate_trade(request)
        if not result.is_approved:
            # A daily-loss hit is not persisted as a breaker trip: the breaker is
            # per user and also halts live trading, while this limit is per paper
            # account and lifts by itself at UTC midnight because it is
            # recomputed from today's fills on every order.
            logger.info("paper_order_risk_rejected", account_id=str(account.id), reason=result.rejection_reason)
            raise RiskLimitExceededError(
                rule="risk_engine",
                message=f"Paper order rejected by Risk Engine: {result.rejection_reason}",
            )

        oversize = oversize_reason(request, result)
        if oversize is not None:
            raise RiskLimitExceededError(rule="risk_per_trade", message=f"Paper {oversize[0].lower()}{oversize[1:]}")

    async def _mark(self, position: PaperPosition) -> float:
        """Current price for a position, so exposure is not measured at a stale mark.

        The stored price only moves on fills and explicit mark-to-market; if the
        market cannot be reached the stored price is used rather than blocking.
        """
        try:
            return await self._client.get_reference_price(position.symbol)
        except Exception as exc:
            logger.warning("paper_mark_price_failed", symbol=position.symbol, error=str(exc))
            return position.current_price

    async def _minutes_since_loss(self, account_id: uuid.UUID, symbol: str) -> float | None:
        """Minutes since this account last exited ``symbol`` at a loss, or None."""
        stmt = select(func.max(PaperOrder.filled_at)).where(
            PaperOrder.account_id == account_id,
            PaperOrder.symbol == symbol,
            PaperOrder.realized_pnl < 0,
        )
        last = (await self._session.execute(stmt)).scalar_one_or_none()
        if last is None:
            return None
        return (datetime.now(UTC) - last).total_seconds() / 60

    async def _daily_realized_loss(self, account_id: uuid.UUID) -> float:
        """Net realised loss on an account since 00:00 UTC (0 when today is net positive)."""
        midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        stmt = select(func.coalesce(func.sum(PaperOrder.realized_pnl), 0.0)).where(
            PaperOrder.account_id == account_id,
            PaperOrder.filled_at >= midnight,
        )
        net = float((await self._session.execute(stmt)).scalar_one() or 0.0)
        return max(0.0, -net)

    async def _get_open_position(self, account_id: uuid.UUID, symbol: str) -> PaperPosition | None:
        """Find the open position for a symbol on an account, if any."""
        stmt = (
            select(PaperPosition)
            .where(
                PaperPosition.account_id == account_id,
                PaperPosition.symbol == symbol,
                PaperPosition.status == "OPEN",
            )
            # A unique index guarantees one row. Ordering and taking the first
            # keeps this from raising if the data ever disagrees.
            .order_by(PaperPosition.created_at, PaperPosition.id)
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalars().first()

    def _apply_buy(
        self,
        account: PaperAccount,
        position: PaperPosition | None,
        symbol: str,
        req: SubmitPaperOrderRequest,
        fill_price: float,
    ) -> None:
        """Open a new long or average up into the existing one."""
        self._apply_buy_to_position(
            account,
            position,
            symbol,
            req.quantity,
            fill_price,
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
        )

    def _apply_buy_to_position(
        self,
        account: PaperAccount,
        position: PaperPosition | None,
        symbol: str,
        quantity: float,
        fill_price: float,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> None:
        """Open or average into a long position. Shared by both fill paths."""
        if position is not None:
            total_qty = position.quantity + quantity
            position.entry_price = (
                (position.entry_price * position.quantity) + (fill_price * quantity)
            ) / total_qty
            position.quantity = total_qty
            position.current_price = fill_price
            position.unrealized_pnl = (fill_price - position.entry_price) * total_qty
            if stop_loss is not None:
                position.stop_loss = stop_loss
            if take_profit is not None:
                position.take_profit = take_profit
            return

        self._session.add(
            PaperPosition(
                account_id=account.id,
                symbol=symbol,
                side="LONG",
                quantity=quantity,
                entry_price=fill_price,
                current_price=fill_price,
                unrealized_pnl=0.0,
                stop_loss=stop_loss,
                take_profit=take_profit,
                status="OPEN",
            )
        )

    @staticmethod
    def _apply_sell(
        account: PaperAccount,
        position: PaperPosition,
        quantity: float,
        fill_price: float,
        fee: float,
    ) -> float:
        """Reduce or close a long, realizing PnL onto the account; returns the realised P&L."""
        realized = (fill_price - position.entry_price) * quantity - fee
        position.quantity -= quantity
        position.current_price = fill_price
        position.realized_pnl += realized
        account.realized_pnl += realized

        if position.quantity <= 1e-12:
            position.quantity = 0.0
            position.unrealized_pnl = 0.0
            position.status = "CLOSED"
        else:
            position.unrealized_pnl = (fill_price - position.entry_price) * position.quantity
        return realized
