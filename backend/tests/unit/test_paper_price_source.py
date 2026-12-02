"""
QuantX — Paper trading prices come from the public market-data mirror.

Paper fills are a simulation against live market prices. They used to read the
price from the trading venue (the testnet host), which Binance geo-blocks from
common datacenter regions with "Service unavailable from a restricted
location". From such a region every paper order failed with a 500, while the
charts, read from the unblocked public mirror, kept working. Simulation now
reads the same mirror as the charts; only live orders use the venue price.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BinanceRejectedError
from app.models.user import User
from app.schemas.paper_trading import CreatePaperAccountRequest, SubmitPaperOrderRequest
from app.services.paper_trading_service import SLIPPAGE_PCT, PaperTradingService


class GeoBlockedVenueClient:
    """The trading venue refuses this region; the public mirror answers."""

    testnet = True

    def __init__(self, reference_price: float = 50_000.0) -> None:
        self.reference_price = reference_price
        self.venue_calls = 0

    async def get_price(self, symbol: str) -> float:
        self.venue_calls += 1
        raise BinanceRejectedError(
            "GET /api/v3/ticker/price rejected: Service unavailable from a restricted location",
            {"status": 451, "code": 0},
        )

    async def get_reference_price(self, symbol: str) -> float:
        return self.reference_price


@pytest.mark.unit
class TestPaperPriceSource:
    @pytest.mark.asyncio
    async def test_market_order_fills_when_the_venue_is_geo_blocked(
        self, db_session: AsyncSession, test_user: User
    ) -> None:
        client = GeoBlockedVenueClient(reference_price=50_000.0)
        service = PaperTradingService(db_session, client=client)  # type: ignore[arg-type]
        account = await service.create_account(test_user.id, CreatePaperAccountRequest(initial_balance=100_000.0))

        order = await service.submit_order(
            test_user.id,
            SubmitPaperOrderRequest(account_id=account.id, symbol="BTCUSDT", side="BUY", quantity=0.01),
        )

        assert order.status == "FILLED"
        assert order.filled_price == pytest.approx(50_000.0 * (1 + SLIPPAGE_PCT))
        assert client.venue_calls == 0

    @pytest.mark.asyncio
    async def test_mark_to_market_uses_the_reference_price(self, db_session: AsyncSession, test_user: User) -> None:
        client = GeoBlockedVenueClient(reference_price=50_000.0)
        service = PaperTradingService(db_session, client=client)  # type: ignore[arg-type]
        account = await service.create_account(test_user.id, CreatePaperAccountRequest(initial_balance=100_000.0))
        await service.submit_order(
            test_user.id,
            SubmitPaperOrderRequest(account_id=account.id, symbol="BTCUSDT", side="BUY", quantity=0.01),
        )

        client.reference_price = 52_000.0
        positions = await service.mark_to_market(test_user.id, account.id)

        assert [p.current_price for p in positions] == [52_000.0]
        assert client.venue_calls == 0
