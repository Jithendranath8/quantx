"""
QuantX — System Health Center REST API Endpoints.

Reports the real state of every subsystem: API, database, Redis, Celery
workers, the Binance REST API, the market data stream, the AI service, the
execution engine, and the risk engine.

Every value here is measured. The previous version returned literals
("redis_cache": "CONNECTED", "celery_workers": "ACTIVE", freshness 0.4s), so
the health dashboard was structurally incapable of reporting an outage.
"""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.single_shot import FALLBACK_REASONING_PREFIX
from app.connectors.binance_client import get_binance_client
from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.core.dependencies import CurrentUser, DBSession, RateLimiter, SuperUser
from app.core.logging import get_logger
from app.core.metrics import SYSTEM_HEALTH_GAUGE
from app.core.redis import get_redis_client
from app.models.master_models import AIDecisionLog
from app.services.risk_state_service import RiskStateService
from app.websockets.binance_stream import (
    get_stream_manager,
    is_stream_owner,
    read_stream_status,
)
from app.websockets.gateway import manager as ws_manager

logger = get_logger(__name__)
router = APIRouter(prefix="/health", tags=["Health Center"])

PROBE_TIMEOUT_SECONDS = 5.0
STALE_MARKET_DATA_SECONDS = 30.0
# Window of recent AI decisions consulted when judging provider health.
AI_HEALTH_WINDOW_HOURS = 24


async def _timed(coro: Any) -> tuple[bool, float, str | None]:
    """Run a probe with a timeout, returning (ok, latency_ms, error)."""
    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(coro, timeout=PROBE_TIMEOUT_SECONDS)
        return bool(result), (time.perf_counter() - started) * 1000, None
    except TimeoutError:
        return False, PROBE_TIMEOUT_SECONDS * 1000, "timeout"
    except Exception as exc:
        return False, (time.perf_counter() - started) * 1000, str(exc)


@router.get(
    "/stream",
    summary="Market data stream availability",
    dependencies=[Depends(RateLimiter("health_stream", max_requests=120))],
)
async def stream_status(user: CurrentUser) -> dict[str, Any]:
    """Report whether a live WebSocket subscription is worth opening.

    The frontend checks this before connecting: ingestion is off unless
    MARKET_STREAM_ENABLED is set, and a socket that will never receive a
    message is worse than not opening one.
    """
    settings = get_settings()
    # Only one worker owns the stream, so in-process metrics are zeros in every
    # other worker. Prefer the record the owner publishes to Redis and fall
    # back to local metrics when this worker is the owner (or none is running).
    shared = await read_stream_status()
    if shared is None:
        stream = get_stream_manager()
        shared = {
            "status": stream.metrics.connection_status,
            "messages_received": stream.metrics.messages_received,
            "age_seconds": stream.metrics.age_seconds,
            "candles_persisted": stream.persister.persisted_count,
            "persist_failures": stream.persister.failed_flushes,
        }
    age = shared.get("age_seconds")
    return {
        "enabled": settings.market_stream_enabled,
        "status": shared.get("status"),
        "symbols": settings.market_stream_symbol_list,
        "intervals": settings.market_stream_interval_list,
        "messages_received": shared.get("messages_received"),
        "age_seconds": None if age is None or age == float("inf") else round(age, 2),
        "active_connections": ws_manager.count,
        # Closed bars written straight from the stream. If this stays at zero
        # while messages climb, the live feed is running but the stored history
        # is not advancing -- which is what made charts lag the price ticker.
        "candles_persisted": shared.get("candles_persisted"),
        "persist_failures": shared.get("persist_failures"),
        "is_owner": is_stream_owner(),
    }


@router.get(
    "/system",
    summary="Comprehensive system health status",
    # Each call probes the broker and the exchange, so it is throttled.
    dependencies=[Depends(RateLimiter("health_system", max_requests=20))],
)
async def system_health_center(user: SuperUser, db: DBSession) -> dict[str, Any]:
    """Probe every subsystem and report measured status.

    Operators (superusers, granted with ``python -m app.cli grant-operator``)
    only: the report describes the deployment, not the caller's account, and
    every call probes shared infrastructure. The redaction below is kept as a
    second line of defence should the route ever be opened up again.
    """
    settings = get_settings()
    subsystems: dict[str, Any] = {}
    is_operator = bool(user.is_superuser)
    user_id = user.id

    # ── Database ─────────────────────────────────────────────────────
    async def _db_probe() -> bool:
        return (await db.execute(text("SELECT 1"))).scalar() == 1

    db_ok, db_ms, db_err = await _timed(_db_probe())
    subsystems["database"] = _entry(db_ok, db_ms, db_err)

    # Everything that needs the database is read now, and the transaction is
    # ended before the slow external probes below. Holding the pooled
    # connection across them let a few concurrent calls exhaust the pool.
    ai_status = await _ai_service_status(db, settings, None if is_operator else user_id)
    risk_state = await RiskStateService(db).get_or_create(user_id)
    halted = risk_state.circuit_breaker_active
    risk_entry = {
        "status": "CIRCUIT_BREAKER_HALT" if halted else "ACTIVE",
        "healthy": not halted,
        "reason": risk_state.circuit_breaker_reason,
        "daily_loss_usd": risk_state.daily_loss_usd,
    }
    await db.commit()

    # ── Redis ────────────────────────────────────────────────────────
    async def _redis_probe() -> bool:
        client = await get_redis_client()
        return bool(await client.ping())

    redis_ok, redis_ms, redis_err = await _timed(_redis_probe())
    subsystems["redis_cache"] = _entry(redis_ok, redis_ms, redis_err)

    # ── Celery workers (real broker ping) ────────────────────────────
    if not settings.celery_worker_expected:
        # Serverless / free-tier deploy: periodic jobs run via the scheduled
        # cron endpoint, not an always-on worker. No worker is the intended
        # design here, so report it as such rather than as an outage. The
        # broker is not pinged: with no worker to answer, the ping always ran
        # to its full timeout, adding seconds to every dashboard load and
        # leaving a blocked thread behind each time.
        celery_status, celery_healthy = "CRON_MODE", True
        celery_detail: dict[str, Any] = {"worker_count": 0}
    else:
        celery_ok, celery_detail = await _celery_status()
        celery_status, celery_healthy = ("ACTIVE", True) if celery_ok else ("UNAVAILABLE", False)
    subsystems["celery_workers"] = {
        "status": celery_status,
        "healthy": celery_healthy,
        **celery_detail,
    }

    # ── Binance REST ─────────────────────────────────────────────────
    # Probe the host this deploy actually depends on. Without exchange
    # credentials nothing reaches the trading venue: prices, candles, depth and
    # paper fills all read the public market-data mirror. Pinging the venue
    # anyway reported DISCONNECTED from regions Binance geo-blocks, flagging a
    # paper-only deploy as degraded over a host it never uses. With credentials
    # the venue is what live orders need, so that is what gets probed.
    live_creds = bool(settings.binance_api_key and settings.binance_secret)
    client = get_binance_client()
    binance_probe = client.ping() if live_creds else client.ping_market_data()
    binance_ok, binance_ms, binance_err = await _timed(binance_probe)
    subsystems["binance_rest"] = {
        **_entry(binance_ok, binance_ms, binance_err),
        "testnet": settings.binance_testnet,
        "host": "trading" if live_creds else "market_data",
    }

    # ── Market data stream freshness ─────────────────────────────────
    stream = get_stream_manager()
    shared_stream = await read_stream_status()
    if shared_stream is None:
        stream_status_label = stream.metrics.connection_status
        age = stream.metrics.age_seconds
        messages = stream.metrics.messages_received
    else:
        stream_status_label = shared_stream.get("status", "UNKNOWN")
        age = shared_stream.get("age_seconds", float("inf"))
        messages = shared_stream.get("messages_received", 0)
    stream_fresh = settings.market_stream_enabled and age <= STALE_MARKET_DATA_SECONDS
    subsystems["market_data_stream"] = {
        "status": stream_status_label,
        "healthy": stream_fresh,
        "enabled": settings.market_stream_enabled,
        "age_seconds": None if age == float("inf") else round(age, 2),
        "messages_received": messages,
        "reconnect_count": stream.metrics.reconnect_count,
    }

    # ── WebSocket gateway ────────────────────────────────────────────
    subsystems["websocket_gateway"] = {
        "status": "ONLINE",
        "healthy": True,
        "active_connections": ws_manager.count,
    }

    # ── AI service ───────────────────────────────────────────────────
    # A configured key is not a working key: it can be revoked, rate limited,
    # or out of credit. Reporting OPERATIONAL on key presence alone gives a
    # health check that cannot detect the most common real failure. The recent
    # decision log is consulted instead, which costs nothing and reflects what
    # actually happened on the last calls.
    subsystems["ai_service"] = ai_status

    # ── Execution engine ─────────────────────────────────────────────
    # No exchange credentials is a safe, valid configuration — the platform runs
    # paper-only without them and live trading is gated behind explicit flags —
    # so the engine is reported healthy (idle), not as a failure. It only trades
    # live when credentials AND the two mainnet flags are all set.
    creds = live_creds
    subsystems["execution_engine"] = {
        "status": "READY" if creds else "NO_CREDENTIALS",
        "healthy": True,
        "mainnet_trading_enabled": settings.mainnet_trading_enabled,
        "detail": None
        if creds
        else "No exchange credentials set; live execution disabled (paper trading only).",
    }

    # ── Risk engine (persisted state) ────────────────────────────────
    subsystems["risk_engine"] = risk_entry

    subsystems["api_server"] = {"status": "ONLINE", "healthy": True}

    # Critical subsystems determine the overall verdict; optional ones
    # (stream, AI, exchange credentials) degrade but do not fail the system.
    critical = ["database", "redis_cache", "api_server"]
    overall_ok = all(subsystems[name]["healthy"] for name in critical)
    degraded = not all(s.get("healthy", True) for s in subsystems.values())

    SYSTEM_HEALTH_GAUGE.set(1 if overall_ok else 0)

    if not is_operator:
        _redact_operational_detail(subsystems)

    return {
        "status": "HEALTHY" if overall_ok and not degraded else ("DEGRADED" if overall_ok else "UNHEALTHY"),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "subsystems": subsystems,
    }


# Fields that describe the deployment itself and are of no use to an ordinary
# user: where the model is hosted and which workers exist. They are stripped
# from non-operator responses. ``mainnet_trading_enabled`` deliberately stays:
# the live-trading page uses it to warn that orders move real funds.
_OPERATOR_ONLY_FIELDS = ("endpoint", "workers")


def _redact_operational_detail(subsystems: dict[str, Any]) -> None:
    """Remove deployment detail from a health report, in place."""
    for entry in subsystems.values():
        if not isinstance(entry, dict):
            continue
        for field in _OPERATOR_ONLY_FIELDS:
            entry.pop(field, None)
        # A raw probe error can quote hostnames, credentials in URLs or driver
        # internals. Say that it failed, not how.
        if entry.get("error"):
            entry["error"] = "probe failed"


async def _ai_service_status(db: AsyncSession, settings: Any, user_id: Any = None) -> dict[str, Any]:
    """Report AI availability from configuration plus recent call outcomes.

    Args:
        user_id: Count only this user's decisions. None counts everyone's and
            is used for operators only.
    """
    # A self-hosted endpoint needs no key, so key presence is not the test.
    if not settings.agent_runtime_configured:
        return {
            "status": "NOT_CONFIGURED",
            "healthy": False,
            "model": settings.openai_model,
            "detail": (
                "No AI provider set. Provide ANTHROPIC_API_KEY, OPENAI_API_KEY, or "
                "OPENAI_BASE_URL for a local or alternative OpenAI-compatible endpoint."
            ),
        }

    provider = settings.resolved_llm_provider
    if provider == "anthropic":
        identity = {"provider": provider, "model": settings.anthropic_model, "endpoint": "https://api.anthropic.com"}
    else:
        identity = {
            "provider": provider,
            "model": settings.openai_model,
            "endpoint": settings.openai_base_url or "https://api.openai.com/v1",
        }

    since = datetime.now(UTC) - timedelta(hours=AI_HEALTH_WINDOW_HOURS)
    reasoning = AIDecisionLog.output_decision["reasoning"].astext
    rows = (
        await db.execute(
            select(
                func.count().label("total"),
                func.sum(case((AIDecisionLog.action == "WAIT", 1), else_=0)).label("waits"),
                func.sum(case((reasoning.startswith(FALLBACK_REASONING_PREFIX), 1), else_=0)).label("failures"),
            ).where(
                AIDecisionLog.timestamp >= since,
                *([AIDecisionLog.user_id == user_id] if user_id is not None else []),
            )
        )
    ).one()

    total = int(rows.total or 0)
    if total == 0:
        return {
            "status": "CONFIGURED",
            "healthy": True,
            **identity,
            "detail": "Provider configured; no decisions yet in the health window.",
        }

    # A WAIT the model reasoned its way to is a working provider being cautious.
    # Only the analyst's fallback WAIT means the call itself failed, so the
    # service is degraded only when every recent call ended in that fallback.
    failures = int(rows.failures or 0)
    failing = failures == total
    return {
        "status": "DEGRADED" if failing else "OPERATIONAL",
        "healthy": not failing,
        **identity,
        "recent_decisions": total,
        "recent_wait_decisions": int(rows.waits or 0),
        "recent_failed_calls": failures,
        "detail": (
            "Every recent provider call failed and fell back to WAIT. Check the "
            "provider's status, and the key's quota if one is in use."
            if failing
            else None
        ),
    }


def _entry(ok: bool, latency_ms: float, error: str | None) -> dict[str, Any]:
    """Shape one probe result."""
    return {
        "status": "CONNECTED" if ok else "DISCONNECTED",
        "healthy": ok,
        "latency_ms": round(latency_ms, 2),
        "error": error,
    }


async def _celery_status() -> tuple[bool, dict[str, Any]]:
    """Ping Celery workers over the broker.

    ``control.ping`` is a blocking call, so it runs off the event loop.
    """
    def _ping() -> list[dict[str, Any]]:
        return celery_app.control.ping(timeout=1.0) or []

    try:
        replies = await asyncio.wait_for(asyncio.to_thread(_ping), timeout=PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return False, {"worker_count": 0, "error": str(exc)}

    return bool(replies), {
        "worker_count": len(replies),
        "workers": [name for reply in replies for name in reply],
    }
