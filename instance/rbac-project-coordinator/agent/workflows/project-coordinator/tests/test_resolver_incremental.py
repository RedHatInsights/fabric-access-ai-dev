"""Incremental plans cannot silently change unrelated work."""

import copy
import sys
import types
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKFLOWS / "project-coordinator"))
sys.path.insert(0, str(WORKFLOWS / "project-planner"))
jira_stub = types.ModuleType("jira_mcp")
jira_stub.jira_call = lambda *_args, **_kwargs: None
jira_stub.jira_cleanup = lambda: None
sys.modules.setdefault("jira_mcp", jira_stub)
from resolver_incremental import full_plan_reason, incremental_errors  # noqa: E402


def plan():
    return {"questions": [], "parking": [], "tickets": [
        {"id": "RHCLOUD-1", "summary": "One", "dependencies": []},
        {"id": "RHCLOUD-2", "summary": "Two", "dependencies": ["RHCLOUD-1"]},
        {"id": "RHCLOUD-3", "summary": "Three", "dependencies": []},
        {"id": "RHCLOUD-4", "summary": "Four", "dependencies": []},
    ]}


def test_only_the_affected_ticket_and_its_neighbours_can_change():
    original = plan()
    revised = copy.deepcopy(original)
    revised["tickets"][0]["summary"] = "Updated"
    revised["tickets"][1]["summary"] = "Neighbour adjusted"
    revised["tickets"][2]["phase"] = "phase:02"
    actions = [{"type": "refine", "ticket": "RHCLOUD-1"}]
    assert incremental_errors(original, revised, actions) == []
    revised["tickets"][2]["summary"] = "Unrelated change"
    assert "RHCLOUD-3" in incremental_errors(original, revised, actions)[0]


def test_falls_back_for_stale_or_broad_plans_and_epic_questions():
    original = plan()
    actions = [{"type": "refine", "ticket": "RHCLOUD-1"}]
    assert full_plan_reason(original, actions, current=True) is None
    assert "no longer current" in full_plan_reason(original, actions, current=False)
    assert "more than half" in full_plan_reason(original, actions + [{"type": "refine", "ticket": "RHCLOUD-3"}], current=True)
    original["questions"] = [{"id": "Q-1"}]
    assert "Epic-scoped" in full_plan_reason(original, actions, current=True)


def test_incremental_graph_cannot_activate_a_dependent_of_parked_work():
    original = plan()
    revised = copy.deepcopy(original)
    revised["parking"] = [{"key": "RHCLOUD-1", "reasons": [{"type": "manual"}]}]
    errors = incremental_errors(original, revised, [{"type": "park", "ticket": "RHCLOUD-1"}])
    assert "RHCLOUD-2" in errors[0]
