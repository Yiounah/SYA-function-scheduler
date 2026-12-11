"""Acceptance of ranked drafts, evidence-backed notes and dependency-aware planning."""
from datetime import datetime
from itertools import groupby
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.test_planner_acceptance import application
from app.models.task_tree import TaskStatus
from app.services.calendar import build_slots, slot_minutes
from app.services.granularity import adjust
from app.services.plan_evaluator import dependency_graph, evaluation_matrix, simulated_orders
from tests.test_adjustments import project, tree, work


class SchedulerPipelineTests(unittest.TestCase):
    def setUp(self):
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"SYA_SCHEDULER_DATA_DIR": self.state}))
        self.app = application()
        self.client = self.enterContext(TestClient(self.app))
        self.gateway = self.app.state.container.llm_gateway

    def post(self, path, body):
        response = self.client.post("/api/scheduler/" + path, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def commit(self, draft):
        return self.post(f"plans/{draft['draftId']}/commit", {"expectedRevision": draft["baseRevision"], "requestId": draft["draftId"]})

    def test_new_model_plan_expands_group_dependencies_before_ranking(self):
        root = tree((15, 20))
        later = tree((10, 15), "later").children[0]
        later.depends_on = ["p-stage"]
        later.children[0].depends_on = ["p-task"]
        later.find_node("later-1").depends_on = ["p-0", "later-0"]
        root.children.append(later)
        raw = root.model_dump(mode="json")
        with patch.object(self.gateway, "generate_task_tree", return_value=raw) as generate:
            draft = self.post("plans/preview", {"goal": "Prepare a report"})
        schema = generate.await_args.kwargs["response_schema"]["properties"]["candidates"]["items"]
        for _ in range(3):
            self.assertEqual(schema["properties"]["depends_on"]["maxItems"], 0)
            schema = schema["properties"]["children"]["items"]
        self.assertEqual(schema["properties"]["depends_on"]["items"]["type"], "string")
        stage = draft["tree"]["children"][1]
        task = stage["children"][0]
        self.assertEqual(stage["depends_on"], [])
        self.assertEqual(task["depends_on"], [])
        self.assertEqual(task["children"][0]["depends_on"], ["p-0", "p-1"])
        self.assertEqual(task["children"][1]["depends_on"], ["p-0", "p-1", "later-0"])
        self.assertFalse(Path(self.state, "planner.json").exists())
        manual = self.client.post("/api/scheduler/plans/preview", json={"tree": raw})
        self.assertEqual(manual.json()["error"]["code"], "INVALID_DEPENDENCY")

    def test_generated_group_dependencies_cannot_hide_unknown_ids_or_cycles(self):
        root = tree((15, 20))
        for prerequisite in ("missing", "p-stage", "p-1"):
            with self.subTest(prerequisite=prerequisite):
                root.children[0].depends_on = [prerequisite]
                with patch.object(self.gateway, "generate_task_tree", return_value=root.model_dump()):
                    response = self.client.post("/api/scheduler/plans/preview", json={"goal": "Prepare a report"})
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["error"]["code"], "INVALID_DEPENDENCY")
        self.assertFalse(self.app.state.container.planner_desk.drafts)

    def test_reject_invalid_branch_then_repair_and_confirm_highest(self):
        weak = tree((90, 10))
        weak.find_node("p-0").title = "Read"
        weak.find_node("p-0").description = ""
        invalid = weak.model_copy(deep=True)
        invalid.find_node("p-1").depends_on = ["p-1"]
        strong = tree((10, 15))
        strong.find_node("p-0").depends_on = ["p-1"]
        strong.find_node("p-1").expected_output = "One extracted result"
        async def generate(**kwargs):
            context = kwargs["context"]
            if "evaluationFeedback" in context:
                self.assertTrue(any(i["nodeId"] == "p-0" for i in context["evaluationFeedback"]["issues"]))
                return {"candidates": [strong.model_dump()]}
            return {"candidates":[weak.model_dump(), invalid.model_dump()]}
        with patch.object(self.gateway, "generate_task_tree", side_effect=generate):
            draft = self.post("plans/preview", {"goal": "Analyze a paper", "deadline_days":1})
        review = draft["evaluation"]
        self.assertEqual(review["rejected"][0]["code"], "INVALID_DEPENDENCY")
        self.assertEqual(review["selectedCandidate"], 3)
        self.assertEqual(review["selectedScore"], 100)
        self.assertEqual(draft["executionOrder"], ["p-1","p-0"])
        self.assertFalse(Path(self.state, "planner.json").exists())
        self.commit(draft)
        saved = work(self.app.state.container.planner_desk.slots)
        self.assertEqual(saved, work(draft["proposedSlots"]))
        # A checklist item can span multiple work slots at a break or day boundary.
        self.assertEqual([
            (task_id, sum(slot_minutes(slot) for slot in slots))
            for task_id, slots in groupby(saved, key=lambda slot: slot["taskId"])
        ], [("p-1", 15), ("p-0", 10)])

    def test_local_alternative_preserves_other_branches_and_never_invents_progress(self):
        root = tree((12, 60))
        leaf, pending = list(root.iter_leaves())
        leaf.title, leaf.status, leaf.actual_time = "Extract paper A", TaskStatus.DONE, .2
        pending.title = "Read paper B"
        self.post("plans/confirm", {"tree": root.model_dump(mode="json")})
        stored = Path(self.state, "planner.json").read_bytes()
        async def replan(goal, steps, constraints):
            self.assertEqual(constraints["workingMemory"]["progress"][0]["actualMinutes"], 12)
            if "review" in constraints:
                return {s["id"]: leaf.title for s in steps}
            return {"candidates":[{s["id"]: leaf.title for s in steps},
                                  {s["id"]: "Record distinct metric " + str(i) for i,s in enumerate(steps)}]}
        with patch.object(self.gateway, "_api_key", "fixture"), patch.object(self.gateway, "replan_steps", side_effect=replan):
            with patch.object(self.gateway, "_base_url", "http://fixture.invalid"):
                draft = self.post("granularity/preview", {"taskId": pending.task_id, "shouldSplit":True, "focusSessionId":"run"})
        self.assertEqual(draft["evaluation"]["selectedCandidate"], 2)
        self.assertEqual(Path(self.state, "planner.json").read_bytes(), stored)
        self.commit(draft)
        leaves = draft["tree"]["children"][0]["children"][0]["children"]
        self.assertEqual(leaves[0]["actual_time"], .2)
        self.assertTrue(all(n["actual_time"] is None for n in leaves[1:]))

    def test_scoped_agent_edits_cannot_escape_the_selected_subtask(self):
        root = tree((15,30))
        sibling = tree((15,), "other").children[0].children[0]
        root.children[0].children.append(sibling)
        original = self.post("plans/confirm", {"tree":root.model_dump(mode="json")})
        def options(goal, nodes, context):
            outside = next(n for n in nodes if n["title"] == sibling.children[0].title and n["ref"] > 4)
            self.assertTrue(outside["locked"])
            return {"candidates":[{"edits":[{"ref":outside["ref"],"title":"Changed outside the scope"}]},
                {"edits":[{"ref":2,"children":[3,4,{"title":"Write a finding","estimated_time":.25,
                                                  "expected_output":"A cited finding","depends_on":[4]}]}]}]}
        with patch.object(self.gateway,"revise_plan",side_effect=options):
            draft = self.post("plans/preview", {"goal":root.title, "projectId":original["projectId"],"scopeTaskId":"p-task"})
        self.assertEqual(draft["evaluation"]["rejected"][0]["code"],"INVALID_SCOPE")
        self.assertEqual(draft["evaluation"]["selectedCandidate"],2)
        tasks = draft["tree"]["children"][0]["children"]
        self.assertEqual(tasks[0]["children"][-1]["depends_on"],["p-1"])
        self.assertEqual(tasks[1],original["tree"]["children"][0]["children"][1])
        self.commit(draft)

    def test_preferences_require_confirmation_and_matrix_calibration_is_traceable(self):
        root = tree((30, 30, 30), "study")
        root.title = "Paper reading"
        for node in root.iter_leaves():
            node.status, node.actual_time = TaskStatus.DONE, .25
        self.post("plans/confirm", {"tree": root.model_dump(mode="json")})
        notes_url = "/api/scheduler/memory/notes"
        info = self.client.get(notes_url).json()["data"]
        self.assertEqual(info["suggestions"][0]["estimateFactor"], .5)
        invalid = {**info["suggestions"][0], "evidenceIds":["imagined"]}
        with patch.object(self.gateway, "suggest_preferences", return_value=[invalid, info["suggestions"][0]]):
            derived = self.post("memory/notes/suggest", {})
        self.assertEqual(len(derived["suggestions"]), 1)
        self.assertFalse(Path(self.state, "TIPS.md").exists())
        draft = self.post("plans/preview", {"goal":"Research", "allowSample":True})
        saved = self.client.put(notes_url, json={"expectedRevision":info["revision"], "notes":derived["suggestions"]})
        self.assertEqual(saved.status_code, 200)
        self.assertIn(info["suggestions"][0]["text"], Path(self.state,"TIPS.md").read_text())
        self.assertEqual(self.client.post(f"/api/scheduler/plans/{draft['draftId']}/commit", json={
            "expectedRevision":draft["baseRevision"],"requestId":"stale"}).status_code,409)
        next_draft = self.post("plans/preview", {"goal":"Read a paper","allowSample":True})
        matrix = next_draft["evaluation"]["matrix"]
        self.assertEqual(matrix["rules"]["durationMultiplier"], .5)
        self.assertGreater(matrix["weights"]["timing"],25)
        self.assertTrue(matrix["evidence"])

    def test_finish_to_start_across_days_and_split_lineage(self):
        root = tree((25, 90, 20))
        dependent, predecessor, independent = list(root.iter_leaves())
        dependent.depends_on = [predecessor.task_id]
        self.assertGreater(len(simulated_orders(root)),1)
        adjust(root, predecessor.task_id, "finer",25)
        dependency_graph(root)
        prereq = root.find_node(dependent.depends_on[0])
        self.assertNotEqual(prereq.task_id, predecessor.task_id)
        slots = work(build_slots([project(root)], {"workStart":"09:00","workEnd":"10:00"}))
        self.assertLessEqual(max(s["endTime"] for s in slots if s["taskId"] == prereq.task_id),
                             min(s["startTime"] for s in slots if s["taskId"] == dependent.task_id))
        prereq.status = TaskStatus.BLOCKED
        self.assertNotIn(dependent.task_id, [s["taskId"] for s in work(build_slots([project(root)],{}))])
        self.assertEqual(independent.status, TaskStatus.PENDING)

    def test_replanning_starts_after_observation_and_preserves_actual_slots(self):
        owner = project(tree((15, 20)))
        routine = {"timezone": "Asia/Shanghai", "workStart": "09:00", "workEnd": "18:00"}
        old = work(build_slots([owner], routine))
        owner.tree.find_node("p-0").status = TaskStatus.DONE
        owner.voyage.scheduling_from = datetime.fromisoformat("2026-11-02T15:32:15+08:00")
        slots = work(build_slots([owner], routine, old))
        self.assertEqual(slots[0]["startTime"], old[0]["startTime"])
        self.assertEqual((slots[1]["date"], slots[1]["start"]), ("2026-11-02", "15:33"))

    def test_matrix_tracks_repeated_acceptance_of_more_checkable_plans(self):
        memory = {"confirmedNotes": [], "actualExamples": [], "interventions": [
            {"revision": n, "kind": "model", "improvedCriteria": ["deliverable"]} for n in range(1,4)]}
        matrix = evaluation_matrix(memory)
        self.assertEqual(matrix["weights"]["deliverable"], 30)
        self.assertIn({"rule": "deliverable", "acceptedRevisions": [1,2,3]}, matrix["evidence"])
