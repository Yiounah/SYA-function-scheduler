"""Evidence used by the planner. Only confirmed preferences enter future plans."""
from collections import defaultdict
from pathlib import Path
import re
from statistics import median
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.models.task_tree import TaskStatus
from app.services.research_skills import research_skills

ACTIVITIES = {
    "reading": r"论文|文献|paper|literature|article",
    "engineering": r"环境|工程|编程|依赖安装|implement|setup|install|debug|environment|build",
    "reasoning": r"推导|证明|derive|derivation|proof|theorem",
}


def activity(title):
    # Specific technical work takes precedence over a broad paper/project title.
    for key in ("reasoning", "engineering", "reading"):
        if re.search(ACTIVITIES[key], title, re.I):
            return key
    return "general"


def leaf_activities(root):
    def visit(node, inherited):
        kind = activity(node.title)
        if kind == "general":
            kind = inherited
        if not node.children:
            yield node, kind
        for child in node.children:
            yield from visit(child, kind)
    return visit(root, "general")


class Preference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidenceIds: list[str] = Field(default_factory=list, max_length=30)
    text: str = Field(min_length=1, max_length=300, pattern=r"^[^\r\n]+$")
    activity: str = Field(pattern=r"^(general|reading|engineering|reasoning)$")
    preferredStart: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    estimateFactor: float = Field(default=1, ge=0.25, le=4, allow_inf_nan=False)


def memory_context(projects, owner, goal, events, notes):
    kind = activity(goal)
    facts, examples = [], []
    for project in projects:
        for leaf, task_type in leaf_activities(project.tree):
            if project is not owner and (kind == "general" or kind != task_type):
                continue
            record = {"id": leaf.task_id, "title": leaf.title[:220], "status": leaf.status.value,
                      "activity": task_type, "estimatedMinutes": round(leaf.estimated_time * 60),
                      "actualMinutes": round(leaf.actual_time * 60) if leaf.actual_time is not None else None,
                      "dependsOn": leaf.depends_on, "outcome": leaf.actual_outcome}
            if project is owner:
                facts.append(record)
            if leaf.status == TaskStatus.DONE and leaf.actual_time and (kind == "general" or task_type == kind):
                examples.append(record)
    interventions = [e["payload"]["adjustment"] for e in events if e["payload"].get("adjustment")
                     and (owner and e["payload"].get("projectId") == owner.voyage.voyage_id
                          or kind != "general" and e["payload"]["adjustment"].get("activity") == kind)]
    hierarchy = [{"id": n.task_id, "parent": n.parent_id, "title": n.title[:220]} for n in owner.tree.iter_nodes()
                 if n.children] if owner else []
    return {"hierarchy": hierarchy, "progress": facts, "actualExamples": examples[-30:], "interventions": interventions[-20:],
            "confirmedNotes": [n for n in notes if n["activity"] in ("general", kind) or
                               (owner and any(r["activity"] == n["activity"] for r in facts))],
            "skills": research_skills(goal)}


def suggest_notes(projects):
    groups = defaultdict(list)
    for project in projects:
        for leaf, kind in leaf_activities(project.tree):
            if kind != "general" and leaf.status == TaskStatus.DONE and leaf.actual_time and leaf.estimated_time:
                groups[kind].append((leaf.task_id, leaf.actual_time / leaf.estimated_time))
    suggested = []
    for kind, entries in groups.items():
        if len(entries) < 3:
            continue
        ratio = round(max(.25, min(4., median(r for _, r in entries))), 2)
        if .85 <= ratio <= 1.15:
            continue
        label = {"reading": "文献阅读", "engineering": "工程", "reasoning": "推导"}[kind]
        suggested.append({"activity": kind, "text": f"{label}任务按原估时的 {ratio:g} 倍安排。",
                          "estimateFactor": ratio, "evidenceIds": [key for key, _ in entries[-10:]]})
    return suggested


def sync_tips(directory: Path, notes):
    path = directory / "TIPS.md"
    if not notes and not path.exists():
        return
    content = "# Scheduler preferences\n\n" + "".join(
        f"- [{n['activity']}] {n['text']}" + (f" · {n['preferredStart']}" if n.get('preferredStart') else "") + "\n"
        for n in notes)
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return
    temp = directory / f".tips-{uuid4().hex}.tmp"
    try:
        temp.write_text(content, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)

def evidence_for_notes(projects, config):
    work_log = config.get("focusflow", {}).get("workLog") or []
    logged = {row["taskId"]: row["minute"] for row in work_log if isinstance(row, dict)
              and isinstance(row.get("taskId"), str) and type(row.get("minute")) is int}
    rows = []
    for project in projects:
        for node, kind in leaf_activities(project.tree):
            if node.status == TaskStatus.DONE and node.actual_time:
                rows.append({"id": node.task_id, "activity": kind, "title": node.title[:160],
                             "estimatedMinutes": round(node.estimated_time * 60), "actualMinutes": round(node.actual_time * 60),
                             "loggedMinute": logged.get(node.task_id)})
    return rows[-100:]
