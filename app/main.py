"""FocusFlow desktop App: thin FastAPI factory around the Voyage runtime."""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agents.voyage.engine import AppContainer, build_container
from app.api import register_routes
from app.api.runtime_auth import RuntimeAuthMiddleware
from app.core.config import get_settings

# Re-exported for tests and compatibility shims.
from app.api.deps import get_container
from app.api.schemas import EventAckResponse, InitTaskRequest, UpdateTaskStatusRequest
from app.services.planning import publish_init_task, publish_status_update

__all__ = [
    "app",
    "AppContainer",
    "build_container",
    "get_container",
    "InitTaskRequest",
    "UpdateTaskStatusRequest",
    "EventAckResponse",
    "publish_init_task",
    "publish_status_update",
]


def _stop_when_host_exits() -> None:
    """The desktop host keeps stdin open for as long as it owns the service."""
    try:
        while os.read(0, 4096):
            pass
    except OSError:
        pass
    signal.raise_signal(signal.SIGTERM)
    # An abandoned inference request or event stream can stall graceful shutdown.
    time.sleep(5)
    os._exit(0)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start and stop the local Voyage runtime for the desktop App."""

    if os.environ.get("SYA_SCHEDULER_WATCH_HOST") == "1":
        threading.Thread(target=_stop_when_host_exits, daemon=True).start()
    settings = get_settings()
    logging.getLogger("uvicorn.error").info(
        "Scheduler model=%s configured=%s",
        settings.scheduler_model_name,
        bool(settings.scheduler_model_key and settings.scheduler_model_base_url),
    )
    container = build_container(settings)
    container.register()
    from app.services.planner_desk import PlannerDesk, restore_desk

    container.planner_desk = PlannerDesk()
    await restore_desk(container, container.planner_desk)

    async def save_shared_desk() -> None:
        from app.services.planner_desk import persist

        desk = container.planner_desk
        desk.revision += 1
        try:
            await persist(container, desk)
        except OSError:
            desk.revision -= 1
            raise
        desk.emit("task.updated", revision=desk.revision)
        desk.emit("timeline.changed", revision=desk.revision)

    container.memory_store.set_after_change(save_shared_desk)
    from app.models.domain_events import EventType

    async def record_completion(event) -> None:
        if event.payload.get("new_status") == "BLOCKED":
            container.planner_desk.emit("schedule.granularity_suggested", taskId=event.payload.get("task_id"), reason="blocked", eventId=event.event_id)
        if event.payload.get("new_status") == "DONE" and event.payload.get("old_status") != "DONE":
            key = event.payload["task_id"]
            node = await container.memory_store.get_subtree_snapshot(key)
            container.planner_desk.emit("schedule.task_completed", taskId=key, eventId=event.event_id,
                                        correlationId=event.correlation_id, title=node["title"],
                                        actualMinutes=round(node["actual_time"] * 60) if node["actual_time"] is not None else None,
                                        estimatedMinutes=round(node["estimated_time"] * 60),
                                        outcome=node.get("actual_outcome", ""))
            from app.services.planner_desk import persist
            await persist(container, container.planner_desk)

    container.event_bus.subscribe(EventType.TASK_STATUS_UPDATED, record_completion)
    await container.event_bus.start()
    app.state.container = container

    try:
        yield
    finally:
        await container.event_bus.stop()


app = FastAPI(
    title="FocusFlow",
    version="0.1.0",
    description=(
        "Planner API for other SYA modules. "
        "/api/v1 keeps the project list, revise, translation, tree, and voyage. "
        "/api/scheduler keeps the host bridge and still reads the active tree."
    ),
    lifespan=lifespan,
)
app.add_middleware(RuntimeAuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_methods=["*"],
    allow_headers=["*"],
)
register_routes(app)
