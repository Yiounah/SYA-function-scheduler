"""In-memory state store for goal context, task tree, and execution traces."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.agents.voyage.checks import TaskExecutionSample
from app.models.domain_events import DomainEvent, ReplanStrategy
from app.models.task_tree import TERMINAL_STATUSES, TaskNode, TaskStatus
from app.models.voyage import Voyage, VoyagePhase

T = TypeVar("T")


class StatusTransition(BaseModel):
    """Result object describing one status transition in the task tree."""

    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1)
    parent_id: str | None = None
    old_status: TaskStatus
    new_status: TaskStatus
    is_leaf: bool
    estimated_time: float = Field(gt=0)
    actual_time: float | None = Field(default=None, ge=0)
    transitioned_to_terminal_leaf: bool


class PlannedProject:
    """One long-horizon 课题: its voyage context plus its own task tree."""

    def __init__(self, voyage: Voyage, tree: TaskNode) -> None:
        self.voyage = voyage
        self.tree = tree


class MemoryStore:
    """Concurrency-safe in-memory store for runtime scheduling state.

    Several 课题 can run at once. Each keeps its own tree and deadline.
    The active voyage is the one most recently created or revised, which is
    what the single-tree host routes still read.
    """

    def __init__(self, event_history_maxlen: int = 2000) -> None:
        self._lock = asyncio.Lock()

        self._goal: str | None = None
        self._persona: str | None = None
        self._voyage: Voyage | None = None
        self._task_tree: TaskNode | None = None
        self._projects: list[PlannedProject] = []
        self._persisted_projects: list[PlannedProject] = []

        self._event_history: deque[DomainEvent] = deque(maxlen=event_history_maxlen)
        self._execution_log: deque[TaskExecutionSample] = deque(maxlen=event_history_maxlen)
        self._after_change: Callable[[], Awaitable[None]] | None = None

    def set_after_change(self, callback: Callable[[], Awaitable[None]] | None) -> None:
        """Run after a project mutation. The callback must not be invoked while the store lock is held."""

        self._after_change = callback

    async def _changed(self) -> None:
        if self._after_change is not None:
            try:
                await self._after_change()
            except Exception:
                # A rejected disk write must not leave a success-looking live
                # tree that disappears at the next application restart.
                await self.restore_projects(self._persisted_projects, preserve_active=True)
                raise
            self._persisted_projects = await self.list_projects()

    async def set_goal_context(self, *, goal: str, persona: str) -> None:
        """Persist latest top-level user objective and persona context."""
        async with self._lock:
            self._goal = goal
            self._persona = persona

    async def update_plan_context(
        self,
        *,
        task_id: str,
        goal: str,
        persona: str,
        deadline_days: int | None,
    ) -> None:
        """Revise one project's goal, grain, and deadline. Other 课题 stay put."""
        async with self._lock:
            project = self._project_for(task_id)
            if project is None:
                if self._voyage is None or self._task_tree is None:
                    raise ValueError("Task tree is not initialized")
                raise KeyError(task_id)
            node = project.tree.find_node(task_id)
            if node is None:
                raise KeyError(task_id)
            self._activate(project)
            project.voyage.goal = goal
            project.voyage.persona = persona
            project.voyage.deadline_days = deadline_days
            project.voyage.updated_at = datetime.now(timezone.utc)
            node.title = goal
        await self._changed()

    async def start_voyage(self, *, goal: str, persona: str, deadline_days: int | None = None) -> Voyage:
        """Open a new Voyage for one long-horizon 课题."""
        async with self._lock:
            self._goal = goal
            self._persona = persona
            self._voyage = Voyage(
                goal=goal,
                persona=persona,
                deadline_days=deadline_days,
                phase=VoyagePhase.PLANNING,
            )
            return self._voyage.model_copy(deep=True)

    async def set_voyage_phase(
        self,
        phase: VoyagePhase,
        *,
        human_gate_reason: str | None = None,
    ) -> None:
        """Advance the current Voyage state machine."""
        async with self._lock:
            if self._voyage is None:
                return
            self._voyage.phase = phase
            self._voyage.human_gate_reason = human_gate_reason
            self._voyage.updated_at = datetime.now(timezone.utc)

    async def get_voyage(self) -> Voyage | None:
        """Return a snapshot of the active Voyage, if any."""
        async with self._lock:
            return self._voyage.model_copy(deep=True) if self._voyage else None

    async def get_goal_context(self) -> tuple[str | None, str | None]:
        """Read current goal and persona context."""
        async with self._lock:
            return self._goal, self._persona

    async def append_event(self, event: DomainEvent) -> None:
        """Append domain event to bounded in-memory history."""
        async with self._lock:
            self._event_history.append(event)

    async def set_task_tree(self, root: TaskNode) -> None:
        """Append a 课题. An existing 课题 with the same root id is replaced."""
        async with self._lock:
            if self._voyage is None:
                self._voyage = Voyage(goal=root.title, persona=self._persona or "balanced")
            self._disambiguate_ids(root)
            existing = next((item for item in self._projects if item.tree.task_id == root.task_id), None)
            if existing is None:
                project = PlannedProject(voyage=self._voyage, tree=root)
                self._projects.append(project)
            else:
                existing.voyage = self._voyage
                existing.tree = root
                project = existing
            self._activate(project)
        await self._changed()

    async def restore_projects(self, projects: list[PlannedProject], *, preserve_active: bool = False) -> None:
        """Replace the in-memory list from host-owned storage. Does not write."""

        async with self._lock:
            active_id = self._task_tree.task_id if preserve_active and self._task_tree else None
            self._projects = [PlannedProject(p.voyage.model_copy(deep=True), p.tree.model_copy(deep=True)) for p in projects]
            self._persisted_projects = [PlannedProject(p.voyage.model_copy(deep=True), p.tree.model_copy(deep=True)) for p in projects]
            if self._projects:
                active = next((p for p in self._projects if p.tree.task_id == active_id), self._projects[-1])
                self._activate(active)
            else:
                self._voyage = None
                self._task_tree = None
                self._goal = None
                self._persona = None

    async def list_projects(self) -> list[PlannedProject]:
        """Return deep copies of every 课题, oldest first."""
        async with self._lock:
            return [
                PlannedProject(
                    voyage=project.voyage.model_copy(deep=True),
                    tree=project.tree.model_copy(deep=True),
                )
                for project in self._projects
            ]

    async def get_task_tree_snapshot(self) -> TaskNode | None:
        """Return a deep copy of the active task tree for single-tree routes."""
        async with self._lock:
            return self._task_tree.model_copy(deep=True) if self._task_tree else None

    async def get_subtree_snapshot(self, task_id: str) -> dict | None:
        """Return a JSON-ready subtree snapshot for targeted replanning prompts."""
        async with self._lock:
            project = self._project_for(task_id)
            if project is None:
                return None
            node = project.tree.find_node(task_id)
            if node is None:
                return None
            return node.model_dump(mode="json")

    async def mutate_tree(self, mutator: Callable[[TaskNode], T], *, activate: bool = True) -> T:
        """Apply an atomic tree mutation under lock and return mutation output."""
        async with self._lock:
            candidates = self._mutation_order()
            if not candidates:
                raise ValueError("Task tree is not initialized")
            missed: KeyError | None = None
            result: T | None = None
            changed = False
            for project in candidates:
                try:
                    result = mutator(project.tree)
                except KeyError as exc:
                    missed = exc
                    continue
                if activate:
                    self._activate(project)
                changed = True
                break
            if not changed:
                if missed is not None:
                    raise missed
                raise ValueError("Task tree is not initialized")
        await self._changed()
        return result  # type: ignore[return-value]

    async def update_task_status(
        self,
        *,
        task_id: str,
        new_status: TaskStatus,
        actual_time: float | None,
        actual_outcome: str | None = None,
    ) -> StatusTransition:
        """Update node status and append execution sample for metrics evaluation."""
        async with self._lock:
            project = self._project_for(task_id)
            if project is None:
                if not self._projects and self._task_tree is None:
                    raise ValueError("Task tree is not initialized")
                raise KeyError(f"Task node not found: {task_id}")

            self._activate(project)
            node = project.tree.find_node(task_id)
            if node is None:
                raise KeyError(f"Task node not found: {task_id}")

            old_status = node.status
            node.status = new_status
            if actual_outcome is not None:
                node.actual_outcome = actual_outcome
            if actual_time is not None:
                node.actual_time = actual_time

            sample = TaskExecutionSample(
                task_id=node.task_id,
                status=node.status,
                estimated_time=node.estimated_time,
                actual_time=node.actual_time,
            )
            self._execution_log.append(sample)

            transitioned_to_terminal_leaf = (
                node.is_leaf
                and old_status not in TERMINAL_STATUSES
                and node.status in TERMINAL_STATUSES
            )

            transition = StatusTransition(
                task_id=node.task_id,
                parent_id=node.parent_id,
                old_status=old_status,
                new_status=node.status,
                is_leaf=node.is_leaf,
                estimated_time=node.estimated_time,
                actual_time=node.actual_time,
                transitioned_to_terminal_leaf=transitioned_to_terminal_leaf,
            )
        await self._changed()
        return transition

    async def get_recent_execution_samples(self, window_size: int) -> list[TaskExecutionSample]:
        """Return a recency window of execution samples for progress evaluation."""
        async with self._lock:
            if window_size <= 0:
                return []
            return list(self._execution_log)[-window_size:]

    async def select_replan_target(self, strategy: ReplanStrategy) -> str | None:
        """Select pending branch target according to requested granularity strategy."""
        async with self._lock:
            if self._task_tree is None:
                return None

            candidates: list[tuple[int, TaskNode]] = []
            self._collect_pending_branches(self._task_tree, depth=0, bucket=candidates)
            if not candidates:
                return None

            if strategy == ReplanStrategy.FINE:
                depth, node = max(candidates, key=lambda item: item[0])
            else:
                depth, node = min(candidates, key=lambda item: item[0])

            _ = depth
            return node.task_id

    def _collect_pending_branches(
        self,
        node: TaskNode,
        *,
        depth: int,
        bucket: list[tuple[int, TaskNode]],
    ) -> None:
        """Collect internal nodes that still have pending descendants."""
        has_pending_child = any(child.has_pending_descendant() for child in node.children)
        if node.children and has_pending_child:
            bucket.append((depth, node))

        for child in node.children:
            self._collect_pending_branches(child, depth=depth + 1, bucket=bucket)

    def _activate(self, project: PlannedProject) -> None:
        """Point single-tree readers at one 课题 without touching the others."""
        self._voyage = project.voyage
        self._task_tree = project.tree
        self._goal = project.voyage.goal
        self._persona = project.voyage.persona

    def _project_for(self, task_id: str) -> PlannedProject | None:
        """Find the 课题 that owns a node id."""
        for project in self._projects:
            if project.tree.find_node(task_id) is not None:
                return project
        return None

    def _mutation_order(self) -> list[PlannedProject]:
        """Try the active 课题 first, then the rest."""
        ordered: list[PlannedProject] = []
        if self._task_tree is not None:
            active = next((item for item in self._projects if item.tree is self._task_tree), None)
            if active is not None:
                ordered.append(active)
        ordered.extend(item for item in self._projects if item not in ordered)
        return ordered

    def _known_ids(self) -> set[str]:
        ids: set[str] = set()
        for project in self._projects:
            ids.update(node.task_id for node in project.tree.iter_nodes())
        return ids

    def _disambiguate_ids(self, root: TaskNode) -> None:
        """Prefix a new tree when the model reused ids from another 课题."""
        incoming = {node.task_id for node in root.iter_nodes()}
        if self._known_ids().isdisjoint(incoming):
            return
        prefix = f"p{uuid4().hex[:6]}-"

        def rewrite(node: TaskNode) -> None:
            node.task_id = f"{prefix}{node.task_id}"
            for child in node.children:
                object.__setattr__(child, "parent_id", node.task_id)
                rewrite(child)

        rewrite(root)
