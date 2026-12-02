"""
QuantX — Integration Tests for the Health Center.

The health report must be capable of reporting a problem. The previous version
returned literal strings ("redis_cache": "CONNECTED", freshness 0.4s) for every
subsystem except the database.
"""

import pytest
from httpx import AsyncClient


@pytest.mark.integration
class TestHealthEndpoints:
    """Liveness, readiness, and the full subsystem report."""

    @pytest.mark.asyncio
    async def test_liveness_is_shallow(self, client: AsyncClient) -> None:
        """The liveness probe touches no dependency."""
        response = await client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "healthy"

    @pytest.mark.asyncio
    async def test_readiness_reports_each_datastore(self, client: AsyncClient) -> None:
        """Readiness names what it actually checked."""
        response = await client.get("/ready")
        assert response.status_code in {200, 503}
        checks = response.json()["checks"]
        assert set(checks) == {"database", "redis"}

    @pytest.mark.asyncio
    async def test_system_health_is_for_operators_only(
        self, client: AsyncClient, auth_headers: dict, stub_binance
    ) -> None:
        """The report describes the deployment, not the caller's account, so an
        ordinary signed-in user is refused it."""
        response = await client.get("/api/v1/health/system", headers=auth_headers)
        assert response.status_code == 403
        assert "subsystems" not in response.json()

    @pytest.mark.asyncio
    async def test_every_user_can_see_where_live_orders_go(
        self, client: AsyncClient, auth_headers: dict, monkeypatch
    ) -> None:
        """The Live Trading page must still say whether orders use real money,
        without the operator report and without exposing any credential."""
        from app.core.config import get_settings

        monkeypatch.setattr(get_settings(), "binance_api_key", "real-key-value")
        monkeypatch.setattr(get_settings(), "binance_secret", "real-secret-value")
        monkeypatch.setattr(get_settings(), "binance_testnet", True)
        monkeypatch.setattr(get_settings(), "allow_mainnet_trading", False)
        response = await client.get("/api/v1/live/venue", headers=auth_headers)

        assert response.status_code == 200
        body = response.json()
        assert body == {"status": "READY", "testnet": True, "mainnet_trading_enabled": False}
        assert "real-key-value" not in response.text and "real-secret-value" not in response.text

    @pytest.mark.asyncio
    async def test_live_venue_needs_a_signed_in_user(self, client: AsyncClient) -> None:
        response = await client.get("/api/v1/live/venue")
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_system_health_measures_subsystems(
        self, client: AsyncClient, admin_headers: dict, stub_binance
    ) -> None:
        """Every subsystem carries a measured healthy flag, not a fixed label."""
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        assert response.status_code == 200
        data = response.json()

        subsystems = data["subsystems"]
        assert subsystems["api_server"]["status"] == "ONLINE"
        assert subsystems["database"]["healthy"] is True
        assert "latency_ms" in subsystems["database"]

        # Every entry reports a boolean verdict that can be False.
        for name, entry in subsystems.items():
            assert "healthy" in entry, f"{name} has no health verdict"
            assert isinstance(entry["healthy"], bool)

        # The stream is disabled in tests, so it must not claim to be streaming.
        assert subsystems["market_data_stream"]["healthy"] is False
        assert subsystems["market_data_stream"]["enabled"] is False

    @pytest.mark.asyncio
    async def test_serverless_subsystems_are_not_reported_as_failures(
        self, client: AsyncClient, admin_headers: dict, stub_binance
    ) -> None:
        """On the serverless/free deploy, no Celery worker and no exchange
        credentials are the intended configuration — not an outage — so neither
        drags the system into DEGRADED."""
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        subsystems = response.json()["subsystems"]

        # No worker running + worker not expected (default) => cron mode, healthy.
        celery = subsystems["celery_workers"]
        assert celery["status"] == "CRON_MODE"
        assert celery["healthy"] is True

        # The execution engine is a config-gated capability, never a failure:
        # whether credentials are present (READY) or not (NO_CREDENTIALS, idle),
        # it reports healthy so a paper-only deploy is not flagged as degraded.
        execution = subsystems["execution_engine"]
        assert execution["status"] in {"READY", "NO_CREDENTIALS"}
        assert execution["healthy"] is True

    @pytest.mark.asyncio
    async def test_cron_mode_does_not_ping_the_broker(
        self, client: AsyncClient, admin_headers: dict, stub_binance, monkeypatch
    ) -> None:
        """With no worker expected, nothing answers a broker ping, so it only
        ever ran to its timeout and made every dashboard load seconds slower."""
        from app.api.v1.endpoints import health

        async def _must_not_run() -> None:
            raise AssertionError("broker was pinged in cron mode")

        monkeypatch.setattr(health, "_celery_status", _must_not_run)
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        assert response.status_code == 200
        assert response.json()["subsystems"]["celery_workers"]["status"] == "CRON_MODE"

    @pytest.mark.asyncio
    async def test_paper_only_deploy_probes_the_market_data_host(
        self, client: AsyncClient, admin_headers: dict, stub_binance, monkeypatch
    ) -> None:
        """Without credentials nothing uses the trading venue, so a venue that
        is geo-blocked from this region must not mark the platform degraded."""
        from app.core.config import get_settings

        monkeypatch.setattr(get_settings(), "binance_api_key", "")

        async def _venue_blocked() -> bool:
            return False

        monkeypatch.setattr(stub_binance, "ping", _venue_blocked, raising=False)
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        binance = response.json()["subsystems"]["binance_rest"]
        assert binance["host"] == "market_data"
        assert binance["healthy"] is True

    @pytest.mark.asyncio
    async def test_live_credentials_probe_the_trading_venue(
        self, client: AsyncClient, admin_headers: dict, stub_binance, monkeypatch
    ) -> None:
        """Live orders need the venue, so with credentials an unreachable venue shows."""
        from app.core.config import get_settings

        monkeypatch.setattr(get_settings(), "binance_api_key", "key")
        monkeypatch.setattr(get_settings(), "binance_secret", "secret")

        async def _venue_blocked() -> bool:
            return False

        monkeypatch.setattr(stub_binance, "ping", _venue_blocked, raising=False)
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        binance = response.json()["subsystems"]["binance_rest"]
        assert binance["host"] == "trading"
        assert binance["healthy"] is False

    @pytest.mark.asyncio
    async def test_expected_worker_that_is_down_is_reported(
        self, client: AsyncClient, admin_headers: dict, stub_binance, monkeypatch
    ) -> None:
        """A stack that runs a dedicated worker still surfaces a dead one."""
        from app.api.v1.endpoints import health
        from app.core.config import get_settings

        monkeypatch.setattr(get_settings(), "celery_worker_expected", True)

        async def _no_reply() -> tuple[bool, dict]:
            return False, {"worker_count": 0, "error": "timeout"}

        monkeypatch.setattr(health, "_celery_status", _no_reply)
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        celery = response.json()["subsystems"]["celery_workers"]
        assert celery["status"] == "UNAVAILABLE"
        assert celery["healthy"] is False

    @pytest.mark.asyncio
    async def test_system_health_reflects_a_tripped_breaker(
        self, client: AsyncClient, admin_headers: dict, stub_binance
    ) -> None:
        """Halting trading shows up in the health report."""
        await client.post("/api/v1/risk/circuit-breaker/toggle?active=true", headers=admin_headers)
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        risk = response.json()["subsystems"]["risk_engine"]
        assert risk["status"] == "CIRCUIT_BREAKER_HALT"
        assert risk["healthy"] is False


@pytest.mark.integration
class TestAIServiceHealth:
    """A configured key is not a working key.

    Reporting OPERATIONAL on key presence alone produced a probe that could not
    detect the most common real failure: a key that is valid but out of credit,
    revoked, or rate limited.
    """

    @pytest.mark.asyncio
    async def test_no_key_reports_not_configured(
        self, client: AsyncClient, admin_headers: dict, stub_binance
    ) -> None:
        """Tests run without an OpenAI key, and the probe says so."""
        response = await client.get("/api/v1/health/system", headers=admin_headers)
        ai = response.json()["subsystems"]["ai_service"]
        assert ai["status"] == "NOT_CONFIGURED"
        assert ai["healthy"] is False

    @pytest.mark.asyncio
    async def test_all_failed_calls_report_degraded(
        self, client: AsyncClient, admin_headers: dict, db_session, stub_binance, monkeypatch
    ) -> None:
        """A window where every call fell back to WAIT means the provider is failing."""
        from datetime import UTC, datetime

        from app.core.config import get_settings
        from app.models.master_models import AIDecisionLog

        monkeypatch.setattr(get_settings(), "openai_api_key", "sk-test-key")

        for _ in range(3):
            db_session.add(
                AIDecisionLog(
                    symbol="BTCUSDT",
                    model="gpt-4o",
                    confidence=0.0,
                    action="WAIT",
                    latency_ms=10,
                    token_usage={},
                    estimated_cost_usd=0.0,
                    input_snapshot={},
                    output_decision={
                        "action": "WAIT",
                        "reasoning": "Default to WAIT. Reason: AI Agent error: 429 quota exceeded",
                    },
                    timestamp=datetime.now(UTC),
                )
            )
        await db_session.commit()

        response = await client.get("/api/v1/health/system", headers=admin_headers)
        ai = response.json()["subsystems"]["ai_service"]
        assert ai["status"] == "DEGRADED"
        assert ai["healthy"] is False
        assert ai["recent_failed_calls"] == 3
        assert "quota" in ai["detail"]

    @pytest.mark.asyncio
    async def test_reasoned_waits_report_operational(
        self, client: AsyncClient, admin_headers: dict, db_session, stub_binance, monkeypatch
    ) -> None:
        """A model that answers but chooses to wait is a working provider, not a failing one."""
        from datetime import UTC, datetime

        from app.core.config import get_settings
        from app.models.master_models import AIDecisionLog

        monkeypatch.setattr(get_settings(), "openai_api_key", "sk-test-key")

        for _ in range(3):
            db_session.add(
                AIDecisionLog(
                    symbol="BTCUSDT",
                    model="gpt-4o",
                    confidence=0.4,
                    action="WAIT",
                    latency_ms=600,
                    token_usage={"total_tokens": 450},
                    estimated_cost_usd=0.001,
                    input_snapshot={},
                    output_decision={"action": "WAIT", "reasoning": "Mixed signals across timeframes; no edge."},
                    timestamp=datetime.now(UTC),
                )
            )
        await db_session.commit()

        response = await client.get("/api/v1/health/system", headers=admin_headers)
        ai = response.json()["subsystems"]["ai_service"]
        assert ai["status"] == "OPERATIONAL"
        assert ai["healthy"] is True
        assert ai["recent_wait_decisions"] == 3
        assert ai["recent_failed_calls"] == 0

    @pytest.mark.asyncio
    async def test_a_real_decision_reports_operational(
        self, client: AsyncClient, admin_headers: dict, db_session, stub_binance, monkeypatch
    ) -> None:
        """One successful directional call proves the provider works."""
        from datetime import UTC, datetime

        from app.core.config import get_settings
        from app.models.master_models import AIDecisionLog

        monkeypatch.setattr(get_settings(), "openai_api_key", "sk-test-key")

        db_session.add(
            AIDecisionLog(
                symbol="BTCUSDT",
                model="gpt-4o",
                confidence=0.8,
                action="BUY",
                latency_ms=400,
                token_usage={"total_tokens": 500},
                estimated_cost_usd=0.002,
                input_snapshot={},
                output_decision={"action": "BUY", "entry_price": 50000.0},
                timestamp=datetime.now(UTC),
            )
        )
        await db_session.commit()

        response = await client.get("/api/v1/health/system", headers=admin_headers)
        ai = response.json()["subsystems"]["ai_service"]
        assert ai["status"] == "OPERATIONAL"
        assert ai["healthy"] is True
