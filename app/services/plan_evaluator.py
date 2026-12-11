"""Compare decompositions using one evidence-backed matrix per planning request."""
from collections import Counter
from graphlib import TopologicalSorter
from hashlib import sha256
import json
import heapq
from statistics import median
import re
import unicodedata

from app.models.task_tree import TaskStatus
from app.services.timeline import minutes


def dependency_graph(root):
    leaves = {n.task_id: n for n in root.iter_leaves()}
    if any(n.children and n.depends_on for n in root.iter_nodes()):
        raise ValueError("Only checklist items can have prerequisites.")
    graph = {key: set(n.depends_on) for key, n in leaves.items()}
    if any(not deps.issubset(leaves) for deps in graph.values()):
        raise ValueError("A prerequisite must name a checklist item in the same project.")
    tuple(TopologicalSorter(graph).static_order())
    return graph


def simulated_orders(root):
    """Bounded ready-list rollouts; completing a simulated step releases its successors only in this rollout."""
    leaves = list(root.iter_leaves())
    positions = {leaf.task_id: i for i, leaf in enumerate(leaves)}
    graph = dependency_graph(root)
    pending = {n.task_id: n for n in leaves if n.status in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS)}
    done = {n.task_id for n in leaves if n.status == TaskStatus.DONE}
    orders = []
    for policy in ("outline", "short-first", "alternative"):
        branched = False
        indegree, followers, ready, order = {}, {}, [], []
        def priority(key):
            node = pending[key]
            return (node.status != TaskStatus.IN_PROGRESS, node.deadline or "9999",
                    node.estimated_time if policy == "short-first" else 0, positions[key], key)
        for key in pending:
            deps = graph[key] - done
            indegree[key] = len(deps)
            for dep in deps:
                followers.setdefault(dep, []).append(key)
            if not deps:
                heapq.heappush(ready, priority(key))
        while ready:
            selected = heapq.heappop(ready)
            if policy == "alternative" and ready and not branched:
                alternate = heapq.heappop(ready)
                heapq.heappush(ready, selected)
                selected, branched = alternate, True
            key = selected[-1]
            order.append(key)
            for child in followers.get(key, []):
                indegree[child] -= 1
                if indegree[child] == 0:
                    heapq.heappush(ready, priority(child))
        if order not in orders:
            orders.append(order)
    return orders


def evaluation_matrix(memory):
    weights = {"firstStep": 25, "deliverable": 25, "repetition": 25, "timing": 25}
    evidence = []
    overruns = [r["id"] for r in memory["actualExamples"] if r["actualMinutes"] > r["estimatedMinutes"] * 1.2]
    if len(overruns) >= 3:
        weights["timing"] += 10
        evidence.append({"rule": "timing", "taskIds": overruns})
    edits = [r for r in memory["interventions"] if r.get("kind") in ("granularity", "manual")]
    if len(edits) >= 3:
        weights["firstStep"] += 10
        evidence.append({"rule": "firstStep", "revisions": [r["revision"] for r in edits]})
    for rule in weights:
        revisions = [r["revision"] for r in memory["interventions"] if rule in r.get("improvedCriteria", [])]
        if len(revisions) >= 3:
            weights[rule] += 5
            evidence.append({"rule": rule, "acceptedRevisions": revisions})
    for note in memory["confirmedNotes"]:
        if note.get("estimateFactor", 1) != 1 or note.get("preferredStart"):
            weights["timing"] += 5
            evidence.append({"rule": "timing", "confirmedPreference": note["text"]})
            break
    ratios = [r["actualMinutes"] / r["estimatedMinutes"] for r in memory["actualExamples"] if r["estimatedMinutes"]]
    if len(ratios) >= 3:
        evidence.append({"rule": "durationMultiplier", "taskIds": [r["id"] for r in memory["actualExamples"]]})
    rules = {"durationMultiplier": round(min(2., max(.5, median(ratios))), 2) if len(ratios) >= 3 else 1.}
    version = sha256(json.dumps([weights, rules, evidence], sort_keys=True).encode()).hexdigest()[:10]
    return {"version": f"matrix-v1-{version}", "weights": weights, "rules": rules, "evidence": evidence}


def title_key(title):
    return " ".join(unicodedata.normalize("NFKC", title).casefold().split())


def assess(root, order, memory, matrix, target, capacity=None, scope=None):
    pending = {n.task_id: n for n in root.iter_leaves()
               if n.status == TaskStatus.PENDING and (scope is None or n.task_id in scope)}
    issues = []
    reachable = set(order)
    multiplier = matrix["rules"]["durationMultiplier"]
    def issue(node, rule, reason):
        issues.append({"nodeId": node.task_id, "title": node.title, "criterion": rule, "reason": reason})
    seen = {title_key(r["title"]) for r in memory["progress"] if r["status"] == "DONE"}
    first = next((pending[key] for key in order if key in pending), None)
    vague = {"研究", "阅读", "继续", "准备", "research", "read", "continue", "work on it", "prepare"}
    if pending and first is None:
        issue(next(iter(pending.values())), "firstStep", "当前没有可开始的清单项，请先处理受阻的前置步骤。")
    if first and (minutes(first.estimated_time) * multiplier > target or len(first.title.strip()) < 4
                  or title_key(first.title) in vague):
        issue(first, "firstStep", "将首步缩小到可用时长，并写明可以立即执行的动作。")
    for n in pending.values():
        key = title_key(n.title)
        completion = n.expected_output.strip() or n.description.strip()
        if not completion or title_key(completion) in {"done", "complete", "完成", key}:
            issue(n, "deliverable", "补充可检查的产物或完成条件。")
        if key in seen or re.search(r" · part \d+/\d+$", key):
            issue(n, "repetition", "核对已完成的工作，给这一步命名独立产物。")
        seen.add(key)
        if minutes(n.estimated_time) * multiplier > target or n.task_id not in reachable:
            issue(n, "timing", "检查前置步骤和可用时长，调整顺序或拆短。")
    if first and capacity is not None and sum(minutes(n.estimated_time) for n in pending.values()) > capacity:
        issue(first, "timing", "总工作量超过期限内的可用时间，请缩小范围或延长期限。")
    counts = Counter(x["criterion"] for x in issues)
    weights = matrix["weights"]
    scores = {k: max(0, 1 - counts[k] / (1 if k == "firstStep" else max(1, len(pending)))) for k in weights}
    score = round(100 * sum(weights[k] * v for k, v in scores.items()) / sum(weights.values()), 2)
    return {"score": score, "criteria": scores, "issues": issues, "simulatedOrder": order}


def simulated_finish(tree, order, intervals):
    # Relative working days are local to this hypothetical rollout.
    durations = {leaf.task_id: minutes(leaf.estimated_time) for leaf in tree.iter_leaves()}
    elapsed = sum(durations[key] for key in order)
    per_day = sum(end - start for start, end in intervals)
    days, offset = divmod(max(0, elapsed - 1), per_day)
    for start, end in intervals:
        if offset < end - start:
            return {"workMinutes": elapsed, "dayOffset": days,
                    "finishMinute": start + offset + (1 if elapsed else 0)}
        offset -= end - start


def rank_plans(trees, memory, target, capacity=None, scope=None, intervals=None, scope_task_id=None, candidate_ids=None):
    matrix = evaluation_matrix(memory)
    reports = []
    by_id = dict(zip(candidate_ids or range(1, len(trees) + 1), trees, strict=True))
    for candidate_id, tree in by_id.items():
        if scope_task_id:
            scope = {n.task_id for n in tree.find_node(scope_task_id).iter_leaves()}
        for order in simulated_orders(tree):
            report = assess(tree, order, memory, matrix, target, capacity, scope)
            if intervals:
                report["timing"] = simulated_finish(tree, order, intervals)
            reports.append({"candidate": candidate_id, **report})
    best = max(reports, key=lambda r: r["score"])
    return by_id[best["candidate"]], {"matrix": matrix, "selectedCandidate": best["candidate"],
                                         "selectedScore": best["score"], "candidates": reports}
