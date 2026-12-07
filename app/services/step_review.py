"""Use the current task's progress to draft and review titles for pending work."""

from collections import defaultdict
import re
import unicodedata

from app.agents.voyage.engine import AppContainer
from app.core.llm.gateway import PlanningModelError
from app.models.task_tree import TaskNode, TaskStatus
from app.services.granularity import adjustable
from app.services.research_skills import research_skills
from app.services.timeline import minutes


def _key(title: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", title).casefold().split())


def _review(steps, titles, existing):
    """Flag exact repetitions within a task and untouched mechanical split labels."""
    seen = defaultdict(set)
    feedback = {}
    for step in steps:
        task = step["taskRef"]
        title = titles[step["id"]]
        key = _key(title)
        if key in existing[task] or key in seen[task]:
            feedback[step["id"]] = "This title repeats a sibling action. Name the distinct deliverable for this unit."
        elif key == _key(step["title"]) and re.search(r" · part \d+/\d+$", key):
            feedback[step["id"]] = "Replace the part number with the specific action and its output."
        seen[task].add(key)
    return feedback


async def describe_pending_steps(container: AppContainer, root: TaskNode, ids: set[str], context: dict, *, alternatives: list[TaskNode] | None = None) -> list[str]:
    steps = []
    nodes = {}
    existing = defaultdict(set)
    memory = {}
    for parent in root.iter_nodes():
        selected = [n for n in parent.children if n.is_leaf and n.task_id in ids and adjustable(n)]
        if not selected:
            continue
        selected_ids = {n.task_id for n in selected}
        progress = []
        for child in parent.children:
            if child.task_id in selected_ids or child.status == TaskStatus.SKIPPED:
                continue
            existing[parent.task_id].add(_key(child.title))
            if child.status in {TaskStatus.DONE, TaskStatus.IN_PROGRESS} or child.actual_time:
                progress.append({"title": child.title[:200], "status": child.status.value,
                                 "actualMinutes": round(child.actual_time * 60) if child.actual_time is not None else None})
        memory[parent.task_id] = {"progress": progress[-6:],
                                  "skills": research_skills(parent.title + "\n" + "\n".join(n.title for n in selected))}
        for node in selected:
            nodes[node.task_id] = node
            steps.append({"id": node.task_id, "title": node.title, "description": node.description,
                          "taskRef": parent.task_id, "task": parent.title, "minutes": minutes(node.estimated_time)})

    alternative_titles = {}
    previous_titles = defaultdict(list)
    warnings = []
    for start in range(0, len(steps), 24):
        batch = steps[start:start + 24]
        task_refs = dict.fromkeys(step["taskRef"] for step in batch)
        constraints = {**context, "taskContext": {
            ref: {**memory[ref], "priorBatchTitles": previous_titles[ref][-6:]} for ref in task_refs
        }}
        gateway = container.llm_gateway
        titles = await gateway.replan_steps(root.title, batch, constraints)
        if isinstance(titles.get("candidates"), list):
            options = titles["candidates"]
            titles = options[0]
            if len(options) > 1:
                alternative_titles.update(options[1])
        feedback = _review(batch, titles, existing)
        if feedback:
            repair = [s for s in batch if s["id"] in feedback]
            issues = {s["id"]: {"title": titles[s["id"]], "reason": feedback[s["id"]]} for s in repair}
            peers = {s["id"]: titles[s["id"]] for s in batch if s["id"] not in feedback}
            try:
                corrected = await gateway.replan_steps(root.title, repair, {
                    **constraints, "review": {"rubric": "step-titles-v1", "issues": issues, "acceptedTitles": peers}})
                titles.update(corrected)
            except PlanningModelError:
                # The first candidate satisfies the ID/title contract and is still reviewable.
                pass
            unresolved = _review(batch, titles, existing)
            if unresolved:
                examples = list(dict.fromkeys(titles[key] for key in unresolved))[:3]
                warnings.append("Check these step titles before confirming: " + " / ".join(examples))
        for step in batch:
            title = titles[step["id"]]
            nodes[step["id"]].title = title
            existing[step["taskRef"]].add(_key(title))
            previous_titles[step["taskRef"]].append(title[:200])
    if alternative_titles and alternatives is not None:
        alt = root.model_copy(deep=True)
        for node in alt.iter_leaves():
            if node.task_id in alternative_titles:
                node.title = alternative_titles[node.task_id]
        alternatives.append(alt)
    return warnings
