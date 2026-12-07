"""Bounded changes to pending work units with stable lineage and total effort."""
from __future__ import annotations

import math
import re
from typing import Any
from uuid import uuid4

from app.models.task_tree import TaskNode, TaskStatus
from app.services.timeline import minutes

TARGETS = {'finer': 30, 'standard': 45, 'coarser': 60}


def adjustable(node: TaskNode) -> bool:
    return node.status in {TaskStatus.PENDING, TaskStatus.BLOCKED} and not (node.actual_time or 0)


def target_minutes(level: str, supplied: int | None) -> int:
    if level == 'custom':
        if type(supplied) is not int or not 5 <= supplied <= 120:
            raise ValueError('Custom targetMinutes must be an integer between 5 and 120.')
        return supplied
    if level not in TARGETS:
        raise ValueError('Choose finer, standard, coarser, or custom.')
    if supplied is not None and (type(supplied) is not int or supplied != TARGETS[level]):
        raise ValueError(f'{level} is fixed at {TARGETS[level]} minutes. Choose custom for another duration.')
    return TARGETS[level]


def _sources(node: TaskNode) -> list[str]:
    return node.source_task_ids or [node.task_id]


def _base_title(title: str) -> str:
    return re.sub(r' · Part \d+/\d+$', '', title)


def _compatible(left: TaskNode, right: TaskNode) -> bool:
    return (left.status, left.scheduled_date, left.deadline) == (right.status, right.scheduled_date, right.deadline)


def _split(node: TaskNode, target: int) -> list[TaskNode]:
    if node.estimated_time * 60 <= target + 1e-8:
        return [node]
    total = minutes(node.estimated_time)
    count = max(2, math.ceil(node.estimated_time * 60 / target))
    whole, extra = divmod(total, count)
    pieces, used_hours = [], 0.0
    title = _base_title(node.title)
    for index in range(count):
        piece = node.model_copy(deep=True)
        if index:
            piece.task_id = uuid4().hex
        piece.estimated_time = (whole + (index < extra)) / 60 if index < count - 1 else node.estimated_time - used_hours
        used_hours += piece.estimated_time
        piece.title = f'{title} · Part {index + 1}/{count}'
        piece.source_task_ids = list(dict.fromkeys([*_sources(node), node.task_id]))
        # The draft explains this mechanical edit once. Preserve the user's
        # instructions rather than repeatedly appending a generated disclaimer.
        if pieces:
            piece.depends_on = [pieces[-1].task_id]
        pieces.append(piece)
    return pieces


def _merge(group: list[TaskNode]) -> TaskNode:
    first = group[0].model_copy(deep=True)
    first.estimated_time = sum(n.estimated_time for n in group)
    first.title = ' + '.join(dict.fromkeys(_base_title(n.title) for n in group))
    first.expected_output = '\n'.join(dict.fromkeys(n.expected_output for n in group if n.expected_output))
    first.depends_on = list(dict.fromkeys(k for n in group for k in n.depends_on if k not in {m.task_id for m in group}))
    first.description = '\n'.join(dict.fromkeys(n.description for n in group if n.description))
    first.source_task_ids = list(dict.fromkeys(source for n in group for source in [*_sources(n), n.task_id]))
    return first


def _rewrite(run, level, target, replacements, internal_links):
    pieces, last_piece = [], {}
    for node in run:
        units = _split(node, target) if level != 'coarser' else [node]
        last_piece[node.task_id] = units[-1].task_id
        internal_links.update((right.task_id, left.task_id) for left, right in zip(units, units[1:]))
        pieces.extend(units)
    groups = []
    for piece in pieces:
        if (not groups or level == 'finer' or not _compatible(groups[-1][-1], piece)
                or sum(n.estimated_time for n in groups[-1]) + piece.estimated_time > target / 60 + 1e-8):
            groups.append([])
        groups[-1].append(piece)
    result, merged_ids = [], {}
    for group in groups:
        combined = _merge(group) if len(group) > 1 else group[0]
        result.append(combined)
        merged_ids.update((n.task_id, combined.task_id) for n in group)
    replacements.update((key, merged_ids[last]) for key, last in last_piece.items())
    return result


def adjust(root: TaskNode, task_id: str, level: str, target: int, *, eligible: set[str] | None = None) -> dict[str, Any]:
    """Modify a copied tree and return a whole-project before/after summary."""
    before = list(root.iter_leaves())
    before_data = {n.task_id: n.model_dump() for n in before}
    chosen = root.find_node(task_id)
    selected = {n.task_id for n in chosen.iter_leaves() if adjustable(n)} if chosen else set()
    # A longer custom leaf target reuses the existing adjacent-sibling merge
    # scope, never another parent, an executed item, or a remote project.
    if chosen and chosen.is_leaf and chosen.parent_id and (level == 'coarser' or level == 'custom' and chosen.estimated_time * 60 < target):
        parent = root.find_node(chosen.parent_id)
        siblings = parent.children
        index = next(i for i, n in enumerate(siblings) if n.task_id == chosen.task_id)
        used = chosen.estimated_time * 60
        for sequence in (range(index + 1, len(siblings)), range(index - 1, -1, -1)):
            for i in sequence:
                neighbour = siblings[i]
                if neighbour.children or not adjustable(neighbour) or not _compatible(chosen, neighbour) or used + neighbour.estimated_time * 60 > target + 1e-8:
                    break
                selected.add(neighbour.task_id)
                used += neighbour.estimated_time * 60
    if eligible is not None:
        selected.intersection_update(eligible)
    # Never rewrite prerequisites already attached to a protected execution record.
    selected.difference_update(key for leaf in before if not adjustable(leaf) for key in leaf.depends_on)
    replacements, internal_links = {}, set()
    changes = []
    affected = set()
    for parent in list(root.iter_nodes()):
        if not parent.children or any(n.children for n in parent.children):
            continue
        result, run = [], []
        def flush():
            if not run:
                return
            rewritten = _rewrite(run, level, target, replacements, internal_links)
            if [n.model_dump() for n in run] != [n.model_dump() for n in rewritten]:
                rewritten_data = {n.task_id: n.model_dump() for n in rewritten}
                affected.update(n.task_id for n in run if rewritten_data.get(n.task_id) != n.model_dump())
                changes.append({'sourceTaskIds': list(dict.fromkeys(source for n in run for source in _sources(n))), 'afterTaskIds': [n.task_id for n in rewritten], 'beforeTitles': [n.title for n in run], 'afterTitles': [n.title for n in rewritten], 'beforeMinutes': round(sum(n.estimated_time for n in run) * 60, 6), 'afterMinutes': round(sum(n.estimated_time for n in rewritten) * 60, 6)})
            result.extend(rewritten)
            run.clear()
        for child in parent.children:
            if child.task_id in selected:
                run.append(child)
            else:
                flush()
                result.append(child)
        flush()
        parent.children = result
    after = list(root.iter_leaves())
    for node in after:
        if adjustable(node) and node.depends_on:
            # Internal links between pieces point to the preceding piece itself.
            node.depends_on = list(dict.fromkeys(
                dep if (node.task_id, dep) in internal_links else replacements.get(dep, dep)
                for dep in node.depends_on))
    preserved = sum(n.task_id in before_data and n.model_dump() == before_data[n.task_id] for n in after)
    return {'scope': 'project', 'scopeTaskId': task_id, 'changed': bool(changes), 'beforeCount': len(before), 'afterCount': len(after), 'beforeMinutes': round(sum(n.estimated_time for n in before) * 60, 6), 'afterMinutes': round(sum(n.estimated_time for n in after) * 60, 6), 'preservedCount': preserved, 'affectedCount': len(affected), 'targetMinutes': target, 'changes': changes}
