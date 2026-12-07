"""Represent edits to a saved plan without asking a model to reproduce its history."""

from __future__ import annotations

from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.llm.gateway import PlanningModelError
from app.models.task_tree import TaskNode, TaskStatus

Hours = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Ref = Annotated[int, Field(ge=0)]
Title = Annotated[str, Field(min_length=1)]


class NewNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    key: str | None = None
    depends_on: list[Ref | str] = Field(default_factory=list)
    expected_output: str = ""
    title: Title
    estimated_time: Hours
    description: str = ""
    children: list[NewNode] = Field(default_factory=list)


class NodeEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ref: Ref
    depends_on: list[Ref | str] | None = None
    expected_output: str | None = None
    title: Title | None = None
    description: str | None = None
    estimated_time: Hours | None = None
    children: list[Ref | NewNode] | None = None


class PlanEdits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    edits: list[NodeEdit]


def revision_outline(root: TaskNode) -> list[dict]:
    nodes = list(root.iter_nodes())
    refs = {n.task_id: i for i, n in enumerate(nodes)}
    outline = []
    locked = set()
    depths = {root.task_id: 0}
    for i, n in enumerate(nodes):
        depth = depths[n.task_id]
        row = {"ref": i, "kind": ("goal", "stage", "task", "checklist")[min(depth, 3)],
               "title": n.title, "estimated_time": n.estimated_time}
        if n.depends_on:
            row["depends_on"] = [refs[key] for key in n.depends_on]
        if n.expected_output:
            row["expected_output"] = n.expected_output
        if n.description:
            row["description"] = n.description
        if n.children:
            depths.update({c.task_id: depth + 1 for c in n.children})
            row["children"] = [refs[c.task_id] for c in n.children]
        if n.parent_id in locked or n.status in {TaskStatus.DONE, TaskStatus.SKIPPED, TaskStatus.IN_PROGRESS} or (n.actual_time or 0) > 0:
            row["locked"] = True
            locked.add(n.task_id)
        outline.append(row)
    return outline


def apply_revision(root: TaskNode, reply: dict) -> dict:
    """References are scoped to the original snapshot. An omitted field is preserved."""
    try:
        edits = PlanEdits.model_validate(reply).edits
    except ValidationError:
        raise PlanningModelError("MODEL_RESPONSE_INVALID") from None
    by_ref = {edit.ref: edit for edit in edits}
    if len(by_ref) != len(edits):
        raise PlanningModelError("MODEL_RESPONSE_INVALID")
    refs = {n.task_id: i for i, n in enumerate(root.iter_nodes())}

    identifiers = {i: key for key, i in refs.items()}
    def allocate(node):
        if node.key is not None:
            if node.key in identifiers:
                raise PlanningModelError("MODEL_RESPONSE_INVALID")
            identifiers[node.key] = uuid4().hex
        for child in node.children:
            allocate(child)
    for edit in edits:
        for child in edit.children or []:
            if isinstance(child, NewNode):
                allocate(child)

    def dependencies(values):
        try:
            return [identifiers[value] for value in values]
        except KeyError:
            raise PlanningModelError("MODEL_RESPONSE_INVALID") from None

    def new_node(node):
        return {**node.model_dump(exclude={"children", "key", "depends_on"}),
                "task_id": identifiers[node.key] if node.key is not None else uuid4().hex,
                "depends_on": dependencies(node.depends_on), "children": [new_node(child) for child in node.children]}

    def merge(node: dict) -> dict:
        edit = by_ref.pop(refs[node["task_id"]], None)
        children = node["children"]
        if edit:
            node.update(edit.model_dump(exclude={"ref", "children", "depends_on"}, exclude_none=True))
            if edit.depends_on is not None:
                node["depends_on"] = dependencies(edit.depends_on)
        if edit and edit.children is not None:
            original = {refs[c["task_id"]]: c for c in children}
            children = []
            for child in edit.children:
                if isinstance(child, NewNode):
                    children.append(new_node(child))
                elif child in original:
                    children.append(merge(original.pop(child)))
                else:
                    raise PlanningModelError("MODEL_RESPONSE_INVALID")
        else:
            children = [merge(child) for child in children]
        node["children"] = children
        return node

    result = merge(root.model_dump(mode="json"))
    if by_ref:  # Unknown references or edits to children removed by another edit.
        raise PlanningModelError("MODEL_RESPONSE_INVALID")
    return result
