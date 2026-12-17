"""Offline checks for the early repository mapping gate."""

import hashlib
import importlib
import json
import sys
import types
from pathlib import Path

import pytest
import yaml

PLANNER_DIR = Path(__file__).resolve().parents[1]
COORDINATOR_DIR = PLANNER_DIR.parent / "project-coordinator"
COORDINATOR_FOLLOW_UP = (
    "The Coordinator will review this mapping on its next run and follow up here. "
    "Please wait for the Coordinator's update."
)


@pytest.fixture
def modules(monkeypatch):
    jira = types.ModuleType("jira_mcp")
    jira.jira_call = lambda *_args, **_kwargs: None
    jira.jira_cleanup = lambda: None
    monkeypatch.setitem(sys.modules, "jira_mcp", jira)
    monkeypatch.syspath_prepend(str(COORDINATOR_DIR))
    monkeypatch.syspath_prepend(str(PLANNER_DIR))
    names = ("coordinator_helpers", "actions", "plan_contract", "repository_review", "planner")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    coordinator = importlib.import_module("coordinator_helpers")
    monkeypatch.setattr(coordinator, "coordinator_bot_id", lambda: "jira-bot")
    return importlib.import_module("planner"), importlib.import_module("actions")


def manifest():
    snapshot = {
        "RHCLOUD-102": {"summary": "Config schema", "description": "Add a permission schema"},
        "RHCLOUD-103": {"summary": "Config rules", "description": "Add validation rules"},
    }
    snapshot_hash = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "control_key": "RHCLOUD-101", "comment_id": "504", "request_id": "a" * 64,
        "plan_version": 1,
        "parent": {"key": "RHCLOUD-100", "repo_labels": ["repo:rbac-config"]},
        "ticket_snapshot_hash": snapshot_hash,
        "ticket_snapshot": snapshot,
        "available_repositories": ["rbac-config", "insights-rbac"],
        "implementation_tickets": [
            {"key": "RHCLOUD-102", "summary": "Config schema", "description": "Add a permission schema"},
            {"key": "RHCLOUD-103", "summary": "Config rules", "description": "Add validation rules"},
        ],
    }


def test_unknown_mapping_is_visible_but_plan_can_continue(modules, monkeypatch, tmp_path):
    planner, _ = modules
    review = {"tickets": [
        {"ticket_id": "RHCLOUD-102", "repository": "rbac-config", "reason": "Config schema change"},
        {"ticket_id": "RHCLOUD-103", "repository": None, "reason": "Which service owns this change?"},
    ]}
    manifest_path = tmp_path / "manifest.json"
    review_path = tmp_path / "repository-review.yaml"
    manifest_path.write_text(json.dumps(manifest()))
    review_path.write_text(yaml.safe_dump(review))
    control = {"key": "RHCLOUD-101", "comments": []}
    monkeypatch.setattr(planner, "current_manifest_request", lambda _: {"parent": {"key": "RHCLOUD-100"}})
    monkeypatch.setattr(planner, "get_issue", lambda *_args, **_kwargs: control)

    def post(_tool, args):
        control["comments"].append({"id": "600", "body": args["comment"], "author": {"account_id": "jira-bot"}})
        return {"id": "600"}

    monkeypatch.setattr(planner, "call", post)
    result = planner.publish_repository_review(manifest_path, review_path)
    assert result["status"] == "needs_input"
    assert result["unresolved"] == ["RHCLOUD-103"]
    body = control["comments"][0]["body"]
    assert "| # | Ticket | Repository | Evidence or question |" in body
    assert "| 1 | RHCLOUD-102 | rbac-config |" in body
    assert "| 2 | RHCLOUD-103 | Needs human input |" in body
    assert "planner will still draft a plan" in body
    assert f"\n\n---\n{COORDINATOR_FOLLOW_UP}\n\n" in body
    assert "### Possible next steps" not in body
    assert "**Commands**" not in body
    assert "/coord plan" not in body
    assert body.splitlines()[-1] == "Repository review request: 504"
    assert "Planner request comment: 504" not in body
    planner.require_repository_review(manifest(), None)
    plan = {
        "tickets": [
            {"id": "RHCLOUD-102", "routing": {"lane": "agent", "repository": "rbac-config"}},
            {"id": "RHCLOUD-103", "routing": {"lane": "human", "repository": None}},
        ],
        "questions": [{"id": "Q-1", "question": "Which repository owns this change?", "ticket_ids": ["RHCLOUD-103"]}],
    }
    planner.require_repository_review(manifest(), plan)


def test_resolved_mapping_is_required_and_bound_to_plan(modules, monkeypatch, tmp_path):
    planner, _ = modules
    data = manifest()
    review = {"tickets": [
        {"ticket_id": "RHCLOUD-102", "repository": "rbac-config", "reason": "Config schema"},
        {"ticket_id": "RHCLOUD-103", "repository": "rbac-config", "reason": "Config rules"},
    ]}
    manifest_path, review_path = tmp_path / "manifest.json", tmp_path / "review.yaml"
    manifest_path.write_text(json.dumps(data))
    review_path.write_text(yaml.safe_dump(review))
    control = {"key": "RHCLOUD-101", "comments": []}
    monkeypatch.setattr(planner, "current_manifest_request", lambda _: {"parent": {"key": "RHCLOUD-100"}})
    monkeypatch.setattr(planner, "get_issue", lambda *_args, **_kwargs: control)

    def post(_tool, args):
        control["comments"].append({"id": "601", "body": args["comment"], "author": {"account_id": "jira-bot"}})
        return {"id": "601"}

    monkeypatch.setattr(planner, "call", post)
    assert planner.publish_repository_review(manifest_path, review_path)["status"] == "ready"
    assert planner.publish_repository_review(manifest_path, review_path)["status"] == "ready"
    assert len(control["comments"]) == 1
    body = control["comments"][0]["body"]
    assert COORDINATOR_FOLLOW_UP in body
    assert "**Commands**" not in body
    plan = {"tickets": [
        {"id": "RHCLOUD-102", "routing": {"lane": "agent", "repository": "insights-rbac"}},
        {"id": "RHCLOUD-103", "routing": {"lane": "agent", "repository": "rbac-config"}},
    ], "questions": []}
    with pytest.raises(ValueError, match="differs from the published repository review"):
        planner.require_repository_review(data, plan)
    plan["tickets"][0]["routing"]["repository"] = "rbac-config"
    plan["tickets"][1]["routing"]["repository"] = "rbac-config"
    planner.require_repository_review(data, plan)


def test_missing_repo_label_is_reported_but_does_not_stop_plan(modules, monkeypatch, tmp_path):
    planner, _ = modules
    data = manifest()
    review = {"tickets": [
        {"ticket_id": "RHCLOUD-102", "repository": "insights-rbac", "reason": "API change"},
        {"ticket_id": "RHCLOUD-103", "repository": "rbac-config", "reason": "Config change"},
    ]}
    manifest_path, review_path = tmp_path / "manifest.json", tmp_path / "review.yaml"
    manifest_path.write_text(json.dumps(data))
    review_path.write_text(yaml.safe_dump(review))
    control = {"key": "RHCLOUD-101", "comments": []}
    monkeypatch.setattr(planner, "current_manifest_request", lambda _: {"parent": {"key": "RHCLOUD-100"}})
    monkeypatch.setattr(planner, "get_issue", lambda *_args, **_kwargs: control)
    monkeypatch.setattr(planner, "call", lambda _tool, args: control["comments"].append({"id": "602", "body": args["comment"], "author": {"account_id": "jira-bot"}}) or {"id": "602"})
    result = planner.publish_repository_review(manifest_path, review_path)
    assert result["unresolved"] == ["RHCLOUD-102"]
    body = control["comments"][0]["body"]
    assert "Repository context is not loaded for these mappings" in body
    assert "repo:insights-rbac" in body
    assert COORDINATOR_FOLLOW_UP in body
    assert "Add each label" not in body


def test_repo_labels_on_control_and_child_resolve_mappings(modules, monkeypatch, tmp_path):
    planner, _ = modules
    data = manifest()
    data["parent"]["repo_labels"] = []
    data["control"] = {"repo_labels": ["repo:insights-rbac"]}
    data["implementation_tickets"][0]["repo_labels"] = ["repo:rbac-config"]
    review = {"tickets": [
        {"ticket_id": "RHCLOUD-102", "repository": "rbac-config", "reason": "Child label and code fit the configuration repository"},
        {"ticket_id": "RHCLOUD-103", "repository": "insights-rbac", "reason": "Control ticket label and code fit the RBAC service"},
    ]}
    manifest_path, review_path = tmp_path / "manifest.json", tmp_path / "review.yaml"
    manifest_path.write_text(json.dumps(data))
    review_path.write_text(yaml.safe_dump(review))
    control = {"key": "RHCLOUD-101", "comments": []}
    monkeypatch.setattr(planner, "current_manifest_request", lambda _: {"parent": {"key": "RHCLOUD-100"}})
    monkeypatch.setattr(planner, "get_issue", lambda *_args, **_kwargs: control)

    def post(_tool, args):
        control["comments"].append({"id": "603", "body": args["comment"], "author": {"account_id": "jira-bot"}})
        return {"id": "603"}

    monkeypatch.setattr(planner, "call", post)
    result = planner.publish_repository_review(manifest_path, review_path)
    assert result["status"] == "ready"
    assert result["unresolved"] == []

    plan = {"tickets": [
        {"id": "RHCLOUD-102", "routing": {"lane": "agent", "repository": "rbac-config"}},
        {"id": "RHCLOUD-103", "routing": {"lane": "agent", "repository": "insights-rbac"}},
    ], "questions": []}
    planner.require_repository_review(data, plan)


def test_repository_review_rejects_invalid_or_missing_tickets(modules):
    planner, _ = modules
    review = {"tickets": [
        {"ticket_id": "RHCLOUD-102", "repository": "invented", "reason": "guess"},
        {"ticket_id": "RHCLOUD-102", "repository": "rbac-config", "reason": "duplicate"},
    ]}
    errors = planner.validate_review(review, manifest())
    assert any("configured or null" in error for error in errors)
    assert any("duplicate" in error for error in errors)
    assert any("RHCLOUD-103" in error for error in errors)


def test_clarification_label_follows_current_repository_review(modules, monkeypatch):
    planner, actions = modules
    helper = importlib.import_module("coordinator_helpers")
    state_module = importlib.import_module("planner_task_document_state")
    children = [{"key": "RHCLOUD-102", "labels": []}, {"key": "RHCLOUD-103", "labels": ["dev-bot-needs-info"]}]
    snapshot_hash = helper.ticket_plan_digest(helper.planner_ticket_snapshot(children, "customfield_1"))
    active = {
        "key": "RHCLOUD-104",
        "status": "In Progress",
        "assignee": {"accountId": "implementer"},
        "labels": ["dev-bot-needs-info"],
    }
    children.append(active)
    monkeypatch.setattr(actions.placement, "enabled", lambda: False)
    candidate = {
        "tickets": [{"ticket_id": "RHCLOUD-102", "repository": None},
                    {"ticket_id": "RHCLOUD-103", "repository": "rbac-config"}],
        "needs_info": ["RHCLOUD-102"], "ticket_snapshot_hash": snapshot_hash,
        "request_comment_id": "504", "comment_id": "504",
    }
    saved_state = {"pending_repository_review": candidate}
    control = {"key": "RHCLOUD-101", "comments": [{
        "id": "504", "body": "PLANNER: Planner update - Repository mapping\nRepository review request: 504",
        "author": {"account_id": "jira-bot"},
    }]}
    monkeypatch.setattr(actions, "checked_control", lambda *_args: control)
    monkeypatch.setattr(actions, "fresh_assessment", lambda *_args: (children, {"planner_plan": {"current": False}}))
    monkeypatch.setattr(state_module, "read_state", lambda *_args: {"data": saved_state})
    updates = {}
    monkeypatch.setattr(actions, "set_labels", lambda key, labels: updates.update({key: labels}))
    result = actions.sync_needs_info({"control_key": "RHCLOUD-101"}, ("dev-bot-coordinator", "customfield_1", "bot"))
    assert result["tickets_needing_info"] == ["RHCLOUD-102"]
    assert updates == {"RHCLOUD-102": ["dev-bot-needs-info"], "RHCLOUD-103": []}
    candidate["tickets"][0]["repository"] = "rbac-config"
    candidate["needs_info"] = []
    candidate["request_comment_id"] = "505"
    candidate["comment_id"] = "505"
    control["comments"].append({
        "id": "505", "author": {"account_id": "jira-bot"},
        "body": "PLANNER: Planner update - Repository mapping\nRepository review request: 505",
    })
    updates.clear()
    actions.sync_needs_info({"control_key": "RHCLOUD-101"}, ("dev-bot-coordinator", "customfield_1", "bot"))
    assert updates == {"RHCLOUD-103": []}


def test_handoff_pauses_for_pending_planner_request(modules, monkeypatch):
    _, actions = modules
    control = {"key": "RHCLOUD-101", "comments": [{"id": "505", "author": {"account_id": "human"}, "body": "PLANNER: /coord plan"}]}
    monkeypatch.setattr(actions, "checked_control", lambda *_args: control)
    with pytest.raises(ValueError, match="planner request is still pending"):
        actions.handoff({"control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-102"},
                        ("dev-bot-coordinator", "customfield_1", "bot"))


def test_new_request_carries_previous_mapping_from_jira(modules, monkeypatch):
    planner, _ = modules
    helper = importlib.import_module("coordinator_helpers")
    team_field = "customfield_10001"
    team_id = "b3a2bba6-3493-446f-aa14-a58d8b2334b8"
    child = {"key": "RHCLOUD-102", "fields": {"parent": {"key": "RHCLOUD-100"}, "summary": "Change schema", "description": "Config", "labels": [], team_field: {"id": team_id}}}
    unassigned = {"key": "RHCLOUD-103", "fields": {"parent": {"key": "RHCLOUD-100"}, "summary": "Add docs", "description": "Document the contract", "labels": []}}
    previous = {"request_id": "a" * 64,
                "ticket_snapshot_hash": helper.ticket_plan_digest(helper.planner_ticket_snapshot([child, unassigned], team_field)),
                "tickets": [
                    {"ticket_id": "RHCLOUD-102", "repository": None, "reason": "Which repository?"},
                    {"ticket_id": "RHCLOUD-103", "repository": None, "reason": "Which repository?"},
                ],
                "needs_info": ["RHCLOUD-102", "RHCLOUD-103"]}
    previous_body = (
        f"{helper.PLANNER_HEADING} for RHCLOUD-100\n\nA plan was published.\n\n"
        f"{helper.PLANNER_RECEIPT} 504"
    )
    control = {"key": "RHCLOUD-101", "fields": {"parent": {"key": "RHCLOUD-100"}, "labels": ["dev-bot-coordinator"], team_field: {"id": team_id},
               "comment": {"comments": [{"id": "600", "body": previous_body, "author": {"account_id": "jira-bot"}}, {"id": "601", "author": {"account_id": "human"}, "body": "PLANNER: /coord plan RHCLOUD-102=rbac-config"}]}}}
    previous_state = {
        "data": {
            "status": "published", "request_comment_id": "504", "published_comment_id": "600",
            "plan_version": 1, "plan": {"questions": []}, "repository_review": previous,
            "pending_repository_review": None,
        },
    }
    parent = {"key": "RHCLOUD-100", "fields": {"labels": ["repo:rbac-config"], "summary": "Epic", "description": "Goal"}}
    store = {item["key"]: item for item in (control, parent, child, unassigned)}
    monkeypatch.setenv("BOT_LABEL", "dev-bot-coordinator")
    monkeypatch.delenv("REHOR_INPUT_SOURCE", raising=False)
    monkeypatch.setattr(planner, "get_issue", lambda key, **_kwargs: store[key])
    monkeypatch.setattr(planner, "search_all", lambda *_args: [control, child, unassigned])
    monkeypatch.setattr(planner, "read_state", lambda *_args: previous_state)
    monkeypatch.setattr(planner.placement, "enabled", lambda: False)
    request = planner.current_request("RHCLOUD-101", "601", "RHCLOUD-100")
    assert request["previous_repository_review"] == previous
    assert request["focus"] == "RHCLOUD-102=rbac-config"
    assert [item["key"] for item in request["implementation_tickets"]] == ["RHCLOUD-102", "RHCLOUD-103"]
    assert request["implementation_tickets"][1]["suggested_team"] == {
        "id": team_id,
        "name": "Console - Access",
    }
    assert "rbac-config" in request["repository_context"]


def test_stale_request_does_not_publish_repository_review(modules, monkeypatch, tmp_path):
    planner, _ = modules
    data = manifest()
    review = {"tickets": [
        {"ticket_id": "RHCLOUD-102", "repository": "rbac-config", "reason": "Config schema"},
        {"ticket_id": "RHCLOUD-103", "repository": None, "reason": "Which service?"},
    ]}
    manifest_path, review_path = tmp_path / "manifest.json", tmp_path / "review.yaml"
    manifest_path.write_text(json.dumps(data))
    review_path.write_text(yaml.safe_dump(review))
    monkeypatch.setattr(planner, "current_request", lambda *_args: {"request_id": "changed"})
    monkeypatch.setattr(planner, "call", lambda *_args: pytest.fail("stale review must not be posted"))
    with pytest.raises(RuntimeError, match="planner inputs changed"):
        planner.publish_repository_review(manifest_path, review_path)
