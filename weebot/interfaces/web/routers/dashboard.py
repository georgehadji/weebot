"""Dashboard metrics API routes."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request

from weebot.application.cqrs.mediator import Mediator
from weebot.application.cqrs.queries import GetCostSummaryQuery
from weebot.application.ports.state_repo_port import StateRepositoryPort, all_sessions
from weebot.domain.models.session import SessionStatus
from weebot.interfaces.web.auth import current_principal
from weebot.interfaces.web.routers.ops_router import get_mediator
from weebot.interfaces.web.schemas.responses import CostData, DashboardMetricsResponse, ModelUsage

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
    mediator: Mediator = Depends(get_mediator),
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

    costs: dict = {}
    try:
        result = await mediator.query(GetCostSummaryQuery(window_hours=24 * 7))
        if result.success:
            costs = result.data
        else:
            logger.warning("Failed to query cost metrics: %s", result.error)
    except Exception as e:
        logger.warning(f"Failed to query cost metrics: {e}")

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
        daily_costs=[
            CostData(date=day, cost=d["cost"], tokens=d["tokens"])
            for day, d in costs.get("by_day", {}).items()
        ],
        model_usage=[
            ModelUsage(name=name, cost=m["cost"], usage=m["calls"])
            for name, m in costs.get("by_model", {}).items()
        ],
        total_cost=costs.get("total_cost", 0.0),
        total_tokens=costs.get("total_tokens", 0),
        cpu_usage=round(cpu_usage, 1),
        memory_usage=round(memory_usage, 1),
        db_size=db_size,
    )
