"""Dashboard metrics API routes."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request

from weebot.application.ports.event_store_port import EventStorePort
from weebot.application.ports.state_repo_port import StateRepositoryPort, all_sessions
from weebot.domain.models.session import SessionStatus
from weebot.interfaces.web.auth import current_principal
from weebot.interfaces.web.schemas.responses import DashboardMetricsResponse, ModelUsage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/dashboard", tags=["dashboard"])


async def get_state_repo(request: Request) -> StateRepositoryPort:
    """Resolve StateRepositoryPort from the application DI container."""
    container = request.app.state.container
    return container.get(StateRepositoryPort)


@router.get("/metrics", response_model=DashboardMetricsResponse)
async def get_dashboard_metrics(
    http_request: Request,
    state_repo: StateRepositoryPort = Depends(get_state_repo),
) -> DashboardMetricsResponse:
    """Get dashboard metrics including sessions, costs, and system stats."""
    # Get session counts from the state repository via the DI container
    total_sessions = 0
    active_sessions = 0
    completed_sessions = 0

    try:
        # The caller's sessions only, as GET /api/sessions (F58).
        sessions = await all_sessions(state_repo, user_id=await current_principal(http_request))
        total_sessions = len(sessions)
        active_sessions = sum(1 for s in sessions if s.status == SessionStatus.RUNNING)
        completed_sessions = sum(1 for s in sessions if s.status == SessionStatus.COMPLETED)
    except Exception as e:
        logger.warning(f"Failed to query session metrics: {e}")

    # Recorded LLM calls of the last 7 days. Nothing records a per-day split, a request rate or
    # a response time, so those stay empty instead of being made up.
    costs: dict = {}
    try:
        event_store = http_request.app.state.container.get(EventStorePort)
        costs = await event_store.get_cost_window(24 * 7)
        model_usage = [
            ModelUsage(name=name, cost=m["cost"], usage=m["calls"])
            for name, m in costs["by_model"].items()
        ]
    except Exception as e:
        logger.warning(f"Failed to query cost metrics: {e}")
        costs, model_usage = {}, []

    # Get system metrics
    cpu_usage = 0.0
    memory_usage = 0.0
    try:
        import psutil  # type: ignore[import-untyped]

        cpu_usage = psutil.cpu_percent(interval=0.1)
        memory = psutil.virtual_memory()
        memory_usage = memory.percent
    except ImportError:
        pass

    # Database size — read from the session store file if available
    db_size = "0 MB"
    try:
        from pathlib import Path

        from weebot.config.constants import DB_SESSIONS_PATH

        db_path = Path(DB_SESSIONS_PATH)
        if db_path.exists():
            size_bytes = db_path.stat().st_size
            if size_bytes < 1024 * 1024:
                db_size = f"{size_bytes / 1024:.1f} KB"
            else:
                db_size = f"{size_bytes / (1024 * 1024):.1f} MB"
    except Exception:
        pass

    return DashboardMetricsResponse(
        total_sessions=total_sessions,
        active_sessions=active_sessions,
        completed_sessions=completed_sessions,
        model_usage=model_usage,
        total_cost=costs.get("total_cost", 0.0),
        total_tokens=costs.get("total_tokens", 0),
        cpu_usage=round(cpu_usage, 1),
        memory_usage=round(memory_usage, 1),
        db_size=db_size,
    )
