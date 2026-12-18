"""A direct revision must preserve the plan graph and parking invariants."""

import copy
import sys
import types
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKFLOWS / "project-coordinator"))
sys.path.insert(0, str(WORKFLOWS / "project-planner"))
jira_stub = types.ModuleType("jira_mcp")
jira_stub.jira_call = lambda *_args, **_kwargs: None
jira_stub.jira_cleanup = lambda: None
sys.modules.setdefault("jira_mcp", jira_stub)
from resolver_direct import DirectRevisionError, draft_direct_revision  # noqa: E402


def fixture():
    ready = {key: True for key in ("clear_goal", "verifiable_done", "one_pr_scope",
                                   "touched_modules_known", "dependencies_known")}
    tickets = [
        {"id": "RHCLOUD-1", "dependencies": [], "criterion_ids": ["AC-1"], "readiness": ready,
         "routing": {"lane": "human"}},
        {"id": "RHCLOUD-2", "dependencies": ["RHCLOUD-1"], "criterion_ids": ["AC-1"], "readiness": ready,
         "routing": {"lane": "human"}},
        {"id": "RHCLOUD-3", "dependencies": [], "criterion_ids": [], "readiness": ready,
         "routing": {"lane": "human"}},
    ]
    plan = {"tickets": tickets, "questions": [], "parking": [],
            "criteria": [{"id": "AC-1", "status": "covered"}]}
    inputs = {"tickets": {}, "routes": [], "manual": {}, "blockers": {ticket["id"]: [] for ticket in tickets},
              "blocker_statuses": {ticket["id"]: {"status": "New", "in_epic": True} for ticket in tickets}}
    return plan, inputs


def accepted(action):
    return {"id": "A-1", **action, "decision": {"outcome": "accepted", "author": "human", "comment_id": "123"}}


def test_parking_propagates_to_dependents_and_defers_only_covered_work():
    plan, inputs = fixture()
    original = copy.deepcopy((plan, inputs))
    result = draft_direct_revision(plan, inputs, [accepted({"type": "park", "ticket": "RHCLOUD-1", "proposal": "Waiting"})])
    parking = {entry["key"]: entry["reasons"] for entry in result["plan"]["parking"]}
    assert set(parking) == {"RHCLOUD-1", "RHCLOUD-2"}
    assert parking["RHCLOUD-2"] == [{"type": "dependent_of", "ancestors": ["RHCLOUD-1"]}]
    assert result["plan"]["criteria"][0]["status"] == "deferred"
    assert (plan, inputs) == original


def test_dependency_cycles_and_unaccepted_actions_are_rejected():
    plan, inputs = fixture()
    with pytest.raises(DirectRevisionError, match="cycle"):
        draft_direct_revision(plan, inputs, [accepted({"type": "add_dependency", "ticket": "RHCLOUD-1", "blocker": "RHCLOUD-2"})])
    with pytest.raises(DirectRevisionError, match="human acceptance"):
        draft_direct_revision(plan, inputs, [{"id": "A-1", "type": "park", "ticket": "RHCLOUD-1", "proposal": "Waiting"}])


def test_unpark_requires_every_reason_to_be_resolved():
    plan, inputs = fixture()
    plan["questions"] = [{"id": "Q-1", "scope": "tickets", "ticket_ids": ["RHCLOUD-1"]}]
    inputs["manual"] = {"RHCLOUD-1": [{"reason": "Waiting", "author": "Pat", "source_comment": "120"}]}
    with pytest.raises(DirectRevisionError, match="still has a parking reason"):
        draft_direct_revision(plan, inputs, [accepted({"type": "unpark", "ticket": "RHCLOUD-1"})])


def test_epic_scope_answer_requires_planner_review():
    plan, inputs = fixture()
    plan["questions"] = [{"id": "Q-1", "scope": "epic", "ticket_ids": ["RHCLOUD-1"]}]
    with pytest.raises(DirectRevisionError, match="Epic-scoped"):
        draft_direct_revision(plan, inputs, [accepted({"type": "answer", "ticket": "RHCLOUD-1", "question": "Q-1",
                                                       "proposal": "A decision"})])


def test_direct_revision_does_not_unpark_unrelated_work_when_a_blocker_changes():
    plan, inputs = fixture()
    plan["parking"] = [
        {"key": "RHCLOUD-1", "reasons": [{"type": "external_dependency", "blocker": "RHCLOUD-900",
                                          "status": "In Progress", "in_epic": False}]},
        {"key": "RHCLOUD-2", "reasons": [{"type": "dependent_of", "ancestors": ["RHCLOUD-1"]}]},
    ]
    inputs["blockers"]["RHCLOUD-1"] = [{"key": "RHCLOUD-900", "status": "Done", "in_epic": False}]
    with pytest.raises(DirectRevisionError, match="unrelated parked ticket"):
        draft_direct_revision(plan, inputs, [accepted({"type": "park", "ticket": "RHCLOUD-3", "proposal": "Waiting"})])


def test_verified_answer_clears_question_parking_and_its_dependent():
    plan, inputs = fixture()
    plan["questions"] = [{"id": "Q-1", "scope": "tickets", "ticket_ids": ["RHCLOUD-1"]}]
    plan["parking"] = [
        {"key": "RHCLOUD-1", "reasons": [{"type": "question", "question_ids": ["Q-1"]}]},
        {"key": "RHCLOUD-2", "reasons": [{"type": "dependent_of", "ancestors": ["RHCLOUD-1"]}]},
    ]
    plan["criteria"][0]["status"] = "deferred"
    action = {"id": "A-1", "type": "answer", "kind": "factual", "acceptance": "automatic",
              "ticket": "RHCLOUD-1", "question": "Q-1", "proposal": "The endpoint exists.",
              "answer_record": {"source_comment_id": "123"}}
    revised = draft_direct_revision(plan, inputs, [action])["plan"]
    assert revised["parking"] == []
    assert revised["questions"] == []
    assert revised["criteria"][0]["status"] == "covered"
    assert revised["question_resolutions"][0]["answer_comment_id"] == "123"


def test_new_dependency_uses_live_blocker_status_to_park_its_target():
    plan, inputs = fixture()
    result = draft_direct_revision(plan, inputs, [accepted({"type": "add_dependency", "ticket": "RHCLOUD-3",
                                                            "blocker": "RHCLOUD-1"})])
    reason = result["plan"]["parking"][0]
    assert reason["key"] == "RHCLOUD-3"
    assert reason["reasons"] == [{"type": "external_dependency", "blocker": "RHCLOUD-1",
                                   "status": "New", "in_epic": True}]
    del inputs["blocker_statuses"]["RHCLOUD-1"]
    with pytest.raises(DirectRevisionError, match="verified Jira status"):
        draft_direct_revision(plan, inputs, [accepted({"type": "add_dependency", "ticket": "RHCLOUD-3",
                                                       "blocker": "RHCLOUD-1"})])
