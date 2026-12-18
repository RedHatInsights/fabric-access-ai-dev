"""Focused project-gate and Jira-write checks for the coordinator instance."""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW))
jira_stub = types.ModuleType("jira_mcp")
jira_stub.jira_call = lambda *_args, **_kwargs: None
jira_stub.jira_cleanup = lambda: None
sys.modules.setdefault("jira_mcp", jira_stub)

import actions  # noqa: E402
import coordinator_helpers as coordinator  # noqa: E402
from coordinator_parking import read_parking, save_parking  # noqa: E402
from coordinator_updates import (  # noqa: E402
    Update, append_updates, footer_parking_reasons, strip_coordinator_updates, with_parking_reasons,
)
from planner_memory_tools import persist_approved_snapshot, require_active_task  # noqa: E402
from resolver_intake import epic_comments_from_preflight, resolver_context_from_preflight  # noqa: E402

TEAM_FIELD = "customfield_10001"
TEAM_ID = "b3a2bba6-3493-446f-aa14-a58d8b2334b8"
CONFIG = ("dev-bot-coordinator", TEAM_FIELD, "hcc-ai-platform-accessmanagement")
PLANNER_STATES = {}


@pytest.fixture(autouse=True)
def legacy_placement_mode(monkeypatch):
    monkeypatch.setattr(actions.placement, "enabled", lambda: False)


def test_sandbox_coordinator_identity_comes_from_dispatcher_input(tmp_path, monkeypatch):
    input_file = tmp_path / "rehor-input.json"
    input_file.write_text(json.dumps({
        "schemaVersion": 1,
        "metadata": {
            "action": "start",
            "scripts": [{"name": "fabric-project-state", "status": "start"}],
            "verifiedJiraAccountId": "jira-account-123",
        },
        "prompt": "Coordinator work",
    }))
    input_file.chmod(0o600)
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("REHOR_INPUT_FILE", str(input_file))
    monkeypatch.setenv("BOT_COORDINATOR_JIRA_BOT_ID", "stale-configured-id")
    monkeypatch.setenv("FABRIC_COORDINATOR_JIRA_BOT_ID", "stale-sandbox-id")
    assert coordinator.coordinator_bot_id() == "jira-account-123"


def test_parking_and_triage_label_snapshot_parity(monkeypatch):
    fixture = json.loads((Path(__file__).parent / "parking-parity.json").read_text())
    monkeypatch.setattr(coordinator, "delegated_implementations", lambda: {})
    for entry in fixture["cases"]:
        with monkeypatch.context() as temporary:
            if entry.get("triage_labels"):
                temporary.setenv("AGENTS_CONFIG_PATH", "catalog-fixture")
                temporary.setattr(coordinator, "load_bot_catalog", lambda: {"agents": {"fullsend-triage": {
                    "completion_label": "my-triage-done", "output_labels": ["my-triage-note"], "timeout_hours": 12,
                }}})
            snapshot = coordinator.ticket_plan_snapshot(entry["issues"], fixture["team_field_id"],
                                                        fixture["implementation_label"])
        assert snapshot == entry["snapshot"]
        assert coordinator.ticket_plan_digest(snapshot) == entry["digest"]
    with_triage, parked, unparked = fixture["cases"][:3]
    assert with_triage["digest"] == parked["digest"] != unparked["digest"]
    old = json.loads(json.dumps(parked["snapshot"]))
    old["RHCLOUD-7"]["planning_labels"] += ["triaged", "dev-bot-triaged"]
    assert coordinator.ticket_plan_changes(old, parked["snapshot"], fixture["implementation_label"])["changed"] == []
    assert coordinator.ticket_plan_changes(parked["snapshot"], unparked["snapshot"],
                                           fixture["implementation_label"])["changed"]


def test_shared_triage_settings_cannot_hide_parking(monkeypatch):
    monkeypatch.setenv("AGENTS_CONFIG_PATH", "catalog-fixture")
    monkeypatch.setattr(coordinator, "load_bot_catalog", lambda: {"agents": {"fullsend-triage": {
        "completion_label": "dev-bot-unclarified",
    }}})
    with pytest.raises(ValueError, match="invalid Fullsend"):
        coordinator.fullsend_triage_settings()


def test_resolver_uses_verified_bounded_epic_comments(tmp_path, monkeypatch):
    snapshot = {
        "ticket": "RHCLOUD-100", "started_at": "2026-12-18T12:00:00Z", "total": 90,
        "comments": [{"id": "42", "created": "2026-12-18T11:00:00Z", "body": "A decision", "authorId": "user"}],
    }
    payload = {"projects": [{
        "control_key": "RHCLOUD-101", "parent_key": "RHCLOUD-100",
        "new_comments": [{"id": "500", "body": "/coord resolve"}], "resolve_epic_comments": snapshot,
        "resolve_intake": {
            "request_comment_id": "500", "started_at": "2026-12-18T12:00:00Z",
            "settings": {"limits": [30, 50, 10, 5, 100], "answers": "auto-factual",
                         "after_triage": False, "on_unblock": True, "on_comments": False},
            "watermark": {"time": "2026-12-18T10:00:00Z", "last_ids": []},
            "next_watermark": {"time": "2026-12-18T12:00:00Z", "last_ids": []},
            "epic": {"key": "RHCLOUD-100"}, "children": [], "counts": [{"processed": 1}],
            "comments": [{"comment_id": "42", "ticket": "RHCLOUD-100", "body": "A decision",
                          "created": "2026-12-18T11:00:00Z", "author_class": "human"}],
        },
    }]}
    envelope = {"schemaVersion": 1, "metadata": {"action": "start", "scripts": [
        {"name": "fabric-project-state", "status": "start"},
    ]}, "prompt": json.dumps(payload)}
    input_file = tmp_path / "input.json"
    input_file.write_text(json.dumps(envelope))
    input_file.chmod(0o600)
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("REHOR_INPUT_FILE", str(input_file))
    assert epic_comments_from_preflight("RHCLOUD-101", "RHCLOUD-100", "500") == snapshot
    assert resolver_context_from_preflight("RHCLOUD-101", "RHCLOUD-100", "500")["comments"][0]["comment_id"] == "42"
    intake = payload["projects"][0]["resolve_intake"]
    intake["settings"]["limits"][4] = 101
    intake["comments"] = [{**intake["comments"][0], "comment_id": str(i + 1)} for i in range(101)]
    intake["counts"] = [{"processed": 101}]
    envelope["prompt"] = json.dumps(payload)
    input_file.write_text(json.dumps(envelope))
    assert len(resolver_context_from_preflight("RHCLOUD-101", "RHCLOUD-100", "500")["comments"]) == 101
    intake["settings"]["limits"][4] = 100
    envelope["prompt"] = json.dumps(payload)
    input_file.write_text(json.dumps(envelope))
    with pytest.raises(RuntimeError, match="invalid resolver intake"):
        resolver_context_from_preflight("RHCLOUD-101", "RHCLOUD-100", "500")
    intake["comments"] = intake["comments"][:1]
    intake["counts"] = [{"processed": 1}]
    intake["fullsend_batches"] = [{"request_comment_id": "45", "batch_id": "0123456789abcdef", "complete": True,
                                  "tickets": [{"key": "RHCLOUD-102", "status": "in_progress",
                                               "queued_at": "2026-12-18T11:00:00Z"}]}]
    envelope["prompt"] = json.dumps(payload)
    input_file.write_text(json.dumps(envelope))
    with pytest.raises(RuntimeError, match="inconsistent Fullsend batch completion"):
        resolver_context_from_preflight("RHCLOUD-101", "RHCLOUD-100", "500")
    with pytest.raises(RuntimeError, match="Epic does not match"):
        epic_comments_from_preflight("RHCLOUD-101", "RHCLOUD-999", "500")
    with pytest.raises(RuntimeError, match="request is absent"):
        epic_comments_from_preflight("RHCLOUD-101", "RHCLOUD-100", "501")
    input_file.chmod(0o644)
    with pytest.raises(RuntimeError, match="unsafe input file"):
        epic_comments_from_preflight("RHCLOUD-101", "RHCLOUD-100", "500")


def test_sandbox_coordinator_identity_fails_closed_when_dispatcher_input_is_missing(tmp_path, monkeypatch):
    input_file = tmp_path / "rehor-input.json"
    input_file.write_text(json.dumps({
        "schemaVersion": 1,
        "metadata": {"action": "start", "scripts": []},
        "prompt": "Coordinator work",
    }))
    input_file.chmod(0o600)
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("REHOR_INPUT_FILE", str(input_file))
    with pytest.raises(RuntimeError, match="did not supply a valid Coordinator Jira identity"):
        coordinator.coordinator_bot_id()


def test_legacy_coordinator_identity_keeps_authenticated_myself_lookup(monkeypatch):
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "legacy")
    monkeypatch.setenv("JIRA_MCP_URL", "https://gateway.example/jira/mcp")
    monkeypatch.setattr(coordinator, "authenticated_jira_bot_id", lambda endpoint: endpoint)
    assert coordinator.coordinator_bot_id() == "https://gateway.example/jira/mcp"


def issue(key: str, *, parent: str | None = "RHCLOUD-100", team: str = TEAM_ID, labels=None, status="New", links=None, summary=None, description="Clear acceptance criteria") -> dict:
    data = {
        "key": key,
        "fields": {
            "summary": summary or key,
            "description": description,
            "status": {"name": status},
            "labels": list(labels or []),
            TEAM_FIELD: {"id": team},
            "issuelinks": list(links or []),
            "assignee": None,
            "customfield_10020": [{"id": 1, "state": "active"}],
        },
    }
    if parent:
        data["fields"]["parent"] = {"key": parent}
    return data


def relates(key: str) -> dict:
    return {"type": {"name": "Relates", "inward": "relates to", "outward": "relates to"}, "outwardIssue": {"key": key}}


def blocked_by(key: str) -> dict:
    return {"type": {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"}, "inwardIssue": {"key": key}}


def add_planner_comment(control: dict, children: list[dict], assignments: dict, comment_id="499", *,
                        diff=None, tickets=None, request_comment_id="498") -> str:
    snapshot = coordinator.planner_ticket_snapshot(children, TEAM_FIELD)
    snapshot_hash = coordinator.ticket_plan_digest(snapshot)
    phase_keys = {}
    for ticket_key, assignment in assignments.items():
        phase_keys.setdefault(assignment.get("phase", "phase:01"), []).append(ticket_key)
    ordered_phases = sorted(phase_keys, key=lambda phase: int(phase.split(":", 1)[1]))
    prior_phase_ticket = {
        phase: sorted(phase_keys[phase])[0]
        for phase in ordered_phases
    }
    plan_tickets = []
    source_tickets = {str(item.get("id")): item for item in (tickets or []) if isinstance(item, dict)}
    for ticket_key, assignment in assignments.items():
        ticket = {
            "action": "keep",
            "summary": ticket_key,
            "description": "Implement the planned change.",
            "definition_of_done": ["The planned change works as specified."],
            "verification": ["Run the relevant tests."],
            "touched_modules": ["implementation"],
            **source_tickets.get(ticket_key, {}),
            "id": ticket_key,
        }
        phase = assignment.get("phase", "phase:01")
        dependencies = list(ticket.get("dependencies", snapshot.get(ticket_key, {}).get("blockers", [])))
        phase_index = ordered_phases.index(phase)
        if phase_index and prior_phase_ticket[ordered_phases[phase_index - 1]] not in dependencies:
            dependencies.append(prior_phase_ticket[ordered_phases[phase_index - 1]])
        ticket["dependencies"] = dependencies
        ticket["routing"] = {
            "lane": assignment.get("lane", "agent"),
            "repository": assignment.get("repository"),
            **({"agent": assignment["agent"]} if "agent" in assignment else {}),
        }
        plan_tickets.append(ticket)
    PLANNER_STATES[control["key"]] = {
        "status": "published",
        "request_comment_id": request_comment_id,
        "published_comment_id": comment_id,
        "input_snapshot_hash": snapshot_hash,
        "ticket_snapshot": snapshot,
        "plan_version": 1,
        "plan": {"tickets": plan_tickets, "diff": diff or [], "questions": [], "assumptions": []},
    }
    body = (
        f"{coordinator.PLANNER_HEADING} for RHCLOUD-100\n\n"
        "```planner-coordination\n"
        + json.dumps({"input_snapshot_hash": snapshot_hash, "input_ticket_snapshot": snapshot,
                      "ticket_assignments": assignments, "diff": diff or [], "tickets": tickets or []})
        + f"\n```\n\n{coordinator.PLANNER_RECEIPT} {request_comment_id}"
    )
    control["fields"]["comment"]["comments"].append({"id": comment_id, "body": body, "author": {"account_id": "jira-bot"}})
    return snapshot_hash


def test_a_later_phase_ticket_waits_only_for_its_own_dependencies():
    control = issue("RHCLOUD-101", labels=["dev-bot-coordinator", "repo:rbac-config"])
    first = issue("RHCLOUD-102", labels=["phase:01", "dev-bot-agent-ready"])
    parallel = issue("RHCLOUD-103", labels=["phase:01", "dev-bot-agent-ready"])
    later = issue("RHCLOUD-104", labels=["phase:02", "dev-bot-agent-ready"], links=[blocked_by("RHCLOUD-102"), blocked_by("RHCLOUD-103")])
    independent = issue("RHCLOUD-105", labels=["phase:02", "dev-bot-agent-ready"], links=[blocked_by("RHCLOUD-102")])
    children = [first, parallel, later, independent]

    result = coordinator.evaluate(control, children, {"rbac-config"}, CONFIG[2])
    assert result["gaps"] == []
    assert {item["key"] for item in result["ready"]} == {"RHCLOUD-102", "RHCLOUD-103"}

    first["fields"]["status"]["name"] = "Release Pending"
    result = coordinator.evaluate(control, children, {"rbac-config"}, CONFIG[2])
    assert result["current_phase"] == "phase:01"
    assert {item["key"] for item in result["ready"]} == {"RHCLOUD-103", "RHCLOUD-105"}
    assert result["waiting"] == ["RHCLOUD-104"]

    parallel["fields"]["status"]["name"] = "Release Pending"
    result = coordinator.evaluate(control, children, {"rbac-config"}, CONFIG[2])
    assert result["current_phase"] == "phase:02"
    assert {item["key"] for item in result["ready"]} == {"RHCLOUD-104", "RHCLOUD-105"}


def test_parked_ticket_does_not_block_unrelated_ready_work():
    control = issue("RHCLOUD-101", labels=["dev-bot-coordinator", "repo:rbac-config"])
    parked = issue("RHCLOUD-102", labels=["dev-bot-unclarified"])
    ready = issue("RHCLOUD-103", labels=["phase:01", "dev-bot-agent-ready"])
    result = coordinator.evaluate(control, [parked, ready], {"rbac-config"}, CONFIG[2])
    assert result["gaps"] == []
    assert [item["key"] for item in result["ready"]] == ["RHCLOUD-103"]
    assert result["blocked_tickets"] == [{"key": "RHCLOUD-102", "reasons": ["ticket is parked"]}]


def test_parking_record_is_durable_idempotent_and_closable(bot_memory):
    control = issue("RHCLOUD-101")
    reasons = [{"type": "question", "question_ids": ["Q-1"]}]
    assert read_parking(control, "RHCLOUD-102") is None
    first = save_parking(control, "RHCLOUD-102", 2, reasons, "123", "Alice")
    assert first["active"] is True
    assert read_parking(control, "RHCLOUD-102")["revision"] == 1
    assert save_parking(control, "RHCLOUD-102", 2, reasons, "123", "Alice") == first
    assert read_parking(control, "RHCLOUD-102")["revision"] == 1
    closed = save_parking(control, "RHCLOUD-102", 2, [], "124", "Alice", active=False)
    assert closed["active"] is False
    assert read_parking(control, "RHCLOUD-102")["revision"] == 2


def test_footer_retains_lossless_parking_reasons_through_compaction():
    reasons = [
        {"type": "question", "question_ids": ["Q-1", "Q-2"]},
        {"type": "external_dependency", "blocker": "RHCLOUD-900", "status": "In Progress", "in_epic": False},
        {"type": "manual", "reason": "Needs a decision; café", "author": "Alice", "source_comment": "42"},
    ]
    update = Update(1, "parked", "2026-12-18 10:00 CET", "Ticket parked")
    description, _, _ = append_updates("Human text", "Human text", [update])
    description = with_parking_reasons(description, reasons)
    assert "[park-reasons] question=Q-1,Q-2; external_dependency=RHCLOUD-900(In Progress)" in description
    assert footer_parking_reasons(description) == reasons
    for version in range(2, 9):
        entry = Update(version, "refine", "2026-12-18 10:00 CET", "Scope updated")
        description, _, _ = append_updates(description, description, [entry])
    assert footer_parking_reasons(description) == reasons
    assert strip_coordinator_updates(description) == "Human text"
    description = with_parking_reasons(description, [])
    assert footer_parking_reasons(description) is None


def test_control_phase_stops_handoff_without_a_relation_link():
    control = issue("RHCLOUD-101", labels=["dev-bot-coordinator", "repo:rbac-config", "phase:01"])
    first = issue("RHCLOUD-102", labels=["phase:01"])
    result = coordinator.evaluate(control, [first], {"rbac-config"}, CONFIG[2])
    assert any("control ticket" in gap.lower() for gap in result["gaps"])
    assert not any("must relate" in gap for gap in result["gaps"])
    assert result["ready"] == []


def test_unphased_child_is_a_plan_gap_without_relation_links():
    control = issue("RHCLOUD-101", labels=["dev-bot-coordinator", "repo:rbac-config"])
    first = issue("RHCLOUD-102", labels=["phase:01", "dev-bot-agent-ready"], links=[relates("RHCLOUD-101")])
    unphased = issue("RHCLOUD-103")
    later_root = issue("RHCLOUD-104", labels=["phase:02"])
    result = coordinator.evaluate(control, [first, unphased, later_root], {"rbac-config"}, CONFIG[2])
    assert any("RHCLOUD-103 has no phase label" in gap for gap in result["gaps"])
    assert not any("must relate" in gap for gap in result["gaps"])
    assert result["ready"] == []


def test_team_parser_reads_nested_list_and_json_field_shapes():
    assert coordinator.team_id({"fields": {TEAM_FIELD: {"teamId": "42"}}}, TEAM_FIELD) == "42"
    assert coordinator.team_id({"fields": {TEAM_FIELD: {"value": {"id": "42"}}}}, TEAM_FIELD) == "42"
    assert coordinator.team_id({"fields": {TEAM_FIELD: [{"id": "42"}]}}, TEAM_FIELD) == "42"
    assert coordinator.team_id({"fields": {TEAM_FIELD: '{"id":"42","name":"Access"}'}}, TEAM_FIELD) == "42"
    assert coordinator.team_id({"fields": {TEAM_FIELD: [{"id": "42"}, {"id": "43"}]}}, TEAM_FIELD) == ""


def test_search_walks_cloud_cursor_and_server_offset(monkeypatch):
    pages = [
        {"issues": [{"key": "RHCLOUD-1"}], "next_page_token": "next", "total": -1},
        {"issues": [{"key": "RHCLOUD-2"}], "total": -1},
    ]
    calls = []

    def jira_call(_name, args):
        calls.append(args)
        return pages.pop(0)

    monkeypatch.setattr(coordinator, "jira_call", jira_call)
    assert [item["key"] for item in coordinator.search_all("project = RHCLOUD")] == ["RHCLOUD-1", "RHCLOUD-2"]
    assert calls[1]["page_token"] == "next"

    pages = [
        {"issues": [{"key": "RHCLOUD-1"}], "total": 2},
        {"issues": [{"key": "RHCLOUD-2"}], "total": 2},
    ]
    calls.clear()
    assert len(coordinator.search_all("project = RHCLOUD")) == 2
    assert calls[1]["start_at"] == 1


@pytest.fixture
def jira_store(monkeypatch, tmp_path):
    monkeypatch.setattr(actions, "IMPLEMENTATION_HANDOFF_STATE", tmp_path / "handoffs")
    monkeypatch.setattr(actions, "require_active_task", lambda _key: None)
    monkeypatch.setattr("planner_memory_tools.persist_approved_snapshot", lambda *_args: None)
    PLANNER_STATES.clear()
    planner_dir = Path(__file__).resolve().parents[1].parent / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    import planner_task_document_state

    monkeypatch.setattr(
        planner_task_document_state,
        "read_state",
        lambda control_key, _parent=None: (
            {"data": PLANNER_STATES[control_key]} if control_key in PLANNER_STATES else None
        ),
    )
    control = issue(
        "RHCLOUD-101",
        labels=["dev-bot-coordinator", "repo:rbac-config", "dev-bot-coordinator:active"],
    )
    first = issue("RHCLOUD-102", labels=["phase:01", "dev-bot-agent-ready"], links=[relates("RHCLOUD-101")])
    parent = issue("RHCLOUD-100", parent=None, summary="Parent")
    parent["fields"]["issuetype"] = {"name": "Epic"}
    control["fields"]["comment"] = {"comments": [{"id": "500", "author": {"account_id": "reviewer"}, "body": "COORDINATOR: /coord create P-1"}]}
    add_planner_comment(control, [first], {
        "RHCLOUD-102": {"phase": "phase:01", "repository": "rbac-config"},
    })
    monkeypatch.setattr(coordinator, "coordinator_bot_id", lambda: "jira-bot")
    store = {item["key"]: item for item in (control, first, parent)}
    writes = []

    def get_issue(key):
        return store[key]

    def search_all(jql, _fields="*all"):
        return [item for key, item in store.items() if key not in {"RHCLOUD-100"}]

    def jira_call(name, args):
        writes.append((name, args))
        if name == "jira_update_issue":
            store[args["issue_key"]]["fields"].update(json.loads(args["fields"]))
            return {"success": True}
        if name == "jira_add_comment":
            entries = store[args["issue_key"]]["fields"].setdefault("comment", {"comments": []})["comments"]
            entries.append({"id": str(1000 + len(entries)), "body": args["comment"], "author": {"account_id": "jira-bot"}})
            return {"id": entries[-1]["id"]}
        if name == "jira_create_issue_link":
            inward = args["inward_issue_key"]
            outward = args["outward_issue_key"]
            link_type = {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"}
            store[inward]["fields"].setdefault("issuelinks", []).append({
                "type": link_type, "outwardIssue": {"key": outward},
            })
            store[outward]["fields"].setdefault("issuelinks", []).append({
                "type": link_type, "inwardIssue": {"key": inward},
            })
            return {"success": True}
        if name == "jira_create_issue":
            additional = json.loads(args["additional_fields"])
            created = issue(
                "RHCLOUD-105", team=additional.get(TEAM_FIELD, TEAM_ID), labels=additional["labels"],
                summary=args["summary"], description=args["description"],
            )
            store["RHCLOUD-105"] = created
            return {"key": "RHCLOUD-105"}
        return {"success": True}

    monkeypatch.setattr(actions, "get_issue", get_issue)
    monkeypatch.setattr(actions, "search_all", search_all)
    monkeypatch.setattr(actions, "load_project_repos", lambda: {"rbac-config": {}})
    monkeypatch.setattr(actions, "jira_call", jira_call)
    monkeypatch.setenv("BOT_LABEL", CONFIG[0])
    return store, writes


def test_parking_writer_is_verified_and_retryable(jira_store, bot_memory):
    store, writes = jira_store
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    source = {"id": "501", "author": {"account_id": "human"}, "created": "2026-12-18T10:00:00+00:00"}
    reasons = [{"type": "question", "question_ids": ["Q-1"]}]
    actions.write_ticket_parking(control, child, 1, reasons, source, [], active=True)
    assert "dev-bot-unclarified" in child["fields"]["labels"]
    assert footer_parking_reasons(child["fields"]["description"]) == reasons
    assert read_parking(control, child["key"])["data"]["reasons"] == reasons
    count = len(writes)
    actions.write_ticket_parking(control, child, 1, reasons, source, [], active=True)
    assert len(writes) == count
    source = {**source, "id": "502"}
    actions.write_ticket_parking(control, child, 1, [], source, [], active=False)
    assert "dev-bot-unclarified" not in child["fields"]["labels"]
    assert footer_parking_reasons(child["fields"]["description"]) is None
    assert read_parking(control, child["key"])["data"]["active"] is False


def test_builtin_triage_receipt_writes_structured_verdicts_for_scoped_children(jira_store, monkeypatch):
    store, writes = jira_store
    original = actions.jira_call

    def jira_call(tool, arguments):
        if tool == "jira_get_issue":
            assert arguments["comment_limit"] == 0
            return store[arguments["issue_key"]]
        return original(tool, arguments)

    monkeypatch.setattr(actions, "jira_call", jira_call)
    request = {"control_key": "RHCLOUD-101", "action_id": "triage-500", "comment_type": "Triage",
               "body": "The work is already implemented.", "next_steps": ["Review the evidence."],
               "triage_verdicts": [{"key": "RHCLOUD-102", "verdict": "close", "close_reason": "already_done",
                                     "reason": "Work is complete", "evidence": "Merged PR 42"}]}
    assert actions.comment_control(request, CONFIG)["commented"] is True
    posted = [args["comment"] for tool, args in writes if tool == "jira_add_comment"]
    assert "[triage-verdict] RHCLOUD-102: close · already_done: Work is complete · Merged PR 42" in posted[0]
    assert actions.comment_control(request, CONFIG)["commented"] is False
    assert len([args for tool, args in writes if tool == "jira_add_comment"]) == 1
    with pytest.raises(ValueError, match="structured triage_verdicts"):
        actions.comment_control({**request, "action_id": "triage-501",
                                 "body": "[triage-verdict] RHCLOUD-102: ready · invented · evidence"}, CONFIG)


@pytest.fixture
def isolate_resolver_planner_import():
    # resolve_collect imports planner while jira_store has patched its state
    # reader. Do not leave those captured functions in later planner tests.
    previous = sys.modules.pop("planner", None)
    yield
    sys.modules.pop("planner", None)
    if previous is not None:
        sys.modules["planner"] = previous


def test_resolve_collect_uses_bounded_preflight_without_jira_history(jira_store, monkeypatch, tmp_path,
                                                                      isolate_resolver_planner_import):
    store, _ = jira_store
    control = store["RHCLOUD-101"]
    epic_comment = {"id": "42", "created": "2026-12-18T11:00:00Z", "body": "A decision", "authorId": "user"}
    intake_comment = {"comment_id": "42", "ticket": "RHCLOUD-100", "body": "A decision",
                      "created": "2026-12-18T11:00:00Z", "author_class": "human"}
    project = {
        "control_key": control["key"], "parent_key": "RHCLOUD-100",
        "planner_plan": {"questions": [{"id": "Q-1", "scope": "tickets"}]},
        "new_comments": [{"id": "500", "body": "/coord resolve"}],
        "resolve_epic_comments": {"ticket": "RHCLOUD-100", "started_at": "2026-12-18T12:00:00Z",
                                  "total": 150, "comments": [epic_comment]},
        "resolve_intake": {"request_comment_id": "500", "started_at": "2026-12-18T12:00:00Z",
                           "settings": {"limits": [30, 50, 10, 5, 100], "answers": "auto-factual",
                                        "after_triage": False, "on_unblock": True, "on_comments": False},
                           "watermark": {"time": "2026-12-18T10:00:00Z", "last_ids": []},
                           "next_watermark": {"time": "2026-12-18T12:00:00Z", "last_ids": []},
                           "counts": [{"processed": 1}],
                           "epic": {"key": "RHCLOUD-100", "description": "Brief", "labels": []},
                           "children": [], "comments": [intake_comment]},
    }
    envelope = {"schemaVersion": 1, "metadata": {"action": "start", "scripts": [
        {"name": "fabric-project-state", "status": "start"},
    ]}, "prompt": json.dumps({"projects": [project]})}
    input_file = tmp_path / "input.json"
    input_file.write_text(json.dumps(envelope))
    input_file.chmod(0o600)
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("REHOR_INPUT_FILE", str(input_file))
    monkeypatch.chdir(tmp_path)
    calls = []

    def read_issue(tool, args):
        calls.append((tool, args))
        return control

    monkeypatch.setattr(actions, "jira_call", read_issue)
    import build_planner_context
    monkeypatch.setattr(build_planner_context, "read_project_docs", lambda *_args: ([], []))
    monkeypatch.setattr(build_planner_context, "review_sources", lambda *_args, **_kwargs: ([], [], []))
    result = actions.resolve_collect({"control_key": control["key"], "request_comment_id": "500"}, CONFIG)
    assert result["status"] == "ready"
    assert calls == [("jira_get_issue", {"issue_key": control["key"], "fields": "*all", "comment_limit": 0})]
    manifest = json.loads(Path(result["manifest"]).read_text())
    assert manifest["comments"] == [intake_comment]
    assert Path(result["manifest"]).stat().st_mode & 0o077 == 0
    resolution = {
        "comments": [{"comment_id": "42", "ticket": "RHCLOUD-100", "classification": "actionable", "actions": ["A-1"]}],
        "actions": [{"id": "A-1", "type": "answer", "ticket": "RHCLOUD-100", "question": "Q-1",
                     "kind": "factual", "confidence": "high", "proposal": "Record the decision.",
                     "citations": [{"type": "comment", "ticket": "RHCLOUD-100", "comment_id": "42", "quote": "A decision"}]}],
    }
    resolution_path = Path(result["manifest"]).with_name("resolution.yaml")
    resolution_path.write_text(json.dumps(resolution))
    validated = actions.resolve_validate({"control_key": control["key"], "manifest": result["manifest"],
                                          "resolution": str(resolution_path)}, CONFIG)
    assert validated["status"] == "valid"
    assert json.loads(Path(validated["validated"]).read_text())["actions"][0]["kind"] == "factual"


@pytest.mark.parametrize("lose_acknowledgement", [False, True])
def test_resolver_publication_verifies_the_receipt_and_retries_idempotently(
        jira_store, bot_memory, monkeypatch, tmp_path, lose_acknowledgement):
    from resolver_records import read_record

    store, writes = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["comment"] = {"comments": [
        {"id": "500", "body": "/coord resolve", "author": {"account_id": "human"}},
    ]}
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/resolver-context/run"
    directory.mkdir(parents=True)
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(json.dumps({
        "request_comment_id": "500", "settings": {"answers": "confirm-all"},
        "comments": [], "counts": [], "planner_plan": {},
        "next_watermark": {"time": "2026-12-18T12:00:00Z", "last_ids": []},
    }))
    validated_path = directory / "validated-resolution.json"
    validated_path.write_text(json.dumps({"status": "valid", "comments": [], "actions": []}))
    monkeypatch.setattr(actions, "resolve_validate", lambda _request, _config: {
        "status": "valid", "validated": str(validated_path),
    })
    if lose_acknowledgement:
        write = actions.call_write

        def write_without_acknowledgement(tool, arguments):
            write(tool, arguments)
            raise RuntimeError("Acknowledgement lost")

        monkeypatch.setattr(actions, "call_write", write_without_acknowledgement)
    request = {"control_key": control["key"], "manifest": str(manifest_path)}
    result = actions.resolve_publish(request, CONFIG)
    assert result["status"] == "published"
    assert read_record(control, "500")["data"]["comment_id"] == result["comment_id"]
    assert actions.resolve_publish(request, CONFIG)["comment_id"] == result["comment_id"]
    assert len([entry for entry in writes if entry[0] == "jira_add_comment"]) == 1


def test_resolver_publication_keeps_unverified_receipt_prepared(jira_store, bot_memory, monkeypatch, tmp_path):
    from resolver_records import read_record

    store, _ = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["comment"] = {"comments": [
        {"id": "500", "body": "/coord resolve", "author": {"account_id": "human"}},
    ]}
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/resolver-context/run"
    directory.mkdir(parents=True)
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(json.dumps({
        "request_comment_id": "500", "settings": {"answers": "confirm-all"},
        "comments": [], "counts": [], "planner_plan": {},
        "next_watermark": {"time": "2026-12-18T12:00:00Z", "last_ids": []},
    }))
    validated_path = directory / "validated-resolution.json"
    validated_path.write_text(json.dumps({"status": "valid", "comments": [], "actions": []}))
    monkeypatch.setattr(actions, "resolve_validate", lambda _request, _config: {
        "status": "valid", "validated": str(validated_path),
    })
    monkeypatch.setattr(actions, "call_write", lambda *_args: {"id": "999"})
    with pytest.raises(RuntimeError, match="did not confirm"):
        actions.resolve_publish({"control_key": control["key"], "manifest": str(manifest_path)}, CONFIG)
    assert read_record(control, "500")["data"]["status"] == "prepared"


@pytest.mark.parametrize("command,outcome", [
    ("/coord accept R-1", "accepted"),
    ("/coord accept all", "accepted"),
    ("/coord reject R-1 Not enough evidence", "rejected"),
])
def test_resolver_decisions_require_a_verified_report_and_human_author(jira_store, bot_memory, command, outcome):
    from resolver_records import prepare_record, publish_record, read_record, report_hash

    store, _ = jira_store
    control = store["RHCLOUD-101"]
    report = {"body": "RESOLVER:\n[resolve-watermark: 2026-12-18T12:00:00Z · last-ids: ]",
              "actions": [{"id": "A-1", "receipt_id": "R-1", "acceptance": "pending", "track": "direct"}]}
    saved = prepare_record(control, "500", report)
    body = report["body"] + "\nResolver request: 500\nResolver proposal: " + report_hash(saved["data"])
    control["fields"]["comment"] = {"comments": [
        {"id": "501", "body": body, "author": {"account_id": "jira-bot"}},
        {"id": "502", "body": command, "author": {"account_id": "reviewer"}, "created": "2026-12-18T12:05:00Z"},
    ]}
    publish_record(control, "500", saved, "501")
    request = {"control_key": control["key"], "request_comment_id": "502"}
    result = actions.resolve_decide(request, CONFIG)
    assert result["status"] == outcome
    assert result["application_pending"] == (outcome == "accepted")
    decision = read_record(control, "500")["data"]["decisions"]["R-1"]
    assert decision["author"] == "reviewer"
    assert decision["comment_id"] == "502"
    assert decision["outcome"] == outcome
    assert actions.resolve_decide(request, CONFIG)["revision"] == result["revision"]
    control["fields"]["comment"]["comments"][1]["author"] = {"account_id": "jira-bot"}
    with pytest.raises(ValueError, match="human Jira comment"):
        actions.resolve_decide(request, CONFIG)


def test_resolver_unpark_checks_the_live_blocker_status(jira_store, monkeypatch, tmp_path):
    import resolver_intake

    store, _ = jira_store
    child = store["RHCLOUD-102"]
    child["fields"]["labels"].append("dev-bot-unclarified")
    blocker = issue("RHCLOUD-900", parent=None, status="In Progress")
    store["RHCLOUD-900"] = blocker
    monkeypatch.setattr(actions, "jira_call", lambda _tool, args: store.get(args["issue_key"]))
    monkeypatch.setattr(actions, "read_parking", lambda _control, _key: {"data": {
        "active": True, "reasons": [{"type": "external_dependency", "blocker": "RHCLOUD-900",
                                     "status": "In Progress", "in_epic": False}],
    }})
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/resolver-context/run"
    directory.mkdir(parents=True)
    manifest = {"control_key": "RHCLOUD-101", "epic_key": "RHCLOUD-100", "request_comment_id": "500",
                "comments": [{"ticket": "RHCLOUD-102", "comment_id": "11", "body": "The work is ready.",
                              "author": "Pat", "author_class": "human"}],
                "planner_plan": {"questions": [], "question_resolutions": []}}
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    monkeypatch.setattr(resolver_intake, "resolver_context_from_preflight", lambda *_args: manifest)
    proposal = {"comments": [{"comment_id": "11", "ticket": "RHCLOUD-102", "classification": "actionable",
                              "actions": ["A-1"]}],
                "actions": [{"id": "A-1", "type": "unpark", "ticket": "RHCLOUD-102", "kind": "factual",
                             "confidence": "high", "proposal": "Unpark the work.", "citations": [
                                 {"type": "comment", "ticket": "RHCLOUD-102", "comment_id": "11",
                                  "quote": "The work is ready."}]}]}
    resolution_path = directory / "resolution.yaml"
    resolution_path.write_text(json.dumps(proposal))
    request = {"control_key": "RHCLOUD-101", "manifest": str(manifest_path), "resolution": str(resolution_path)}
    result = actions.resolve_validate(request, CONFIG)
    assert result["dropped"][0]["reason"] == "A Jira blocker is not complete"
    blocker["fields"]["status"]["name"] = "Done"
    result = actions.resolve_validate(request, CONFIG)
    assert result["action_count"] == 1
    assert json.loads(Path(result["validated"]).read_text())["actions"][0]["track"] == "direct"


def test_resolver_fallback_requires_one_classification_retry(jira_store, monkeypatch, tmp_path):
    import resolver_intake

    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/resolver-context/run"
    directory.mkdir(parents=True)
    manifest = {"control_key": "RHCLOUD-101", "epic_key": "RHCLOUD-100", "request_comment_id": "500",
                "comments": [{"ticket": "RHCLOUD-102", "comment_id": "11", "body": "Needs review.",
                              "author": "Pat", "author_class": "human"}],
                "planner_plan": {"questions": []}}
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    monkeypatch.setattr(resolver_intake, "resolver_context_from_preflight", lambda *_args: manifest)
    resolution_path = directory / "resolution.yaml"
    resolution_path.write_text(json.dumps({"comments": [], "actions": []}))
    request = {"control_key": "RHCLOUD-101", "manifest": str(manifest_path), "resolution": str(resolution_path)}
    with pytest.raises(ValueError, match="Retry the resolver"):
        actions.resolve_validate({**request, "fallback_unclassified": True}, CONFIG)
    assert actions.resolve_validate(request, CONFIG)["unclassified"] == ["11"]
    with pytest.raises(ValueError, match="Retry the resolver"):
        actions.resolve_validate({**request, "fallback_unclassified": True}, CONFIG)
    assert actions.resolve_validate(request, CONFIG)["unclassified"] == ["11"]
    result = actions.resolve_validate({**request, "fallback_unclassified": True}, CONFIG)
    assert result["status"] == "valid"
    assert result["unclassified"] == ["11"]


def test_resolver_answers_require_verified_receipts_and_preserve_human_decisions(jira_store, bot_memory):
    from resolver_records import prepare_record, publish_record, report_hash, verified_answers
    from resolver_report import prepare_report

    store, _ = jira_store
    control = store["RHCLOUD-101"]
    manifest = {"settings": {"answers": "auto-factual"}, "counts": [],
                "planner_plan": {"plan_version": 3},
                "comments": [{"ticket": "RHCLOUD-102", "comment_id": "42", "author": "Pat",
                              "author_class": "human", "body": "The endpoint is ready."}],
                "next_watermark": {"time": "2026-12-18T12:00:00Z", "last_ids": []}}
    citation = {"type": "comment", "ticket": "RHCLOUD-102", "comment_id": "42", "quote": "The endpoint is ready."}
    action = {"id": "A-1", "type": "answer", "ticket": "RHCLOUD-102", "question": "Q-1",
              "proposal": "The endpoint is ready.", "kind": "factual", "track": "direct",
              "source_comment_ids": ["42"], "citations": [citation]}
    validation = {"status": "valid", "comments": [], "actions": [action]}
    report = prepare_report(manifest, validation)
    saved = prepare_record(control, "500", report)
    body = report["body"] + "\nResolver request: 500\nResolver proposal: " + report_hash(saved["data"])
    receipt = {"id": "501", "body": body, "author": {"account_id": "jira-bot"}}
    assert verified_answers(control, [receipt], 3, {"Q-1"}) == []
    publish_record(control, "500", saved, "501")
    results = verified_answers(control, [receipt], 3, {"Q-1"})
    assert results[0]["answer"]["comment_id"] == "42"
    assert results[0]["answer"]["source"] == "human_comment"
    assert verified_answers(control, [receipt], 4, {"Q-1"}) == []
    assert verified_answers(control, [{**receipt, "body": body.replace("Resolver proposal:", "Bad marker:")}], 3, {"Q-1"}) == []

    decision_action = {**action, "id": "A-2", "kind": "decision"}
    report = prepare_report(manifest, {"status": "valid", "comments": [], "actions": [decision_action]})
    saved = prepare_record(control, "510", report)
    body = report["body"] + "\nResolver request: 510\nResolver proposal: " + report_hash(saved["data"])
    receipt = {"id": "511", "body": body, "author": {"account_id": "jira-bot"}}
    publish_record(control, "510", saved, "511")
    human = {"id": "512", "body": "/coord accept R-1", "author": {"account_id": "reviewer"}}
    control["fields"]["comment"] = {"comments": [receipt, human]}
    actions.resolve_decide({"control_key": control["key"], "request_comment_id": "512"}, CONFIG)
    results = verified_answers(control, [receipt, human], 3, {"Q-1"})
    assert results[0]["answer"]["comment_id"] == "512"
    assert results[0]["answer"]["source_author"] == "reviewer"
    assert verified_answers(control, [receipt, {**human, "author": {"account_id": "other"}}], 3, {"Q-1"}) == []


def test_resolver_proposal_published_accepted_and_carried_to_planner(jira_store, bot_memory, monkeypatch, tmp_path):
    import resolver_intake
    from resolver_records import verified_answers

    store, _ = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["comment"] = {"comments": [
        {"id": "500", "body": "/coord resolve", "author": {"account_id": "human"}},
    ]}
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/resolver-context/run"
    directory.mkdir(parents=True)
    manifest = {"control_key": "RHCLOUD-101", "epic_key": "RHCLOUD-100", "request_comment_id": "500",
                "comments": [{"ticket": "RHCLOUD-102", "comment_id": "42", "body": "Use the new endpoint.",
                              "author": "Pat", "author_class": "human"}],
                "counts": [], "settings": {"answers": "confirm-all"},
                "planner_plan": {"plan_version": 3, "questions": [{"id": "Q-1", "scope": "tickets"}]},
                "next_watermark": {"time": "2026-12-18T12:00:00Z", "last_ids": []}}
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    monkeypatch.setattr(resolver_intake, "resolver_context_from_preflight", lambda *_args: manifest)
    resolution_path = directory / "resolution.yaml"
    resolution_path.write_text(json.dumps({
        "comments": [{"comment_id": "42", "ticket": "RHCLOUD-102", "classification": "actionable", "actions": ["A-1"]}],
        "actions": [{"id": "A-1", "type": "answer", "ticket": "RHCLOUD-102", "question": "Q-1",
                     "kind": "decision", "confidence": "high", "proposal": "Use the new endpoint.",
                     "citations": [{"type": "comment", "ticket": "RHCLOUD-102", "comment_id": "42",
                                    "quote": "Use the new endpoint."}]}],
    }))
    result = actions.resolve_publish({"control_key": control["key"], "manifest": str(manifest_path),
                                      "resolution": str(resolution_path)}, CONFIG)
    assert result["status"] == "published"
    history = control["fields"]["comment"]["comments"]
    assert verified_answers(control, history, 3, {"Q-1"}) == []
    history.append({"id": "1100", "body": "/coord accept R-1", "author": {"account_id": "reviewer"}})
    decision = actions.resolve_decide({"control_key": control["key"], "request_comment_id": "1100"}, CONFIG)
    assert decision["application_pending"] is True
    answer = verified_answers(control, history, 3, {"Q-1"})[0]["answer"]
    assert answer["answer"] == "Use the new endpoint."
    assert answer["comment_id"] == "1100"


@pytest.mark.parametrize("state", [
    {"status": "paused"},
    {"status": "archived"},
    {"status": "active", "paused_reason": "Paused via dashboard"},
])
def test_dispatch_skips_inactive_control_before_jira_access(jira_store, monkeypatch, state):
    from planner_memory_tools import require_active_task

    control_key = "RHCLOUD-101"
    task = {"external_key": control_key, "source_type": "jira", "instance_id": "test", **state}

    def memory_call(tool, arguments):
        assert tool == "task_get"
        assert arguments == {"external_key": control_key, "source_type": "jira"}
        return task

    monkeypatch.setenv("BOT_INSTANCE_ID", "test")
    monkeypatch.setattr(actions, "require_active_task", require_active_task)
    monkeypatch.setattr("planner_memory_tools.resolve_memory_tools", lambda: (memory_call, lambda: None))
    monkeypatch.setattr(actions, "get_issue", lambda *_args: pytest.fail("Accessed Jira for an inactive control"))
    result = actions.dispatch({"action": "comment", "control_key": control_key})
    assert result == {"status": "skipped", "control_key": control_key, "reason": "inactive_task"}
    assert jira_store[1] == []


def test_archive_closed_control_retries_after_staging_outcome(jira_store, monkeypatch, tmp_path, capsys):
    store, writes = jira_store
    key = "RHCLOUD-101"
    control = store[key]
    task = {"external_key": key, "source_type": "jira", "instance_id": "test", "status": "paused", "metadata": {}}
    calls = []

    def jira_call(tool, args):
        assert tool == "jira_get_issue"
        assert args == {"issue_key": key, "fields": "status,labels,resolutiondate", "comment_limit": 0}
        return control

    def memory(tool, args):
        calls.append(tool)
        assert args["external_key"] == key
        assert args["source_type"] == "jira"
        if tool == "task_get":
            return task
        if tool == "task_update":
            task["metadata"].update(args["metadata"])
            return task
        if tool == "task_outcome_report":
            assert args["evidence"][0]["disposition"] == "Closed"
            return {**task, "outcome": {"decision": "inconclusive"}}
        if tool == "task_remove":
            if calls.count("task_remove") == 1:
                return None
            task["status"] = "archived"
            return task
        pytest.fail(f"Unexpected Memory tool {tool}")

    monkeypatch.setenv("BOT_INSTANCE_ID", "test")
    monkeypatch.setattr(actions, "jira_call", jira_call)
    monkeypatch.setattr(actions, "resolve_memory_tools", lambda: (memory, lambda: None))
    request = {"action": "archive-closed", "control_key": key}
    control["fields"]["status"]["name"] = "Release Pending"
    assert actions.dispatch(request)["reason"] == "control_not_closed"
    assert calls == []

    control["fields"]["status"]["name"] = "Closed"
    payload = {"archive_closed": {"control_key": key}}
    request_file = tmp_path / "archive-closed.json"
    request_file.write_text(json.dumps({"action": "archive-closed", **payload["archive_closed"]}))
    monkeypatch.setattr(sys, "argv", ["actions.py", "--request-file", str(request_file)])
    with pytest.raises(RuntimeError, match="did not confirm the closed control's archive"):
        actions.main()
    actions.main()
    assert json.loads(capsys.readouterr().out) == {"control_key": key, "status": "archived"}
    assert actions.dispatch(request)["reason"] == "inactive_task"
    assert calls.count("task_outcome_report") == 1
    assert calls.count("task_remove") == 2
    assert writes == []


def approved_handoff(store):
    control, ticket = store["RHCLOUD-101"], store["RHCLOUD-102"]
    plan = coordinator.current_planner_plan(control, [ticket], TEAM_FIELD, {"rbac-config"})
    snapshot = coordinator.ticket_plan_digest(coordinator.ticket_plan_snapshot([ticket], TEAM_FIELD, CONFIG[2]))
    for marker in (
        coordinator.plan_application_marker(plan["comment_id"], plan["plan_digest"]),
        f"Coordinator plan applied: {plan['plan_digest']} {snapshot}",
    ):
        control["fields"]["comment"]["comments"].append({"body": marker, "author": {"account_id": "jira-bot"}})
    return {
        "control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-102", "repos": ["rbac-config"],
        "approved_plan_snapshot_hash": snapshot,
    }


def test_reset_retries_safely_and_retires_only_this_controls_history(jira_store, monkeypatch):
    store, writes = jira_store
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    original_child_labels = list(child["fields"]["labels"])
    history = control["fields"]["comment"]["comments"]
    history.extend([
        {"id": "501", "author": {"account_id": "jira-bot"}, "body": (
            'COORDINATOR: Coordinator update - Step settings #1\n\n'
            'Coordinator step settings: {"triage": "fullsend"}\nCoordinator action: reply-497'
        )},
        {"id": "502", "author": {"account_id": "reviewer"}, "body": (
            f"{coordinator.RESET_HEADING}\n\n{coordinator.RESET_RECEIPT} 500"
        )},
        {"id": "503", "author": {"account_id": "reviewer"}, "body": "/coord reset"},
        {"id": "504", "author": {"account_id": "reviewer"}, "body": "/coord plan"},
    ])
    task = {
        "instance_id": "test", "external_key": control["key"], "source_type": "jira", "status": "in_progress",
        "metadata": {"snapshot_hash": "old", "approved_plan_snapshot_hash": "old", "processed_comment_ids": ["498"]},
    }
    documents = {
        "planner-plan-v1": {"id": 1, "revision": 4},
        "coordinator-placement-v1": {"id": 2, "revision": 3},
        "other-document": {"id": 3, "revision": 1},
    }
    fail_placement = True

    def memory_call(tool, args):
        nonlocal fail_placement
        assert args["external_key"] == control["key"] and args["source_type"] == "jira"
        if tool == "task_get":
            return task
        if tool == "task_document_list":
            return [{"name": name, **record} for name, record in documents.items()]
        if tool == "task_document_delete":
            name = args["name"]
            assert documents[name] == {"id": args["expected_id"], "revision": args["expected_revision"]}
            if name == "coordinator-placement-v1" and fail_placement:
                fail_placement = False
                return None
            documents.pop(name)
            if name == "planner-plan-v1":
                PLANNER_STATES.pop(control["key"])
            return {"deleted": True}
        if tool == "task_update":
            task.update({field: args[field] for field in ("metadata", "status", "summary")})
            return task
        pytest.fail(f"Unexpected memory call {tool}")

    monkeypatch.setenv("BOT_INSTANCE_ID", "test")
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    monkeypatch.setattr(actions, "require_active_task", lambda _key: task)
    monkeypatch.setattr(actions, "resolve_memory_tools", lambda: (memory_call, lambda: None))
    request = {"action": "reset", "control_key": control["key"], "request_comment_id": "503"}
    with pytest.raises(ValueError, match="latest explicit"):
        actions.dispatch({**request, "request_comment_id": "502"})
    with pytest.raises(RuntimeError, match="did not confirm deletion"):
        actions.dispatch(request)
    assert writes == []
    with pytest.raises(ValueError, match="pending /coord reset"):
        actions.dispatch({**request, "action": "status"})

    assert actions.dispatch(request)["status"] == "reset"
    assert set(documents) == {"other-document"}
    assert task["metadata"]["snapshot_hash"] is None
    assert task["metadata"]["approved_plan_snapshot_hash"] is None
    assert task["metadata"]["processed_comment_ids"] == []
    assert control["fields"]["labels"] == [CONFIG[0], "repo:rbac-config"]
    assert child["fields"]["labels"] == original_child_labels
    assert {args["issue_key"] for _, args in writes} == {control["key"]}
    assert coordinator.completed_reset_id(history) == 503
    assert coordinator.pending_reset_request(coordinator.comments(control)) == 0
    assert [item["id"] for item in coordinator.comments(control) if coordinator.planner_focus(item) is not None] == ["504"]
    settings, _ = actions.effective_step_settings(control, actions.step_options(actions.bot_registry()))
    assert settings["triage"] == "built-in"
    assert actions.dispatch(request)["status"] == "already_reset"
    assert len(writes) == 2


def test_approved_framework_handoff_keeps_team_and_waits_for_access_dependency(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, access = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["labels"] = [CONFIG[0], "dev-bot-coordinator:needs-plan"]
    control["fields"]["comment"]["comments"] = []
    access["fields"]["labels"] = []
    route = coordinator.delegated_implementations()["insights-chrome"]
    chrome = issue("RHCLOUD-103", team=route["team_id"], links=[blocked_by(access["key"])])
    store[chrome["key"]] = chrome
    add_planner_comment(control, [access, chrome], {
        access["key"]: {"phase": "phase:01", "repository": "rbac-config"},
        chrome["key"]: {"phase": "phase:02", "repository": "insights-chrome", "agent": "framework-config"},
    })
    control["fields"]["comment"]["comments"].append({
        "id": "501", "author": {"account_id": "reviewer"}, "body": "approve all",
    })
    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert result["handed_off"] == [access["key"]]
    assert result["handoff_failures"] == []
    assert "hcc-ai-bot" not in coordinator.labels(chrome)

    access["fields"]["status"] = {"name": "Done"}
    request = {
        "control_key": control["key"], "ticket_key": chrome["key"], "repos": ["insights-chrome"],
        "approved_plan_snapshot_hash": result["approved_plan_snapshot_hash"],
    }
    catalog = actions.bot_registry()
    with monkeypatch.context() as pending:
        catalog["agents"]["framework-config"]["trigger"]["jira"]["labels"] = ["unapproved-label"]
        pending.setattr(actions, "bot_registry", lambda: catalog)
        write_count = len(writes)
        with pytest.raises(ValueError, match="does not match the live catalog"):
            actions.handoff(request, CONFIG)
        assert len(writes) == write_count
    outcome = actions.handoff(request, CONFIG)
    assert outcome["agent"] == "framework-config"
    assert outcome["released_labels"] == ["hcc-ai-bot", "repo:insights-chrome"]
    assert CONFIG[2] not in coordinator.labels(chrome)
    assert coordinator.team_id(chrome, TEAM_FIELD) == route["team_id"]
    assert outcome["approved_plan_snapshot_hash"] == result["approved_plan_snapshot_hash"]
    with pytest.raises(ValueError, match="already released"):
        actions.handoff(request, CONFIG)

    chrome["fields"]["status"] = {"name": "Code Review"}
    gh_calls = []
    monkeypatch.setattr(actions, "run_gh", lambda args: gh_calls.append(args))
    result = actions.label_review_prs(request, CONFIG)
    assert result["labeled"] == []
    assert result["reviews_requested"] == []
    assert gh_calls == []


def test_handoff_rechecks_team(jira_store):
    store, writes = jira_store
    result = actions.handoff(approved_handoff(store), CONFIG)
    assert result["ticket_key"] == "RHCLOUD-102"
    assert CONFIG[2] in store["RHCLOUD-102"]["fields"]["labels"]
    assert "repo:rbac-config" in store["RHCLOUD-102"]["fields"]["labels"]
    assert any(name == "jira_update_issue" for name, _ in writes)

    store["RHCLOUD-102"]["fields"]["labels"] = ["phase:01"]
    store["RHCLOUD-102"]["fields"][TEAM_FIELD] = {"id": "another-team"}
    write_count = len(writes)
    with pytest.raises(ValueError, match="current PLANNER plan"):
        actions.handoff({"control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-102", "repos": ["rbac-config"]}, CONFIG)
    assert len(writes) == write_count


def test_repository_capacity_waits_until_another_epic_frees_a_slot(jira_store):
    store, writes = jira_store
    for index in range(4):
        key = f"RHCLOUD-{200 + index}"
        store[key] = issue(key, parent="RHCLOUD-199", labels=["repo:rbac-config", CONFIG[2]])
    store["RHCLOUD-204"] = issue("RHCLOUD-204", parent="RHCLOUD-199", labels=["repo:turnpike", CONFIG[2]])
    request = approved_handoff(store)
    with pytest.raises(ValueError, match="rbac-config has 4 implementation tickets for rbac-config"):
        actions.handoff(request, CONFIG)
    assert writes == []

    store["RHCLOUD-200"]["fields"]["status"]["name"] = "Code Review"
    assert actions.handoff(request, CONFIG)["triggered"] is True


def test_implementation_capacity_counts_only_the_selected_agent_and_repository(jira_store):
    store, _ = jira_store
    repo = "insights-rbac"
    short, qualified = "repo:insights-rbac", "repo:project-kessel/insights-rbac"
    assigned = [
        ("210", [short, CONFIG[2]], "In Progress", None),
        ("211", [qualified, CONFIG[2]], "New", None),
        ("212", [short, qualified], "In Progress", "/fs-code"),
        ("213", [qualified], "New", "/fs-code"),
        ("214", [qualified], "Code Review", "/fs-code"),
        ("215", [short, CONFIG[2]], "Release Pending", None),
        ("216", [short, CONFIG[2], coordinator.HUMAN_READY_LABEL], "In Progress", None),
        ("217", ["repo:rbac-config", CONFIG[2]], "In Progress", None),
    ]
    for number, labels, status, command in assigned:
        key = f"RHCLOUD-{number}"
        child = store[key] = issue(key, parent="RHCLOUD-199", labels=labels, status=status)
        if command:
            child["fields"]["comment"] = {
                "comments": [{"id": number, "author": {"account_id": "jira-bot"}, "body": command}],
            }

    assert actions.active_implementation_keys(
        "RHCLOUD", repo, [qualified, CONFIG[2]], CONFIG[2], None, set(),
    ) == {"RHCLOUD-210", "RHCLOUD-211"}
    assert actions.active_implementation_keys(
        "RHCLOUD", repo, [qualified], None, "/fs-code", set(),
    ) == {"RHCLOUD-212", "RHCLOUD-213"}


@pytest.mark.parametrize("status", ["Closed", "Done", "Resolved", "Release Pending"])
def test_handoff_ignores_finished_control_sibling(jira_store, status):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    previous = issue("RHCLOUD-103", labels=[CONFIG[0]], status=status)
    store[previous["key"]] = previous
    children, assessment = actions.fresh_assessment(control, CONFIG)
    assert [child["key"] for child in children] == ["RHCLOUD-102"]
    assert assessment["gaps"] == []

    assert actions.handoff(approved_handoff(store), CONFIG)["ticket_key"] == "RHCLOUD-102"
    assert all(args.get("issue_key") != previous["key"] for _, args in writes)

    previous["fields"]["status"]["name"] = "New"
    _, reopened = actions.fresh_assessment(control, CONFIG)
    assert "Parent has multiple same-Team control tickets" in reopened["gaps"]


def test_handoff_recognizes_unassigned_placeholder_without_sprint(jira_store):
    store, writes = jira_store
    child = store["RHCLOUD-102"]
    request = approved_handoff(store)
    child["fields"]["assignee"] = {"name": "someone"}
    with pytest.raises(ValueError, match="current PLANNER plan"):
        actions.handoff(request, CONFIG)
    child["fields"]["assignee"] = {"displayName": "Unassigned"}
    child["fields"]["customfield_10020"] = None
    result = actions.handoff(request, CONFIG)
    assert result["ticket_key"] == "RHCLOUD-102"
    assert child["fields"]["assignee"] == {"displayName": "Unassigned"}
    assert any(name == "jira_update_issue" for name, _ in writes)


def test_ticket_question_parks_only_affected_work_on_approval(jira_store, bot_memory, monkeypatch):
    store, writes = jira_store
    control, parked = store["RHCLOUD-101"], store["RHCLOUD-102"]
    active = store["RHCLOUD-103"] = issue("RHCLOUD-103")
    control["fields"]["labels"] = [CONFIG[0], "dev-bot-coordinator:needs-plan", "repo:rbac-config"]
    control["fields"]["comment"]["comments"] = []
    add_planner_comment(control, [parked, active], {
        parked["key"]: {"phase": "phase:01", "repository": "rbac-config"},
        active["key"]: {"phase": "phase:01", "repository": "rbac-config"},
    })
    state = PLANNER_STATES[control["key"]]
    state["validation_manifest"] = {"parking_inputs": {}}
    state["plan"]["questions"] = [{
        "id": "Q-1", "question": "Which behavior?", "scope": "tickets", "ticket_ids": [parked["key"], "P-1"],
    }]
    state["plan"]["tickets"].append({
        "id": "P-1", "action": "create", "summary": "Parked proposal", "description": "Waiting for Q-1",
        "dependencies": [], "routing": {"lane": "agent", "repository": "rbac-config", "team_id": TEAM_ID},
    })
    state["plan"]["diff"] = [{"id": "D1", "ticket_id": "P-1", "operation": "create", "summary": "Create work"}]
    reason = [{"type": "question", "question_ids": ["Q-1"]}]
    state["plan"]["parking"] = [{"key": "P-1", "reasons": reason}, {"key": parked["key"], "reasons": reason}]
    control["fields"]["comment"]["comments"].append({
        "id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all",
    })
    implementation = actions.implementation_bot()
    monkeypatch.setattr(actions, "implementation_bot", lambda: {
        **implementation, "repositories": [{"name": "rbac-config", "jira": [{"labels": ["repo:rbac-config"]}]}],
    })
    monkeypatch.setattr(actions, "coordinator_repositories", lambda: {"rbac-config"})
    monkeypatch.setattr(actions, "delegated_implementations", lambda: {})
    state["plan"]["questions"][0]["scope"] = "epic"
    with pytest.raises(ValueError, match="Blocking planner questions"):
        actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert writes == []
    state["plan"]["questions"][0]["scope"] = "tickets"
    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert "dev-bot-unclarified" in parked["fields"]["labels"]
    assert footer_parking_reasons(parked["fields"]["description"]) == reason
    assert read_parking(control, parked["key"])["data"]["active"] is True
    assert result["handed_off"] == [active["key"]]
    assert result["tickets"] == []
    assert all(not (name == "jira_create_issue") for name, _ in writes)


def test_ticket_scoped_question_needs_info_only_on_its_named_tickets():
    plan = {
        "questions": [{"id": "Q-1", "scope": "tickets", "ticket_ids": ["RHCLOUD-102"], "criterion_id": "AC-1"}],
        "tickets": [{"id": "RHCLOUD-103", "criterion_ids": ["AC-1"]}],
    }
    assert actions.plan_question_ticket_keys(plan) == {"RHCLOUD-102"}
    plan["questions"][0]["scope"] = "epic"
    assert actions.plan_question_ticket_keys(plan) == {"RHCLOUD-102", "RHCLOUD-103"}


def test_approval_rechecks_external_blocker_status(jira_store, monkeypatch):
    store, writes = jira_store
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    child["fields"]["issuelinks"] = [blocked_by("RHCLOUD-900")]
    store["RHCLOUD-900"] = issue("RHCLOUD-900", parent="RHCLOUD-999", status="Done")
    plan = {
        "parking_inputs": {}, "questions": [],
        "tickets": [{"id": child["key"], "routing": {"lane": "agent", "repository": "rbac-config"}, "dependencies": []}],
        "parking": [{"key": child["key"], "reasons": [{
            "type": "external_dependency", "blocker": "RHCLOUD-900", "status": "In Progress", "in_epic": False,
        }]}],
    }
    implementation = actions.implementation_bot()
    monkeypatch.setattr(actions, "implementation_bot", lambda: {**implementation, "repositories": [{"name": "rbac-config"}]})
    monkeypatch.setattr(actions, "coordinator_repositories", lambda: {"rbac-config"})
    monkeypatch.setattr(actions, "delegated_implementations", lambda: {})
    with pytest.raises(ValueError, match="Parking reasons changed"):
        actions.verify_live_parking(control, plan, [child], [control, child], TEAM_FIELD)
    assert writes == []


@pytest.mark.parametrize("finished_status", [None, "Closed", "Release Pending"])
def test_approved_plan_adds_block_from_prerequisite_to_dependent(jira_store, finished_status):
    store, writes = jira_store
    control, prerequisite = store["RHCLOUD-101"], store["RHCLOUD-102"]
    dependent = issue("RHCLOUD-103")
    store[dependent["key"]] = dependent
    control["fields"]["labels"] = [CONFIG[0], "dev-bot-coordinator:needs-plan", "repo:rbac-config"]
    control["fields"]["comment"]["comments"] = []
    add_planner_comment(control, [prerequisite, dependent], {
        prerequisite["key"]: {"phase": "phase:01", "repository": "rbac-config"},
        dependent["key"]: {"phase": "phase:02", "repository": "rbac-config"},
    })
    control["fields"]["comment"]["comments"].append({
        "id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all",
    })

    finished = issue("RHCLOUD-104", status=finished_status, labels=[])
    if finished_status:
        store[finished["key"]] = finished
    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

    assert not any(args.get("issue_key") == finished["key"] for _, args in writes)
    assert result["dependency_links_created"] == [{"blocker": prerequisite["key"], "blocked": dependent["key"]}]
    assert result["handed_off"] == [prerequisite["key"]]
    assert coordinator.linked_issues(dependent)[0] == {prerequisite["key"]}
    assert coordinator.linked_issues(prerequisite)[0] == set()
    assert actions.ensure_block_link(dependent["key"], prerequisite["key"]) is False
    assert [args for tool, args in writes if tool == "jira_create_issue_link"] == [{
        "link_type": "Blocks", "inward_issue_key": prerequisite["key"], "outward_issue_key": dependent["key"],
    }]


def test_approved_setup_labels_and_starts_implementation_without_issue_links(jira_store, monkeypatch):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["labels"] = ["dev-bot-coordinator", "dev-bot-coordinator:needs-plan"]
    child = store["RHCLOUD-102"]
    child["fields"]["labels"] = []
    child["fields"]["issuelinks"] = []
    later = issue("RHCLOUD-103", labels=[], links=[blocked_by("RHCLOUD-102")])
    store["RHCLOUD-103"] = later
    control["fields"]["comment"]["comments"] = []
    planner_hash = add_planner_comment(control, [child, later], {
        "RHCLOUD-102": {"phase": "phase:01", "repository": "insights-rbac"},
        "RHCLOUD-103": {"phase": "phase:02", "repository": "insights-rbac"},
    }, comment_id="699", request_comment_id="698")
    proposal = {
        "phase_assignments": {"phase:01": ["RHCLOUD-102"], "phase:02": ["RHCLOUD-103"]},
        "ticket_repositories": {"RHCLOUD-102": "insights-rbac", "RHCLOUD-103": "insights-rbac"},
        "planner_comment_id": "699",
        "planner_input_snapshot_hash": planner_hash,
        "ticket_snapshot_hash": coordinator.ticket_plan_digest(
            coordinator.ticket_plan_snapshot([child, later], TEAM_FIELD, CONFIG[2])
        ),
    }
    control["fields"]["comment"]["comments"] = [
        {
            "id": "700", "author": {"account_id": "jira-bot"},
            "body": "COORDINATOR: Coordinator update - Initial plan #1\n\nReview this setup.\n\n```coordinator-setup\n"
            + json.dumps(proposal)
            + "\n```",
        },
        {"id": "701", "author": {"account_id": "reviewer"}, "body": "COORDINATOR: I approve this proposal after review."},
    ]
    control["fields"]["comment"]["comments"].insert(0, {
        "id": "699", "author": {"account_id": "jira-bot"},
        "body": (
            f"{coordinator.PLANNER_HEADING} for RHCLOUD-100\n\n"
            "```planner-coordination\n"
            + json.dumps({
                "input_snapshot_hash": planner_hash,
                "ticket_assignments": {
                    "RHCLOUD-102": {"phase": "phase:01", "repository": "insights-rbac"},
                    "RHCLOUD-103": {"phase": "phase:02", "repository": "insights-rbac"},
                },
            })
            + "\n```\n\nPlanner request comment: 698"
        ),
    })
    monkeypatch.setattr(actions, "load_project_repos", lambda: {"insights-rbac": {}})

    result = actions.approve_setup(
        {"control_key": "RHCLOUD-101", "request_comment_id": "701"},
        CONFIG,
    )
    assert result["repositories"] == ["insights-rbac"]
    assert result["phase_labels_updated"] == ["RHCLOUD-102", "RHCLOUD-103"]
    assert result["handed_off"] == ["RHCLOUD-102"]
    assert result["handoff_failures"] == []
    assert result["next_action"] == "report_handoff_results"
    assert "root_links_added" not in result
    assert "repo:insights-rbac" in control["fields"]["labels"]
    assert "dev-bot-coordinator:active" in control["fields"]["labels"]
    assert set(child["fields"]["labels"]) == {"phase:01", "repo:insights-rbac", "dev-bot-agent-ready", CONFIG[2]}
    assert set(later["fields"]["labels"]) == {"phase:02", "repo:insights-rbac", "dev-bot-agent-ready"}
    assert not any(name == "jira_create_issue_link" for name, _ in writes)


def test_approved_repository_split_hands_off_children_and_keeps_parent_human_owned(jira_store, monkeypatch):
    store, _ = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, parent = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["labels"] = [CONFIG[0], "dev-bot-coordinator:needs-plan"]
    parent["fields"]["labels"] = []
    work = [
        issue("RHCLOUD-103", labels=["repo:insights-rbac"]),
        issue("RHCLOUD-104", labels=["repo:rbac-config"]),
    ]
    store.update({item["key"]: item for item in work})
    history = control["fields"]["comment"]["comments"]
    history[:] = []
    add_planner_comment(control, [parent, *work], {
        parent["key"]: {"phase": "phase:02", "lane": "human", "repository": None},
        work[0]["key"]: {"phase": "phase:01", "repository": "insights-rbac"},
        work[1]["key"]: {"phase": "phase:01", "repository": "rbac-config"},
    }, tickets=[{
        "id": parent["key"], "action": "split", "summary": "Retain cross-repository work",
        "description": "Track the individual repository changes.", "dependencies": [item["key"] for item in work],
    }, *[{"id": item["key"], "parent_id": parent["key"]} for item in work]])
    PLANNER_STATES[control["key"]]["validation_manifest"] = {
        "placement_required": True, "split_recommendations": {
            parent["key"]: {"assignment": {"team": TEAM_ID, "repos": []},
                            "repositories": ["insights-rbac", "rbac-config"], "evidence": "Separate code paths."},
        },
    }
    history.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all"})

    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

    assert result["handed_off"] == [item["key"] for item in work]
    assert set(parent["fields"]["labels"]) == {"phase:02", coordinator.HUMAN_READY_LABEL, coordinator.HUMAN_ONLY_LABEL}


def test_approved_plan_retains_administrative_ticket_outside_execution(jira_store, monkeypatch):
    store, writes = jira_store
    control, work = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["labels"] = [CONFIG[0], "dev-bot-coordinator:needs-plan"]
    control["fields"]["comment"]["comments"] = []
    work["fields"]["labels"] = ["repo:rbac-config"]
    reference = issue("RHCLOUD-103", labels=["dev-bot-needs-info"], summary="Administrative record")
    store[reference["key"]] = reference
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    add_planner_comment(control, [work, reference], {
        work["key"]: {"repository": "rbac-config"},
        reference["key"]: {"lane": "excluded", "repository": None},
    })
    state = PLANNER_STATES[control["key"]]
    state["validation_manifest"] = {"placement_required": True}
    retained = state["plan"]["tickets"][-1]
    retained["routing"]["reason"] = "Retain on the Epic for reference."
    retained["criterion_ids"] = []
    entries = control["fields"]["comment"]["comments"]
    entries.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all"})

    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

    assert result["phase_labels_updated"] == [work["key"]]
    assert result["handed_off"] == [work["key"]]
    assert result["handoff_blockers"] == []
    assert not any(args.get("issue_key") == reference["key"] for _, args in writes)
    assert actions.fresh_assessment(control, CONFIG)[1]["excluded_ticket_keys"] == [reference["key"]]
    assert coordinator.parent_key(reference) == "RHCLOUD-100"

    work["fields"]["status"] = {"name": "Done"}
    entries.append({"id": "502", "author": {"account_id": "reviewer"}, "body": "/coord complete"})
    transitioned = []
    monkeypatch.setattr(actions, "transition_to_release_pending", transitioned.append)
    actions.set_state({
        "control_key": control["key"],
        "state": "dev-bot-coordinator:complete",
        "request_comment_id": "502",
    }, CONFIG)
    assert transitioned == ["RHCLOUD-100", control["key"]]


def test_plan_approval_commands_select_diff_lines_without_requesting_another_plan(jira_store):
    store, _ = jira_store
    control = store["RHCLOUD-101"]
    entries = control["fields"]["comment"]["comments"]
    author = {"account_id": "reviewer"}
    entries.extend([
        {"id": "501", "author": author, "body": "/coord plan approve D1,D2"},
        {"id": "502", "author": author, "body": "/coord plan approve all"},
    ])
    plan = {"comment_id": "500", "diff": [{"id": key} for key in ("D1", "D2", "D3")]}
    assert actions.approved_diff_selection(control, "501", plan) == ({"D1", "D2"}, {"D3"})
    assert actions.approved_diff_selection(control, "502", plan) == ({"D1", "D2", "D3"}, set())
    assert all(coordinator.planner_focus(item) is None for item in entries[-2:])
    assert actions.APPROVAL_RE.fullmatch("approve all")
    assert not actions.APPROVAL_RE.fullmatch("/coord plan approve")


def test_setup_approval_requires_latest_user_feedback_to_be_in_proposal(jira_store):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    proposal = {
        "repository": "rbac-config",
        "phase_assignments": {"phase:01": ["RHCLOUD-102"]},
    }
    control["fields"]["comment"]["comments"] = [
        {"id": "710", "author": {"account_id": "jira-bot"}, "body": "COORDINATOR: Coordinator update - Initial plan #1\n```coordinator-setup\n" + json.dumps(proposal) + "\n```"},
        {"id": "711", "author": {"account_id": "reviewer"}, "body": "COORDINATOR: Please use insights-rbac instead."},
        {"id": "712", "author": {"account_id": "reviewer"}, "body": "COORDINATOR: Approved"},
    ]
    with pytest.raises(ValueError, match="stale"):
        actions.setup_proposal(control, "712")
    assert writes == []


@pytest.mark.parametrize("both_reviewers", [False, True])
def test_fullsend_approval_routes_each_stage_and_reuses_the_choice_in_later_phases(jira_store, monkeypatch, both_reviewers):
    store, writes = jira_store
    control, first = store["RHCLOUD-101"], store["RHCLOUD-102"]
    config_labels = [CONFIG[0], "dev-bot-coordinator:needs-plan"]
    control["fields"]["labels"] = config_labels
    first["fields"]["labels"] = []
    later = store["RHCLOUD-103"] = issue("RHCLOUD-103", links=[blocked_by(first["key"])])
    entries = control["fields"]["comment"]["comments"] = []
    add_planner_comment(control, [first, later], {
        first["key"]: {"phase": "phase:01", "repository": "insights-rbac"},
        later["key"]: {"phase": "phase:02", "repository": "insights-rbac"},
    })
    reviewer = "rbac-config-review, fullsend-review" if both_reviewers else "fullsend-review"
    command = f"approve all\ntriage: fullsend-triage\nimplementation: fullsend-implementation\nreview: {reviewer}"
    approval = {"id": "600", "author": {"account_id": "reviewer"},
                "body": command.replace("implementation: fullsend-implementation", "implementation: rbac-config, fullsend-implementation")}
    entries.append(approval)
    monkeypatch.setattr(actions, "load_project_repos", lambda: {
        "insights-rbac": {"upstream": "https://github.com/project-kessel/insights-rbac.git"},
    })
    request = {"control_key": control["key"], "request_comment_id": "600"}
    with pytest.raises(ValueError, match="Select one catalog agent for implementation"):
        actions.approve_setup(request, CONFIG)
    assert writes == []
    approval["body"] = command
    result = actions.approve_setup(request, CONFIG)
    assert result["handed_off"] == [first["key"]]
    assert result["agents"]["implementation"] == "fullsend-implementation"
    assert CONFIG[2] not in coordinator.labels(first)
    assert "repo:project-kessel/insights-rbac" in coordinator.labels(first)
    assert result["plan_snapshot"][first["key"]]["repo_labels"] == ["repo:insights-rbac"]

    approved_receipt = next(item["body"] for item in entries if "Coordinator agent selection:" in item["body"])
    entries.append({"id": "602", "author": {"account_id": "jira-bot"}, "body": (
        approved_receipt.replace("Applying approved plan", "Status update #2")
        .replace("fullsend-review", "rbac-config-review")
    )})

    entries.append({"id": "601", "author": {"account_id": "reviewer"}, "body": "/coord triage RHCLOUD-102"})
    triage = {**request, "request_comment_id": "601"}
    assert actions.triage_tickets(triage, CONFIG)["queued"] == [{"key": first["key"], "triggered": True}]
    assert actions.triage_tickets(triage, CONFIG)["queued"] == [{"key": first["key"], "triggered": False}]
    entries.append({"id": "603", "author": {"account_id": "reviewer"}, "body": "/coord triage RHCLOUD-102"})
    second_triage = {**request, "request_comment_id": "603"}
    assert actions.triage_tickets(second_triage, CONFIG)["queued"] == [{"key": first["key"], "triggered": True}]
    assert actions.triage_tickets(triage, CONFIG)["queued"] == [{"key": first["key"], "triggered": False}]
    assert actions.triage_tickets(second_triage, CONFIG)["queued"] == [{"key": first["key"], "triggered": False}]

    first["fields"]["status"] = {"name": "Code Review"}
    review_comments = []
    pr_labels = [{"name": "dev-bot"}]

    def gh(args):
        if args[:2] == ["pr", "list"]:
            return json.dumps([{"number": 17, "title": "[RHCLOUD-102] Fix", "labels": pr_labels}])
        if args[:2] == ["pr", "edit"]:
            assert args[2] == "17"
            pr_labels.extend({"name": label} for label in args[-1].split(","))
            return ""
        if args[:2] == ["pr", "view"]:
            return json.dumps({"labels": pr_labels})
        if args[0] == "api":
            return json.dumps([review_comments])
        assert args[:2] == ["pr", "comment"]
        review_comments.append({"body": args[-1]})
        return ""

    monkeypatch.setattr(actions, "run_gh", gh)
    review_request = {"control_key": control["key"], "ticket_key": first["key"]}
    reviewed = actions.label_review_prs(review_request, CONFIG)
    assert reviewed["reviews_requested"][0]["command"] == "/fs-review"
    assert reviewed["reviews_requested"][0]["number"] == 17
    assert reviewed["review_failures"] == []
    assert ({"name": "dev-bot-review"} in pr_labels) is both_reviewers
    retry = actions.label_review_prs(review_request, CONFIG)
    assert retry["reviews_requested"] == []
    assert retry["labeled"] == []
    assert review_comments == [{"body": "/fs-review"}]

    first["fields"]["status"] = {"name": "Done"}
    handoff_request = {"control_key": control["key"], "ticket_key": later["key"],
                       "repos": ["insights-rbac"], "approved_plan_snapshot_hash": result["approved_plan_snapshot_hash"]}
    assert actions.handoff(handoff_request, CONFIG)["triggered"] is True
    assert actions.handoff(handoff_request, CONFIG)["triggered"] is False
    assert [(args["issue_key"], args["comment"]) for name, args in writes
            if name == "jira_add_comment" and args["comment"].startswith("/fs-")] == [
        (first["key"], "/fs-code"), (first["key"], "/fs-triage"),
        (first["key"], "/fs-triage"), (later["key"], "/fs-code"),
    ]


@pytest.mark.parametrize("completed", ["prerequisite", "dependent"])
def test_approval_keeps_completed_dependencies_without_writing_links(jira_store, completed):
    store, writes = jira_store
    control, prerequisite = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["labels"] = [CONFIG[0], "dev-bot-coordinator:needs-plan"]
    dependent = issue("RHCLOUD-103", labels=["phase:02"])
    store[dependent["key"]] = dependent
    completed_child = prerequisite if completed == "prerequisite" else dependent
    completed_child["fields"]["status"] = {"name": "Done"}
    control["fields"]["comment"]["comments"] = []
    add_planner_comment(control, [prerequisite, dependent], {
        prerequisite["key"]: {"phase": "phase:01", "repository": "rbac-config"},
        dependent["key"]: {"phase": "phase:02", "repository": "rbac-config"},
    })
    control["fields"]["comment"]["comments"].append({
        "id": "501", "author": {"account_id": "reviewer"}, "body": "approve all",
    })

    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

    assert result["handoff_blockers"] == []
    assert any("Coordinator plan applied:" in comment["body"] for comment in coordinator.comments(control))
    assert result["dependency_links_created"] == []
    assert not any(name == "jira_create_issue_link" or args.get("issue_key") == completed_child["key"]
                   for name, args in writes)
    current = coordinator.current_planner_plan(control, [prerequisite, dependent], TEAM_FIELD, {"rbac-config"})
    assert current["current"]
    assert current["assignments"][dependent["key"]]["dependencies"] == [prerequisite["key"]]


@pytest.mark.parametrize("action", ["refine", "split", "remove_from_epic"])
def test_approval_refuses_edits_to_children_closed_after_publication(jira_store, action):
    store, writes = jira_store
    control, ticket = store["RHCLOUD-101"], store["RHCLOUD-102"]
    ticket_key = ticket["key"]
    control["fields"]["comment"]["comments"] = []
    add_planner_comment(control, [ticket], {
        ticket_key: {"phase": "phase:01", "repository": "rbac-config"},
    }, diff=[{"id": "D1", "ticket_id": ticket_key, "operation": action}],
       tickets=[{"id": ticket_key, "action": action}])
    control["fields"]["comment"]["comments"].append({
        "id": "501", "author": {"account_id": "reviewer"}, "body": "approve all",
    })
    ticket["fields"]["status"] = {"name": "Closed"}

    with pytest.raises(ValueError, match=rf"{ticket_key} is completed.*{action}"):
        actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

    assert writes == []


@pytest.mark.parametrize("different_jira_formats", [False, True])
def test_approval_applies_refinement_from_original_snapshot_and_resumes(jira_store, monkeypatch, different_jira_formats):
    store, writes = jira_store
    control, ticket = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["labels"] = [CONFIG[0], "dev-bot-coordinator:needs-plan"]
    control["fields"]["comment"]["comments"] = []
    ticket_key = ticket["key"]
    planned = {
        "id": ticket_key, "action": "refine", "summary": "Refined summary",
        "description": "Refined description", "definition_of_done": ["Routing succeeds"],
        "verification": ["Check the routing result"],
    }
    if different_jira_formats:
        original = "Description\nBranch naming"
        ticket["fields"].update(description=original, updated="2026-12-16T13:52:00Z")
        planned["description"] = "Refined description. See RHCLOUD-104."
        get_issue, search_all = actions.get_issue, actions.search_all

        def issue_details(key):
            item = get_issue(key)
            if key != ticket_key:
                return item
            fields = item["fields"]
            description = (
                "## Description\n\n- Branch naming" if fields["description"] == original
                else fields["description"].replace("RHCLOUD-104", "[RHCLOUD-104](https://jira.example/browse/RHCLOUD-104)")
            )
            return {**item, "browse_url": f"https://jira.example/browse/{key}", "fields": {**fields, "description": description}}

        def issue_search(query, fields="*all"):
            if query == f'key = "{ticket_key}"':
                return [ticket]
            return [
                {**item, "fields": {**item["fields"], "description": item["fields"]["description"].replace(
                    planned["description"], "Refined description. See \nRHCLOUD-104\n.",
                )}}
                if item["key"] == ticket_key and strip_coordinator_updates(item["fields"]["description"]) == planned["description"] else item
                for item in search_all(query, fields)
            ]

        monkeypatch.setattr(actions, "get_issue", issue_details)
        monkeypatch.setattr(actions, "search_all", issue_search)
    add_planner_comment(control, [ticket], {
        ticket_key: {"phase": "phase:01", "repository": "rbac-config", "lane": "agent"},
    }, diff=[{"id": "D1", "ticket_id": ticket_key, "operation": "refine"}], tickets=[planned])
    approval = {"id": "500", "author": {"account_id": "reviewer"}, "body": "How do I approve all changes?"}
    control["fields"]["comment"]["comments"].append(approval)
    request = {"control_key": control["key"], "request_comment_id": "500"}
    with pytest.raises(ValueError, match="required authorization"):
        actions.approve_setup(request, CONFIG)
    assert not writes
    approval["body"] = "approve all"
    set_labels = actions.set_labels
    with monkeypatch.context() as patch:
        def unavailable(*_):
            raise RuntimeError("Simulated label update failure")

        patch.setattr(actions, "set_labels", unavailable)
        with pytest.raises(RuntimeError, match="label update failure"):
            actions.approve_setup(request, CONFIG)
    assert actions.set_labels is set_labels
    assert strip_coordinator_updates(ticket["fields"]["description"]) == planned["description"]

    result = actions.approve_setup(request, CONFIG)
    assert ticket["fields"]["summary"] == planned["summary"]
    assert strip_coordinator_updates(ticket["fields"]["description"]) == planned["description"]
    assert ticket["fields"]["description"].count("[ref: plan-v1/refine]") == 1
    assert ticket["fields"]["description"].count("[ref: plan-v1/dod]") == 1
    assert len([args for name, args in writes if name == "jira_update_issue"
                and args["issue_key"] == ticket_key and "description" in json.loads(args["fields"])]) == 1
    assert result["handed_off"] == [ticket_key]
    assert any("Coordinator plan applied:" in comment["body"] for comment in coordinator.comments(control))
    assert sum("Coordinator plan application:" in comment["body"] for comment in coordinator.comments(control)) == 1


def test_refinement_preserves_the_existing_coordinator_updates_block(jira_store):
    store, _ = jira_store
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    before = child["fields"]["description"]
    old = Update(1, "Q-2", "2026-12-17 14:50 CET", "Keep the existing route")
    child["fields"]["description"], _, _ = append_updates(before, before, [old])
    source = {"summary": child["fields"]["summary"], "description": before}
    planned = {"action": "refine", "summary": "New summary", "description": "New scope"}
    entry = Update(2, "refine", "2026-12-17 14:52 CET", "Refine the ticket scope")
    assert actions.update_planned_ticket(control, child["key"], planned, source, CONFIG[0], entries=[entry])
    updated = child["fields"]["description"]
    assert strip_coordinator_updates(updated) == "New scope"
    assert updated.index("[ref: plan-v2/refine]") < updated.index("[ref: plan-v1/Q-2]")


@pytest.mark.parametrize("search_updated", ["2026-12-16T13:51:00Z", "2026-12-16T13:52:00Z"])
def test_refinement_blocks_real_edits_and_outdated_search_results(jira_store, monkeypatch, search_updated):
    store, writes = jira_store
    control, ticket = store["RHCLOUD-101"], store["RHCLOUD-102"]
    ticket["fields"].update(description="## Updated requirements", updated="2026-12-16T13:52:00Z")
    indexed = {
        **ticket, "fields": {**ticket["fields"], "description": "Updated requirements", "updated": search_updated},
    }
    monkeypatch.setattr(actions, "search_all", lambda *_args: [indexed])
    source = {"summary": ticket["fields"]["summary"], "description": "Original requirements"}
    approved = {"action": "refine", "summary": "Refined summary", "description": "Refined description"}
    with pytest.raises((RuntimeError, ValueError), match="disagree|changed while applying"):
        actions.update_planned_ticket(control, ticket["key"], approved, source, CONFIG[0])
    assert writes == []


def test_review_label_is_added_to_matching_open_prs_only(jira_store, monkeypatch):
    store, _ = jira_store
    child = store["RHCLOUD-102"]
    child["fields"]["labels"].extend(["repo:rbac-config", CONFIG[2]])
    monkeypatch.setattr(actions, "load_project_repos", lambda: {
        "rbac-config": {"upstream": "https://github.com/project-kessel/rbac-config.git"},
    })
    gh_calls = []

    def run_gh(args):
        gh_calls.append(args)
        if args[:3] == ["pr", "list", "--repo"]:
            return json.dumps([
                {"number": 7, "title": "[RHCLOUD-102] Add permission check", "labels": []},
                {"number": 8, "title": "[RHCLOUD-1020] Similar key", "labels": []},
                {"number": 9, "title": "[RHCLOUD-102] Docs", "labels": [{"name": "dev-bot-review"}]},
            ])
        if args[:2] == ["pr", "view"]:
            return json.dumps({"labels": [{"name": "dev-bot-review"}]})
        return ""

    monkeypatch.setattr(actions, "run_gh", run_gh)
    result = actions.label_review_prs({"control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-102"}, CONFIG)
    assert [item["number"] for item in result["labeled"]] == [7]
    assert result["labeled"][0]["added_labels"] == ["dev-bot-review"]
    assert [item["number"] for item in result["already_labeled"]] == [9]
    assert any(call[:2] == ["pr", "edit"] for call in gh_calls)


def test_code_review_routes_human_and_bot_prs_from_a_child_without_repo_labels(jira_store, monkeypatch):
    store, writes = jira_store
    child = store["RHCLOUD-102"]
    child["fields"]["status"] = {"name": "Code Review"}
    child["fields"][TEAM_FIELD] = {"id": "another-team"}
    monkeypatch.delenv("GH_USER_NAME", raising=False)
    monkeypatch.setattr(actions, "load_project_repos", lambda: {
        "rbac-config": {"upstream": "https://github.com/project-kessel/rbac-config.git"},
    })
    prs = {7: ("alice", ["docs"]), 8: ("PLATEX-REHOR-BOT", []), 9: ("bob", ["dev-bot"])}
    edits = []

    def run_gh(args):
        if args[:2] == ["api", "user"]:
            return "platex-rehor-bot\n"
        if args[:2] == ["pr", "list"]:
            return json.dumps([
                {"number": number, "title": "[RHCLOUD-102] Work", "author": {"login": author},
                 "labels": [{"name": label} for label in labels]}
                for number, (author, labels) in prs.items()
            ])
        number = int(args[2])
        if args[:2] == ["pr", "edit"]:
            edits.append((number, args[-1]))
            prs[number][1].extend(args[-1].split(","))
            return ""
        assert args[:2] == ["pr", "view"]
        return json.dumps({"labels": [{"name": label} for label in prs[number][1]]})

    monkeypatch.setattr(actions, "run_gh", run_gh)
    request = {"control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-102"}
    result = actions.label_review_prs(request, CONFIG)
    assert edits == [(7, "dev-bot,dev-bot-review"), (9, "dev-bot-review")]
    assert [item["number"] for item in result["labeled"]] == [7, 9]
    assert "docs" in prs[7][1]
    assert actions.label_review_prs(request, CONFIG)["labeled"] == []
    child["fields"]["status"] = {"name": "In Progress"}
    prs[7][1].clear()
    assert actions.label_review_prs(request, CONFIG)["labeled"] == []
    assert len(edits) == 2
    assert writes == []


def test_optional_pr_lookup_failure_does_not_stop_a_later_repo(jira_store, monkeypatch):
    store, _ = jira_store
    store["RHCLOUD-101"]["fields"]["labels"].append("repo:insights-rbac")
    store["RHCLOUD-102"]["fields"]["status"] = {"name": "Code Review"}
    monkeypatch.setenv("GH_USER_NAME", "platex-rehor-bot")
    monkeypatch.setattr(actions, "load_project_repos", lambda: {
        "insights-rbac": {"upstream": "https://github.com/project-kessel/insights-rbac.git"},
        "rbac-config": {"upstream": "https://github.com/project-kessel/rbac-config.git"},
    })
    updated = []

    def gh(args):
        if args[:2] == ["pr", "list"]:
            if args[3] == "project-kessel/insights-rbac":
                raise RuntimeError("GitHub rate limit")
            return json.dumps([{"number": 7, "title": "[RHCLOUD-102] Fix", "author": {"login": "alice"}}])
        if args[:2] == ["pr", "edit"]:
            updated.extend(args[-1].split(","))
            return ""
        assert args[:2] == ["pr", "view"]
        return json.dumps({"labels": [{"name": label} for label in updated]})

    monkeypatch.setattr(actions, "run_gh", gh)
    request = {"control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-102"}
    result = actions.label_review_prs(request, CONFIG)
    assert result["repository_errors"] == {"insights-rbac": "GitHub rate limit"}
    assert [item["number"] for item in result["labeled"]] == [7]
    assert updated == ["dev-bot", "dev-bot-review"]

    store["RHCLOUD-102"]["fields"]["labels"] = [CONFIG[2], "repo:insights-rbac"]
    released = actions.label_review_prs(request, CONFIG)
    assert released["repository_errors"] == {"insights-rbac": "GitHub rate limit"}
    assert released["labeled"] == []


@pytest.mark.parametrize("edit_fails", [True, False])
def test_review_label_assignment_skips_failed_prs_and_bot_followups(jira_store, monkeypatch, edit_fails):
    store, writes = jira_store
    child = store["RHCLOUD-102"]
    child["fields"]["status"] = {"name": "Code Review"}
    child["fields"]["labels"].extend(["repo:rbac-config", CONFIG[2]])
    monkeypatch.setenv("GH_USER_NAME", "configured-rehor")
    upstream = "project-kessel/rbac-config"
    monkeypatch.setattr(actions, "load_project_repos", lambda: {
        "rbac-config": {"upstream": f"https://github.com/{upstream}.git"},
    })
    prs = {
        7: ({"login": "alice"}, []),
        8: ({"login": "PLATEX-REHOR-BOT"}, ["dev-bot-review"]),
        9: ({"login": "bob"}, []),
        10: ({"login": "configured-rehor"}, []),
        11: ({"login": "other-app[bot]"}, ["dev-bot-review"]),
    }
    edits = []
    denied = "GraphQL: Resource not accessible by personal access token (addLabelsToLabelable)"

    def gh(args):
        if args[:2] == ["pr", "list"]:
            return json.dumps([
                {"number": number, "title": "[RHCLOUD-102] Work", "author": author,
                 "labels": [{"name": name} for name in names]}
                for number, (author, names) in prs.items()
            ])
        number = int(args[2])
        if args[:2] == ["pr", "edit"]:
            edits.append((number, args[-1]))
            if number == 7 and edit_fails:
                raise RuntimeError(denied)
            if number != 7:
                prs[number][1].extend(args[-1].split(","))
            return ""
        assert args[:2] == ["pr", "view"]
        return json.dumps({"labels": [{"name": name} for name in prs[number][1]]})

    monkeypatch.setattr(actions, "run_gh", gh)
    result = actions.label_review_prs({"control_key": "RHCLOUD-101", "ticket_key": child["key"]}, CONFIG)
    assert edits == [(7, "dev-bot,dev-bot-review"), (9, "dev-bot,dev-bot-review"), (10, "dev-bot-review")]
    assert [item["number"] for item in result["labeled"]] == [9, 10]
    assert result["label_failures"] == [{
        "repo": upstream, "number": 7, "url": f"https://github.com/{upstream}/pull/7",
        "labels": ["dev-bot", "dev-bot-review"],
        "error": denied if edit_fails else f"PR label update was not verified for {upstream}#7",
    }]
    assert writes == []


def test_triage_selects_all_or_named_direct_work_tickets(jira_store):
    store, writes = jira_store
    store["RHCLOUD-103"] = issue("RHCLOUD-103", team="another-team", description="Clarify the API")
    store["RHCLOUD-104"] = issue("RHCLOUD-104", labels=[CONFIG[0]])
    store["RHCLOUD-105"] = issue("RHCLOUD-105", parent="RHCLOUD-103")
    comments = store["RHCLOUD-101"]["fields"]["comment"]["comments"]
    comment = {"id": "600", "author": {"account_id": "reviewer"}, "body": "/coord triage all"}
    comments.append(comment)
    request = {"control_key": "RHCLOUD-101", "request_comment_id": "600"}
    result = actions.triage_tickets(request, CONFIG)
    assert [ticket["key"] for ticket in result["tickets"]] == ["RHCLOUD-102"]
    comment["body"] = "/coord triage rhcloud-103, RHCLOUD-102"
    assert [ticket["key"] for ticket in actions.triage_tickets(request, CONFIG)["tickets"]] == [
        "RHCLOUD-103", "RHCLOUD-102",
    ]
    comment["body"] = "/coord triage RHCLOUD-105"
    with pytest.raises(ValueError, match="outside the Epic"):
        actions.triage_tickets(request, CONFIG)
    assert writes == []


def test_fullsend_triage_all_batches_and_resumes_rendered_jira_anchors(jira_store, monkeypatch):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    history = control["fields"]["comment"]["comments"]
    history.append({"id": "600", "author": {"account_id": "reviewer"},
                    "body": "/coord triage all using fullsend-triage"})
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", lambda: {"insights-rbac": {}})
    monkeypatch.setenv("FABRIC_FULLSEND_JIRA_ACCOUNT_ID", "fullsend-fixture")
    for number in range(600, 614):
        key = f"RHCLOUD-{number}"
        store[key] = issue(key, labels=["repo:insights-rbac"])
    store["RHCLOUD-102"]["fields"].update(status={"name": "In Progress"}, labels=["repo:insights-rbac"])
    for number, overrides in (
        (614, {"status": "Release Pending"}), (615, {"labels": ["repo:insights-rbac", "dev-bot-triaged"]}),
        (616, {"team": "another-team"}), (617, {"status": "Code Review"}),
    ):
        key = f"RHCLOUD-{number}"
        store[key] = issue(key, **{"labels": ["repo:insights-rbac"], **overrides})
    store["RHCLOUD-600"]["fields"]["comment"] = {"comments": [
        {"id": "700", "author": {"account_id": "jira-bot"},
         "body": "Coordinator triage request: [RHCLOUD-101](https://jira.example/browse/RHCLOUD-101)#600 /fs-triage"},
        {"id": "701", "author": {"account_id": "jira-bot"}, "body": "/fs-triage"},
    ]}
    store["RHCLOUD-601"]["fields"]["comment"] = {"comments": [
        {"id": "702", "author": {"account_id": "fullsend-fixture"},
         "body": "🤖 Finished Triage · ✅ Success · Started 3:46 PM UTC"},
    ]}
    store["RHCLOUD-602"]["fields"]["comment"] = {"comments": [
        {"id": "703", "author": {"account_id": "fullsend-fixture"},
         "body": "🤖 Finished Triage · ❌ Failure"},
    ]}
    request = {"control_key": control["key"], "request_comment_id": "600"}

    first = actions.triage_tickets(request, CONFIG)
    assert first["status"] == "batch_pending"
    assert first["remaining_batches"] == 1
    assert first["queued"][0] == {"key": "RHCLOUD-600", "triggered": False}
    assert writes[0][1]["issue_key"] == control["key"]
    assert "Starting Fullsend batch 1 of 2" in writes[0][1]["comment"]
    assert not any(comment["body"].endswith("Coordinator action: triage-600") for comment in history)

    second = actions.triage_tickets(request, CONFIG)
    assert second["status"] == "completed"
    commands = [args["issue_key"] for name, args in writes
                if name == "jira_add_comment" and args["comment"] == "/fs-triage"]
    assert commands == [f"RHCLOUD-{number}" for number in range(602, 614)]
    assert any("Starting Fullsend batch 2 of 2" in comment["body"] for comment in history)
    assert history[-1]["body"].endswith("Coordinator action: triage-600")
    write_count = len(writes)
    assert actions.triage_tickets(request, CONFIG)["status"] == "completed"
    assert len(writes) == write_count


def test_status_posts_the_live_epic_table_once(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    control = store["RHCLOUD-101"]
    first = store["RHCLOUD-102"]
    first["fields"]["description"] = (
        "Document the v2 contract for role/(definitions|permissions).\n\n"
        "h3. Acceptance criteria: Specify read|write errors.\n"
        "- Include one example.\n"
        "Background\n"
        "Check the draft locally."
    )
    first["names"] = {"customfield_11111": "Acceptance Criteria"}
    first["fields"]["customfield_11111"] = {
        "type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Cover authorization."}]},
        ],
    }
    store["RHCLOUD-103"] = issue(
        "RHCLOUD-103", team="another-team", status="Closed", description="", summary="Framework docs",
    )
    store["RHCLOUD-104"] = issue("RHCLOUD-104", labels=[CONFIG[0]])
    store["RHCLOUD-105"] = issue("RHCLOUD-105", parent="RHCLOUD-103")
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"}, "body": "COORDINATOR: /coord status",
    })
    request = {"action": "status", "control_key": control["key"], "request_comment_id": "600"}

    assert not actions.is_plan_feedback(control["fields"]["comment"]["comments"][-1])
    assert actions.dispatch(request)["commented"] is True
    assert actions.dispatch(request)["commented"] is False
    [(tool, payload)] = writes
    assert tool == "jira_add_comment"
    assert payload["issue_key"] == control["key"]
    body = payload["comment"]
    assert "| Ticket | Jira status | Short description | Acceptance criteria |" in body
    assert (
        "| RHCLOUD-102 | New | Document the v2 contract for role/(definitions｜permissions). | "
        "Cover authorization. • Specify read｜write errors. • Include one example. |" in body
    )
    assert "| RHCLOUD-103 | Closed | Framework docs | Not specified |" in body
    assert "Check the draft locally." not in body
    assert "RHCLOUD-104" not in body and "RHCLOUD-105" not in body
    assert not actions.is_plan_feedback({"author": {"account_id": "reviewer"}, "body": "COORDINATOR: /coord tickets"})


def test_status_graph_groups_jira_dependencies_by_phase(jira_store):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"}, "body": "/coord status",
    })
    store["RHCLOUD-102"] = issue("RHCLOUD-102", labels=["phase:02"], links=[blocked_by("RHCLOUD-103")])
    store["RHCLOUD-103"] = issue("RHCLOUD-103", labels=["phase:02"], links=[blocked_by("RHCLOUD-104")])
    store["RHCLOUD-104"] = issue("RHCLOUD-104", labels=["phase:01"])
    store["RHCLOUD-105"] = issue("RHCLOUD-105", links=[blocked_by("RHCLOUD-998")])
    actions.project_status({"control_key": control["key"], "request_comment_id": "600"}, CONFIG)
    body = writes[0][1]["comment"]
    assert "**Phase 1**\n\n- RHCLOUD-104" in body
    assert (
        "**Phase 2**\n\n- RHCLOUD-102\n"
        "\u2003\u2003• RHCLOUD-103\n\u2003\u2003\u2003\u2003• RHCLOUD-104 (Phase 1)"
    ) in body
    assert "**Unphased**\n\n- RHCLOUD-105\n\u2003\u2003• RHCLOUD-998 (outside this Epic's work tickets)" in body


def test_status_graph_terminates_on_circular_jira_links():
    tickets = [
        issue("RHCLOUD-102", links=[blocked_by("RHCLOUD-103")]),
        issue("RHCLOUD-103", links=[blocked_by("RHCLOUD-102")]),
    ]
    assert "\u2003\u2003\u2003\u2003• RHCLOUD-102 (circular dependency)" in actions.dependency_graph(tickets, limit=9_000)


def test_list_agents_shows_cross_team_catalog_and_repository_bullets(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    monkeypatch.setattr(actions, "search_all", lambda *_args: pytest.fail("Agents needs no child search"))
    monkeypatch.setattr(actions, "bot_registry", lambda: {
        "teams": {"framework": {"name": "Console - Framework"}},
        "agents": {
            "reviewer": {
                "repositories": [{"name": "notifications"}, {"name": "rbac"}, {"name": "rbac"}],
                "trigger": {"github": {"comment": "/review", "eligible_authors": ["dependabot[bot]"]}},
            },
            "coordinator": {},
            "framework-config": {
                "teams": ["framework"], "role": "implementation", "repositories": [{"name": "insights-chrome"}],
                "trigger": {"jira": {"labels": ["hcc-ai-bot"]}, "use_repository_label": True},
            },
        },
    })
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"}, "body": "/coord agents",
    })

    assert actions.dispatch({
        "action": "list", "control_key": control["key"], "request_comment_id": "600",
    })["commented"] is True
    body = writes[0][1]["comment"]
    rows = [line for line in body.split("\n") if line.startswith("|")]
    assert rows == [
        "| Agent | Team | Role | Trigger | Repositories |",
        "| --- | --- | --- | --- | --- |",
        "| coordinator | — | — | — | — |",
        "| framework-config | Console - Framework | implementation | Jira labels `hcc-ai-bot` + repository label | insights-chrome |",
        "| reviewer | — | — | GitHub comment /review · GitHub authors `dependabot[bot]` | notifications, rbac |",
    ]


def test_plain_language_roster_reply_can_use_the_catalog_as_its_body(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    monkeypatch.setattr(actions, "bot_registry", lambda: {"agents": {
        "framework-config": {"role": "implementation", "repositories": [{"name": "insights-chrome"}]},
    }})
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"}, "body": "Which agents are available?",
    })
    request = {
        "action": "comment", "control_key": control["key"], "action_id": "reply-600",
        "include_agent_catalog": True, "next_steps": ["Check the current plan for ticket routing."],
    }

    assert actions.dispatch(request)["commented"] is True
    assert actions.dispatch(request)["commented"] is False
    [(tool, payload)] = writes
    assert tool == "jira_add_comment"
    assert "| framework-config | — | implementation | — | insights-chrome |" in payload["comment"]


def test_freeform_coord_question_remains_coordinator_feedback(jira_store):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    comment = {
        "id": "600", "author": {"account_id": "reviewer"},
        "body": "COORDINATOR: /coord ask Plan for phase 02 looks stale. Why?",
    }
    control["fields"]["comment"]["comments"].append(comment)
    assert coordinator.is_coordination_feedback(comment)
    assert coordinator.planner_focus(comment) is None
    assert not actions.is_plan_feedback(comment)
    with pytest.raises(ValueError, match="explicit /coord agents"):
        actions.list_control({"control_key": control["key"], "request_comment_id": "600"}, CONFIG)
    assert writes == []


def test_subtask_inherits_parent_team_and_refuses_mismatch(jira_store):
    store, _ = jira_store
    parent = store["RHCLOUD-100"]
    parent["fields"]["issuetype"] = {"name": "Story"}
    child_type, additional = actions.creation_fields(store["RHCLOUD-101"], TEAM_FIELD, ["phase:01"])
    assert child_type == "Sub-task"
    assert additional == {"parent": "RHCLOUD-100", "labels": ["phase:01"]}
    parent["fields"][TEAM_FIELD] = {"id": "another-team"}
    with pytest.raises(ValueError, match="inherits Team from parent"):
        actions.creation_fields(store["RHCLOUD-101"], TEAM_FIELD, ["phase:01"])


def test_normal_ticket_creation_requires_explicit_named_proposal(jira_store):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    planner_comment = control["fields"]["comment"]["comments"][-1]
    PLANNER_STATES[control["key"]]["plan"]["tickets"].append({
        "id": "P-1", "action": "create", "summary": "Add routing test",
        "description": "Verify route selection", "criterion_ids": [],
        "definition_of_done": ["The route is tested"], "verification": ["Run the routing test"],
        "touched_modules": ["routing"], "dependencies": [],
        "readiness": {
            "clear_goal": True, "verifiable_done": True, "one_pr_scope": True,
            "touched_modules_known": True, "dependencies_known": True,
        },
        "routing": {"lane": "agent", "repository": "rbac-config"},
    })
    control["fields"]["comment"]["comments"] = [
        planner_comment,
        {"id": "501", "author": {"account_id": "jira-bot"}, "body": "COORDINATOR: Coordinator update - Status update #1\n\nProposal P-1: add a routing test"},
        {"id": "502", "author": {"account_id": "reviewer"}, "body": "COORDINATOR: Please do not create P-1 yet"},
    ]
    request = {
        "control_key": "RHCLOUD-101", "request_comment_id": "502", "proposal_id": "P-1",
        "phase": "01", "summary": "Add routing test", "description": "Verify route selection",
    }
    with pytest.raises(ValueError, match="explicit user request"):
        actions.create_ticket(request, CONFIG)
    assert not any(name == "jira_create_issue" for name, _ in writes)

    control["fields"]["comment"]["comments"][-1]["body"] = "/coord create P-1"
    control["fields"]["comment"]["comments"].append(
        {"id": "503", "author": {"account_id": "reviewer"}, "body": "How does this link to the rest of the plan?"}
    )
    created = actions.create_ticket(request, CONFIG)
    assert created["ticket_key"] == "RHCLOUD-105"
    assert set(store["RHCLOUD-105"]["fields"]["labels"]) == {
        "phase:01", "repo:rbac-config", "dev-bot-agent-ready", "plan-ticket:P-1",
    }


@pytest.mark.parametrize("existing", [False, True])
def test_approval_places_proposed_ticket_with_its_owning_team(jira_store, monkeypatch, existing):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD, None)
    child["fields"]["labels"].append("repo:rbac-config")
    route = coordinator.delegated_implementations()["insights-chrome"]
    state = PLANNER_STATES[control["key"]]
    state["validation_manifest"] = {"placement_required": True}
    state["plan"]["tickets"].append({
        "id": "P-1", "action": "create", "summary": "Document Chrome routing",
        "description": "Describe how routing works.", "dependencies": [],
        "definition_of_done": ["Chrome routing is documented."],
        "verification": ["Review the routing documentation."],
        "routing": {"lane": "agent", "repository": "insights-chrome",
                    "team_id": route["team_id"], "agent": route["agent"]},
    })
    state["plan"]["diff"] = [{"id": "D1", "operation": "create", "ticket_id": "P-1"}]
    if existing:
        store["RHCLOUD-105"] = issue(
            "RHCLOUD-105", team="", labels=["plan-ticket:P-1"],
            description="Coordinator proposal: RHCLOUD-101#499 P-1",
        )
    control["fields"]["comment"]["comments"].append({
        "id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all",
    })

    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

    assert result["tickets"] == [{"proposal_id": "P-1", "ticket_key": "RHCLOUD-105", "created": not existing}]
    assert result["next_action"] == "report_handoff_results"
    created = store["RHCLOUD-105"]
    assert coordinator.team_id(created, TEAM_FIELD) == route["team_id"]
    assert "repo:insights-chrome" in coordinator.labels(created)
    create_writes = [args for name, args in writes if name == "jira_create_issue"]
    if existing:
        assert create_writes == []
    else:
        [args] = create_writes
        assert json.loads(args["additional_fields"]) == {
            "epicKey": "RHCLOUD-100", TEAM_FIELD: route["team_id"],
            "labels": ["repo:insights-chrome", "plan-ticket:P-1"],
        }


@pytest.mark.parametrize("failure", ["history", "runtime", "unavailable", "concurrent_pause", "inactive"])
def test_runtime_failure_pauses_the_control_and_posts_once(
    jira_store, monkeypatch, bot_memory, tmp_path, failure,
):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    key = control["key"]
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"action": "triage-planned", "control_key": key}))
    from planner_memory_tools import require_active_task

    monkeypatch.setattr(actions, "require_active_task", require_active_task)
    monkeypatch.setattr(sys, "argv", ["actions.py", "--request-file", str(request)])
    jira_call = actions.jira_call
    memory_calls = []
    if failure == "unavailable":
        bot_memory.memory_call("task_add", {
            "external_key": key, "source_type": "jira", "instance_id": os.environ["BOT_INSTANCE_ID"],
            "status": "in_progress", "metadata": {},
        })

    def memory(tool, args):
        memory_calls.append(tool)
        if failure == "concurrent_pause" and args.get("status") == "paused":
            bot_memory.memory_call("task_update", {
                "external_key": key, "source_type": "jira", "paused_reason": "Paused by operator",
            })
        return bot_memory.memory_call(tool, args)

    def jira(tool, args):
        if failure == "unavailable":
            if tool == "jira_add_comment":
                writes.append((tool, args))
            return None
        if tool == "jira_get_issue" and args["issue_key"] == key and args.get("comment_limit") == 0:
            if failure == "inactive":
                bot_memory.memory_call("task_add", {
                    "external_key": key, "source_type": "jira", "instance_id": os.environ["BOT_INSTANCE_ID"],
                    "status": "archived", "metadata": {},
                })
            return control
        if tool == "jira_get_issue" and args["issue_key"] == key and args.get("comment_limit") == 100:
            if failure == "runtime":
                raise RuntimeError("raw upstream error details")
            return {"key": key, "comments": [{"id": str(i)} for i in range(1, 101)]}
        return jira_call(tool, args)

    monkeypatch.setattr(actions, "resolve_memory_tools", lambda: (memory, lambda: None))
    monkeypatch.setattr(actions, "jira_call", jira)
    monkeypatch.setattr(actions, "get_issue", lambda key: coordinator.get_issue_with_history(key, "*all", jira))

    with pytest.raises(RuntimeError):
        actions.main()
    task = bot_memory.memory_call("task_get", {"external_key": key, "source_type": "jira"})
    if failure == "inactive":
        assert task["status"] == "archived"
        assert writes == memory_calls == []
        return
    assert task["status"] == "paused"
    if failure == "concurrent_pause":
        assert task["paused_reason"] == "Paused by operator"
        assert "coordinator_failure" not in task["metadata"]
        assert writes == [] and memory_calls == ["task_update"]
        return
    saved = task["metadata"]["coordinator_failure"]
    if failure == "unavailable":
        assert saved["jira_notification"] == "unconfirmed"
        assert saved["jira_comment_id"] is None
    else:
        assert saved["jira_comment_id"]
    [(tool, args)] = writes
    assert tool == "jira_add_comment" and args["issue_key"] == key
    assert memory_calls == ["task_update", "task_update"]
    expected = "complete comment history" if failure == "history" else "runtime error"
    assert expected in args["comment"]
    assert "raw upstream error details" not in args["comment"]

    assert actions.dispatch({"action": "triage-planned", "control_key": key})["reason"] == "inactive_task"
    assert len(writes) == 1


def test_stock_mcp_rejects_comment_history_at_its_limit():
    control = {"key": "RHCLOUD-101", "comments": [{"id": str(index)} for index in range(1, 100)]}

    def call(tool, args):
        assert tool == "jira_get_issue"
        assert args == {"issue_key": control["key"], "fields": "*all", "comment_limit": 100}
        return control

    assert coordinator.get_issue_with_history(control["key"], "*all", call) == control
    control["comments"].append({"id": "100"})
    with pytest.raises(RuntimeError, match="Jira MCP returned its limit of 100 comments"):
        coordinator.get_issue_with_history(control["key"], "*all", call)


def test_truncated_control_comments_fail_closed():
    control = issue("RHCLOUD-101", labels=["dev-bot-coordinator"])
    control["fields"]["comment"] = {"total": 101, "comments": [{"id": "1", "body": "COORDINATOR: /coord status"}]}
    with pytest.raises(RuntimeError, match="only 1 of 101 comments"):
        coordinator.comments(control)


def test_coordinator_comment_appends_dynamic_next_steps_footer(jira_store):
    _, writes = jira_store
    result = actions.comment_control(
        {
            "control_key": "RHCLOUD-101",
            "action_id": "status-1",
            "body": "Phase 1 has two runnable tickets.",
            "next_steps": [
                "Confirm the insights-rbac repo choice.",
                "Add the missing assignee before handoff.",
            ],
        },
        CONFIG,
    )
    comment = next(args["comment"] for name, args in writes if name == "jira_add_comment")
    assert result["commented"] is True
    assert "### Possible next steps" in comment
    assert "- Confirm the insights-rbac repo choice." in comment
    assert "- Add the missing assignee before handoff." in comment
    action_help = comment.split("**Commands**", 1)[1]
    assert "`" not in action_help
    assert "- /coord plan —" in action_help
    assert "- /coord placement status —" in action_help
    assert "- /coord plan approve all or /coord plan approve D1,D2 —" in action_help
    assert "- /coord status —" in action_help
    assert "- /coord steps —" in action_help
    assert "**Jira · Agent settings**" in action_help
    assert "Add implementation:" not in action_help
    assert "review: <agent" not in action_help
    assert "- /coord complete —" in action_help
    assert "- /review-bot verify —" in action_help.split("**GitHub · Review bot**", 1)[1]


def test_resolver_step_settings_persist_per_control(jira_store):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"].append({
        "id": "501", "author": {"account_id": "reviewer"},
        "body": "/coord steps team console_access resolve answers confirm-all, resolve after-triage true, resolve comment-limit 12 50 6 3 70",
    })
    result = actions.step_settings({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert result["resolve_settings"] == {
        "resolve-answers": "confirm-all", "resolve-after-triage": "true",
        "resolve-on-unblock": "true", "resolve-on-comments": "false",
        "resolve-comment-limit": "12 50 6 3 70",
    }
    assert "Resolve comment limits" in writes[-1][1]["comment"]
    from coordinator_agent_routes import effective_resolve_settings
    assert effective_resolve_settings(control) == result["resolve_settings"]
    control["fields"]["comment"]["comments"].append({
        "id": "502", "author": {"account_id": "reviewer"},
        "body": "/coord steps team console_access resolve comment-limit 12 51 6 3 70",
    })
    rejected = actions.step_settings({"control_key": control["key"], "request_comment_id": "502"}, CONFIG)
    assert rejected["resolve_settings"] == result["resolve_settings"]
    assert "Choose a valid resolve setting" in writes[-1][1]["comment"]


def test_coord_steps_persists_multiple_settings_per_control_ticket(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    control = store["RHCLOUD-101"]
    other = store["RHCLOUD-199"] = issue("RHCLOUD-199", labels=[CONFIG[0]])
    author = {"account_id": "reviewer"}

    def steps(issue, ident, body):
        issue["fields"].setdefault("comment", {"comments": []})["comments"].append({
            "id": ident, "body": body, "author": author,
        })
        return actions.dispatch({"action": "steps", "control_key": issue["key"], "request_comment_id": ident})

    initial = steps(control, "501", "/coord steps")
    assert initial["settings"] == {"triage-mode": "false", "triage": "built-in", "review": "review", "verify": "review-bot"}
    initial_comment = writes[-1][1]["comment"]
    assert "| Step | Team | Current setting | Available settings | Trigger |" in initial_comment
    assert "| Triage | Console - Access | false | false, only-unclear, always |" in initial_comment
    assert "| Triage agent | Console - Access | built-in (coordinator) | built-in, fullsend |" in initial_comment
    assert "| Review | Console - Access | review (rbac-config-review) | review, fullsend, both |" in initial_comment
    assert "/review-bot verify on the PR" in initial_comment
    for team in ("Console - Framework", "Console - Kessel"):
        assert f"| Triage agent | {team} | — | built-in | /coord triage |" in initial_comment
        assert f"| Review | {team} | — | — | — |" in initial_comment
        assert f"| Verify | {team} | — | — | — |" in initial_comment

    changed = steps(control, "502", "/coord steps team console_access triage only-unclear, triage-agent fullsend, review both")
    assert changed["settings"] == {"triage-mode": "only-unclear", "triage": "fullsend", "review": "both", "verify": "review-bot"}
    saved = writes[-1][1]["comment"]
    assert 'Coordinator step settings: {"review": "both", "triage": "fullsend", "triage-mode": "only-unclear"}' in saved
    assert "- /coord steps team console_access triage only-unclear, triage-agent fullsend\n" in saved
    assert "Settings are saved on RHCLOUD-101 for Console - Access (console_access)." in saved
    assert "/fs-review" in saved and "dev-bot-review" in saved

    # Settings belong to the verified Coordinator receipt, not quoted Jira text.
    control["fields"]["comment"]["comments"].append({"id": "503", "body": saved.replace("both", "review").replace("reply-502", "reply-503"), "author": author})
    snapshot = steps(control, "504", "/coord steps")
    assert snapshot["settings"] == changed["settings"]
    assert steps(other, "505", "/coord steps")["settings"] == initial["settings"]

    # Earlier or retried commands cannot win over a newer update to the same step.
    after = steps(control, "508", "/coord steps team console_access review fullsend")
    earlier = steps(control, "507", "/coord steps team console_access review review")
    assert after["settings"] == earlier["settings"] == {**changed["settings"], "review": "fullsend"}


@pytest.mark.parametrize(("command", "error"), [
    (
        "/coord steps triage fullsend, review both",
        "Specify the Team key console_access",
    ),
    (
        "/coord steps team console_framework triage fullsend, review both",
        "This control ticket stores settings for Console - Access (console_access).",
    ),
    (
        "/coord steps team console_access triage fullsend,review",
        "Choose a value for Review. Available settings are review.",
    ),
    (
        "/coord steps team console_access triage fullsend, review both",
        "both is unavailable for review",
    ),
])
def test_coord_steps_rejects_invalid_updates_without_saving_partial_changes(jira_store, monkeypatch, command, error):
    store, writes = jira_store
    catalog = actions.bot_registry()
    catalog["agents"].pop("fullsend-review")
    catalog["agents"]["framework-review"] = {
        "role": "reviewer", "teams": ["console_framework"],
        "trigger": {"github": {"labels": ["framework-review"], "comment": "/framework review"}},
    }
    monkeypatch.setattr(actions, "bot_registry", lambda: catalog)
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"].append({
        "id": "501", "body": command, "author": {"account_id": "reviewer"},
    })
    request = {"control_key": control["key"], "request_comment_id": "501"}
    result = actions.step_settings(request, CONFIG)
    assert result["settings"] == {"triage-mode": "false", "triage": "built-in", "review": "review", "verify": "review-bot"}
    assert result["available_settings"]["review"] == ["review"]
    assert error in writes[-1][1]["comment"]
    assert (
        "| Review | Console - Framework | — | framework-review | "
        "GitHub labels `framework-review` · GitHub comment /framework review |"
    ) in writes[-1][1]["comment"]
    assert "Coordinator step settings:" not in writes[-1][1]["comment"]
    assert actions.step_settings(request, CONFIG)["commented"] is False
    assert len(writes) == 1


def test_step_settings_route_triage_and_review_without_plan_approval(jira_store, monkeypatch):
    store, writes = jira_store
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["labels"].append("repo:insights-rbac")
    child["fields"]["labels"].append("repo:insights-rbac")
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    entries = control["fields"]["comment"]["comments"]
    entries.append({
        "id": "501", "body": "/coord steps team console_access triage fullsend, review both", "author": {"account_id": "reviewer"},
    })
    actions.step_settings({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert [name for name, _ in writes] == ["jira_add_comment"]

    entries.append({"id": "502", "body": "/coord triage RHCLOUD-102", "author": {"account_id": "reviewer"}})
    triaged = actions.triage_tickets({"control_key": control["key"], "request_comment_id": "502"}, CONFIG)
    assert triaged["agent"] == "fullsend-triage"
    assert triaged["queued"] == [{"key": child["key"], "triggered": True}]

    child["fields"]["status"] = {"name": "Code Review"}
    pr_labels = []
    requests = []
    def gh(args):
        if args[:2] == ["pr", "list"]:
            return json.dumps([{"number": 9, "title": "[RHCLOUD-102] Test", "labels": pr_labels}])
        if args[0] == "api":
            return json.dumps([requests])
        if args[:2] == ["pr", "edit"]:
            pr_labels.extend({"name": label} for label in args[-1].split(","))
            return ""
        if args[:2] == ["pr", "view"]:
            return json.dumps({"labels": pr_labels})
        assert args[:2] == ["pr", "comment"]
        requests.append({"body": args[-1]})
        return ""
    monkeypatch.setattr(actions, "run_gh", gh)
    result = actions.label_review_prs({"control_key": control["key"], "ticket_key": child["key"]}, CONFIG)
    assert result["review_failures"] == []
    assert {"name": "dev-bot-review"} in pr_labels
    assert requests == [{"body": "/fs-review"}]


@pytest.mark.parametrize(("mode", "agent", "expected"), [
    ("false", "fullsend", []),
    ("only-unclear", "built-in", ["RHCLOUD-102", "RHCLOUD-104"]),
    ("only-unclear", "fullsend", ["RHCLOUD-102", "RHCLOUD-104"]),
    ("always", "built-in", ["RHCLOUD-102", "RHCLOUD-103", "RHCLOUD-104"]),
])
def test_automatic_triage_follows_the_ticket_mode_and_agent(jira_store, monkeypatch, mode, agent, expected):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control = store["RHCLOUD-101"]
    control["fields"]["labels"] = [CONFIG[0], "repo:insights-rbac", "dev-bot-coordinator:needs-plan"]
    history = control["fields"]["comment"]["comments"] = [
        {"id": "498", "body": "/coord plan", "author": {"account_id": "reviewer"}},
    ]
    for number in range(102, 106):
        key = f"RHCLOUD-{number}"
        store[key] = issue(key, labels=["repo:insights-rbac"], status="Closed" if number == 105 else "New")
    store["RHCLOUD-104"]["fields"]["labels"].append("dev-bot-needs-info")
    children = [store[f"RHCLOUD-{number}"] for number in range(102, 106)]
    add_planner_comment(control, children, {item["key"]: {"repository": "insights-rbac"} for item in children},
                        tickets=[{"id": "RHCLOUD-102", "criterion_ids": ["AC-1"]}])
    PLANNER_STATES[control["key"]]["plan"]["questions"] = [
        {"id": "Q-1", "criterion_id": "AC-1", "question": "What is the expected behavior?"},
        {"id": "Q-2", "ticket_ids": ["RHCLOUD-105"], "question": "Is more work needed?"},
    ]
    history.append({
        "id": "501", "author": {"account_id": "reviewer"},
        "body": f"/coord steps team console_access triage {mode}, triage-agent {agent}",
    })
    actions.step_settings({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    writes.clear()
    request = {"control_key": control["key"], "action": "triage-planned"}
    result = actions.dispatch(request)
    if mode == "false":
        assert result["status"] == "skipped"
        assert writes == []
        return
    assert result["status"] == "ready"
    if agent == "fullsend":
        assert result["agent"] == "fullsend-triage"
        assert [item["key"] for item in result["queued"] if item["triggered"]] == expected
        writes.clear()
        assert not any(item["triggered"] for item in actions.dispatch(request)["queued"])
    else:
        assert result["agent"] == "coordinator"
        assert [item["key"] for item in result["tickets"]] == expected
    assert writes == []
    actions.comment_control({
        "control_key": control["key"], "action_id": result["action_id"],
        "comment_type": "Ticket triage", "body": "Triage summary.", "next_steps": ["Check the open questions."],
    }, CONFIG)
    assert actions.dispatch(request)["reason"] == "triage_already_reported"
    history.append({"id": "999", "body": "/coord plan", "author": {"account_id": "reviewer"}})
    assert actions.dispatch(request)["reason"] == "no_current_plan"


def test_coord_status_posts_steps_current_phases_and_ticket_lists(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control = store["RHCLOUD-101"]
    status_request = {"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord status"}
    control["fields"]["comment"]["comments"] = [status_request]
    fixture = [
        ("102", "phase:02", "In Progress", []),
        ("103", "phase:02", "Code Review", []),
        ("104", "phase:01", "Release Pending", []),
        ("105", "phase:02", "Release Pending", []),
        ("106", "phase:03", "New", [coordinator.NEEDS_INFO_LABEL]),
    ]
    for number, phase, status, extra in fixture:
        key = f"RHCLOUD-{number}"
        store[key] = issue(key, status=status, labels=[phase, "repo:rbac-config", *extra])

    request = {"action": "status", "control_key": control["key"], "request_comment_id": "501"}
    assert actions.dispatch(request)["commented"]
    [reply] = [args["comment"] for name, args in writes if name == "jira_add_comment"]
    for row in (
        "| Step | Phase | Tickets |",
        "| **Jira ticket placement · Done** | — | — |",
        "| Plan draft | — | — |",
        "| **Triage (partial) · Active** | — | RHCLOUD-106 (New) |",
        "| **Implementation · Done** | phase:01 | RHCLOUD-104 (Release Pending) |",
        "| **Implementation · Active** | phase:02 | RHCLOUD-102 (In Progress) |",
        "| Implementation | phase:03 | RHCLOUD-106 (New) |",
        "| **Review · Done** | phase:01 | RHCLOUD-104 (Release Pending) |",
        "| **Review · Active** | phase:02 | RHCLOUD-103 (Code Review) |",
        "| Release pending | phase:01 (complete) | RHCLOUD-104 (Release Pending) |",
        "| Release pending | phase:02 | RHCLOUD-105 (Release Pending) |",
    ):
        assert row in reply
    assert actions.dispatch(request)["commented"] is False
    assert len(writes) == 1


def test_coord_status_marks_placement_then_draft(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    child["fields"]["labels"] = []
    comments = control["fields"]["comment"]["comments"] = []
    request = {"control_key": control["key"]}
    for comment_id in ("501", "502"):
        comments.append({"id": comment_id, "author": {"account_id": "reviewer"}, "body": "/coord status"})
        assert actions.project_status({**request, "request_comment_id": comment_id}, CONFIG)["commented"]
        if comment_id == "501":
            child["fields"]["labels"] = ["repo:rbac-config"]
    first, second = [args["comment"] for name, args in writes if name == "jira_add_comment"]
    assert "| **Jira ticket placement · Active** | — | RHCLOUD-102 (New) |" in first
    assert "| **Jira ticket placement · Done** | — | — |" in second
    assert "| **Plan draft · Active** | — | — |" in second


def test_coord_status_marks_published_draft_done_before_approval(jira_store):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    history = control["fields"]["comment"]["comments"]
    history.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord status"})
    assert actions.project_status({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)["commented"]
    [reply] = [args["comment"] for name, args in writes if name == "jira_add_comment"]
    assert "| **Plan draft · Done** | — | — |" in reply
    assert "| **Triage (partial) · Done** | — | — |" in reply
    assert "Post /coord plan approve all to apply the current plan." in reply


def test_plan_continue_reports_capacity_and_hands_off_when_a_slot_opens(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    request = approved_handoff(store)
    control_key, ticket_key = request["control_key"], request["ticket_key"]
    control = store[control_key]
    for number in range(200, 204):
        key = f"RHCLOUD-{number}"
        store[key] = issue(key, parent="RHCLOUD-199", labels=["repo:rbac-config", CONFIG[2]])
    command = {"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan continue"}
    history = control["fields"]["comment"]["comments"]
    history.append(command)
    assert coordinator.planner_focus(command) is None
    assert not actions.is_plan_feedback({**command, "body": "Coordinator: /coord plan continue"})
    action = {"action": "continue-plan", "control_key": control_key, "request_comment_id": "501"}

    assert actions.dispatch(action)["commented"]
    assert CONFIG[2] not in store[ticket_key]["fields"]["labels"]
    assert "rbac-config has 4 implementation tickets for rbac-config" in writes[-1][1]["comment"]
    assert "| Step | Phase | Tickets |" in writes[-1][1]["comment"]

    store["RHCLOUD-200"]["fields"]["status"]["name"] = "Code Review"
    history.append({**command, "id": "502"})
    action["request_comment_id"] = "502"
    assert actions.dispatch(action)["commented"]
    assert CONFIG[2] in store[ticket_key]["fields"]["labels"]
    assert f"Sent to implementation · {ticket_key}" in writes[-1][1]["comment"]
    count = len(writes)
    assert not actions.dispatch(action)["commented"]
    assert len(writes) == count


def test_draft_scan_keeps_the_planner_comment_until_the_user_asks_for_status(jira_store):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["labels"] = [CONFIG[0], "repo:rbac-config", "dev-bot-coordinator:needs-plan"]
    store["RHCLOUD-102"]["fields"]["labels"] = ["repo:rbac-config"]
    history = control["fields"]["comment"]["comments"]
    planner_comment = history[-1]
    request = {
        "control_key": control["key"], "action_id": "plan-gate-1", "comment_type": "Plan gate",
        "body": "The draft is awaiting approval.", "next_steps": ["Review the plan."],
    }

    events = actions.report_events(request, CONFIG)
    assert events["reason"] == "no_active_approved_plan"
    assert events["notices"] == []
    assert actions.comment_control(request, CONFIG)["reason"] == "no_new_user_comment"
    assert writes == []
    assert history[-1] == planner_comment

    history.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord status"})
    assert actions.project_status({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)["commented"]
    assert actions.comment_control({**request, "action_id": "plan-gate-2"}, CONFIG)["reason"] == "no_new_user_comment"
    assert len(writes) == 1


def test_approved_plan_still_reports_a_new_human_ready_event_once(jira_store):
    store, writes = jira_store
    control, ticket = store["RHCLOUD-101"], store["RHCLOUD-102"]
    ticket["fields"]["labels"] = ["phase:01", "repo:rbac-config", coordinator.HUMAN_READY_LABEL]
    ticket["fields"]["assignee"] = {"accountId": "owner"}
    control["fields"]["comment"]["comments"] = []
    add_planner_comment(control, [ticket], {ticket["key"]: {"repository": "rbac-config", "lane": "human"}})
    request = approved_handoff(store)

    result = actions.report_events(request, CONFIG)
    assert result["notice_count"] == 1
    assert result["notices"][0]["event"] == "human-ready"
    assert result["notices"][0]["commented"] is True
    assert actions.report_events(request, CONFIG)["notices"][0]["commented"] is False
    assert len(writes) == 1


def test_coordinator_comment_requires_footer_suggestions(jira_store):
    _, writes = jira_store
    with pytest.raises(ValueError, match="next_steps"):
        actions.comment_control(
            {"control_key": "RHCLOUD-101", "action_id": "status-2", "body": "Status update."},
            CONFIG,
        )
    assert not any(name == "jira_add_comment" for name, _ in writes)


def test_bot_team_settings_come_from_catalog(monkeypatch):
    monkeypatch.setenv("FABRIC_TEAM_FIELD_ID", "customfield_999999")
    monkeypatch.setenv("BOT_TEAM_FIELD_ID", "customfield_888888")
    team = coordinator.bot_team_config("rbac-project-coordinator")
    assert team == {
        "name": "Console - Access",
        "jira_team_id": TEAM_ID,
        "jira_team_field_id": TEAM_FIELD,
        "jira-project": "RHCLOUD",
        "jira_labels": [],
    }


def test_shared_catalog_resolves_repository_upstreams_and_jira_routes():
    repositories = coordinator.load_project_repos()
    assert repositories["app-interface"]["upstream"] == "https://gitlab.com/example/app-interface.git"
    assert "delegated_implementation" not in repositories["insights-chrome"]
    assert coordinator.delegated_implementations()["insights-chrome"] == {
        "agent": "framework-config",
        "team_id": "ae9633ff-0523-49b5-b99b-16342fc5a327",
        "label": "hcc-ai-bot",
    }


@pytest.mark.parametrize("refs", [[], ["missing"], ["first", "second"]])
def test_coordinator_rejects_missing_or_ambiguous_team_references(monkeypatch, tmp_path, refs):
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(json.dumps({"teams": {}, "agents": {"rbac-project-coordinator": {"teams": refs}}}))
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(catalog))
    with pytest.raises(ValueError, match="team"):
        coordinator.bot_team_config("rbac-project-coordinator")


def test_coordinator_uses_configured_catalog_path(monkeypatch, tmp_path):
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(json.dumps({
        "teams": {"other": {"name": "Other", "jira_team_id": "123", "jira_team_field_id": "customfield_9",
                            "jira-project": "SYNTH", "jira_labels": []}},
        "agents": {"rbac-project-coordinator": {"teams": ["other"]}},
    }))
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(catalog))
    assert coordinator.bot_team_config("rbac-project-coordinator")["jira_team_id"] == "123"
    assert "rbac-project-coordinator" in actions.bot_registry()["agents"]
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    with pytest.raises(ValueError, match="unavailable or invalid"):
        coordinator.bot_team_config("rbac-project-coordinator")


def test_coordinator_uses_its_default_with_multiple_jira_implementation_bots(monkeypatch):
    registry = actions.bot_registry()
    agents = registry["agents"]
    default = agents["rbac-config"]
    agents["access-management-internal-config"] = {
        **default,
        "repositories": [{"name": "backoffice-proxy", "jira": [{"labels": ["repo:backoffice-proxy"]}]}],
    }
    monkeypatch.setattr(actions, "bot_registry", lambda: registry)
    assert actions.implementation_bot() == default
    assert actions.repository_handoff_labels(["insights-rbac"], CONFIG[2]) == [
        CONFIG[2], "repo:insights-rbac",
    ]
    with pytest.raises(ValueError, match="does not handle"):
        actions.repository_handoff_labels(["backoffice-proxy"], CONFIG[2])


def test_handoff_requires_configured_trigger_and_repository_labels(monkeypatch):
    registry = actions.bot_registry()
    agent = registry["agents"]["rbac-config"]
    agent["trigger"]["jira"]["labels"] = ["new-trigger"]
    monkeypatch.setattr(actions, "bot_registry", lambda: registry)
    monkeypatch.setenv("BOT_LABEL", "dev-bot-coordinator")
    monkeypatch.setenv("BOT_IMPLEMENTATION_LABEL", "outdated-trigger")
    assert actions.require_config()[2] == "new-trigger"
    assert actions.repository_handoff_labels(["insights-rbac"], "new-trigger") == [
        "new-trigger", "repo:insights-rbac",
    ]
    team_repositories = registry["teams"]["console_access"]["repositories"]
    registry["teams"]["console_access"]["repositories"] = [
        repo for repo in team_repositories if repo["name"] != "insights-rbac"
    ]
    with pytest.raises(ValueError, match="Coordinator team does not handle"):
        actions.repository_handoff_labels(["insights-rbac"], "new-trigger")
    registry["teams"]["console_access"]["repositories"] = team_repositories
    agent["repositories"][0]["jira"][0]["labels"] = []
    with pytest.raises(ValueError, match="valid labels"):
        actions.repository_handoff_labels(["insights-rbac"], "new-trigger")


def test_created_ticket_uses_catalog_team_labels(jira_store, monkeypatch):
    store, writes = jira_store
    team = {**coordinator.bot_team_config("rbac-project-coordinator"), "jira_labels": ["team-label"]}
    monkeypatch.setattr(actions, "bot_team_config", lambda _bot: team)
    result = actions.create_from_proposal(
        store["RHCLOUD-101"],
        {"id": "P-1", "summary": "Test", "description": "Test", "phase": "phase:01"},
        "1", "1", CONFIG, siblings=[], parent_issue=store["RHCLOUD-100"],
    )
    assert result["created"] is True
    create = next(args for name, args in writes if name == "jira_create_issue")
    assert create["project_key"] == "RHCLOUD"
    assert "team-label" in json.loads(create["additional_fields"])["labels"]


def test_require_config_uses_catalog_team_without_team_environment(monkeypatch):
    monkeypatch.setenv("BOT_LABEL", "dev-bot-coordinator")
    monkeypatch.setenv("BOT_IMPLEMENTATION_LABEL", "hcc-ai-platform-accessmanagement")
    monkeypatch.delenv("FABRIC_TEAM_FIELD_ID", raising=False)
    monkeypatch.delenv("BOT_TEAM_FIELD_ID", raising=False)
    assert actions.require_config() == CONFIG


def test_require_config_does_not_need_team_environment_values(monkeypatch):
    monkeypatch.setenv("BOT_LABEL", "dev-bot-coordinator")
    monkeypatch.setenv("BOT_IMPLEMENTATION_LABEL", "hcc-ai-platform-accessmanagement")
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("FABRIC_TEAM_FIELD_ID", "customfield_999999")
    monkeypatch.setenv("BOT_TEAM_FIELD_ID", "customfield_888888")
    assert actions.require_config() == CONFIG


def test_require_config_reads_both_triggers_from_catalog(monkeypatch):
    monkeypatch.delenv("BOT_LABEL", raising=False)
    monkeypatch.delenv("BOT_IMPLEMENTATION_LABEL", raising=False)
    assert actions.require_config() == CONFIG


def test_jira_identity_failure_surfaces_cause_without_leaking_secrets(monkeypatch):
    class Forbidden(Exception):
        def __init__(self):
            super().__init__(
                "Client error '403 Forbidden' for url 'https://gateway.example/jira/rest/api/2/myself?token=secret'"
            )
            self.response = types.SimpleNamespace(status_code=403)

    class Client:
        def get(self, _target):
            raise Forbidden()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    transport = types.ModuleType("bot.sandbox_transport")
    transport.mcp_headers = lambda *_args, **_kwargs: {
        "authorization": "Bearer secret-token"
    }
    transport.no_redirect_client = lambda **_kwargs: Client()
    bot_package = types.ModuleType("bot")
    bot_package.sandbox_transport = transport
    monkeypatch.setitem(sys.modules, "bot", bot_package)
    monkeypatch.setitem(sys.modules, "bot.sandbox_transport", transport)
    coordinator.authenticated_jira_bot_id.cache_clear()
    try:
        with pytest.raises(RuntimeError) as raised:
            coordinator.authenticated_jira_bot_id("https://gateway.example/jira/mcp")
        message = str(raised.value)
        assert message.startswith("Could not verify the coordinator Jira account")
        assert "Forbidden" in message and "HTTP 403" in message
        assert "secret" not in message
        assert "gateway.example" not in message
        assert isinstance(raised.value.__cause__, Forbidden)
    finally:
        coordinator.authenticated_jira_bot_id.cache_clear()


@pytest.mark.parametrize("verb", ["approve", "status", "check"])
def test_placement_confirms_every_child_without_control_team_or_repo(jira_store, bot_memory, monkeypatch, verb):
    store, writes = jira_store
    manual = verb != "approve"
    catalog_header = "| Agent | Team | Role | Trigger | Repositories |"
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, access = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD)
    control["fields"]["labels"] = [CONFIG[0]]
    access["fields"].pop(TEAM_FIELD)
    access["fields"]["summary"] = "Add ARCHITECTURE.md with pipeline diagram to rbac-config"
    access["fields"]["description"] = "Document the pipeline from rbac-config through app-interface to insights-rbac."
    route = coordinator.delegated_implementations()["insights-chrome"]
    labels = ["track-progress"]
    framework = issue(
        "RHCLOUD-103", team=route["team_id"], labels=labels,
        summary="Document the menu",
    )
    store[framework["key"]] = framework
    store["RHCLOUD-100"]["fields"]["labels"] = ["repo:rbac-config"]
    finished = issue("RHCLOUD-104", status="Closed", labels=[CONFIG[0]])
    store[finished["key"]] = finished
    closed = issue("RHCLOUD-106", team="ux", status="Closed", labels=[])
    human = issue("RHCLOUD-107", team="", labels=[coordinator.HUMAN_ONLY_LABEL])
    store[closed["key"]] = closed
    items = control["fields"]["comment"]["comments"]
    items[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    assert actions.placement.read(control["key"], "RHCLOUD-100") is None
    request = {"control_key": control["key"], "plan_comment_id": "500"}
    monkeypatch.setattr(actions.placement, "review_context", lambda *_args: "/tmp/placement-review.json")
    review = actions.placement.run(actions, request, CONFIG)
    assert review["status"] == "placement_review_required"
    request.update(repository_review_id=review["repository_review_id"], repository_review={
        access["key"]: {
            "repositories": ["rbac-config"], "basis": "ticket",
            "evidence": "The title asks for the diagram in rbac-config. The other repositories are pipeline context.",
        },
        framework["key"]: {
            "repositories": ["insights-chrome"], "basis": "repository",
            "evidence": "README.md describes how Insights Chrome renders the console menu.",
        },
    })
    assert actions.placement.run(actions, request, CONFIG)["status"] == "waiting_for_placement"
    assert "Repository review · README.md describes" in items[-1]["body"]
    assert "Current Jira Team | Current repository | Proposed Jira Team" in items[-1]["body"]
    assert (
        "| 1 | RHCLOUD-102 | — | — | Console - Access | rbac-config | Proposed change |"
        in items[-1]["body"]
    )
    assert (
        "| 2 | RHCLOUD-103 | Console - Framework | — | Console - Framework | insights-chrome | Proposed change |"
        in items[-1]["body"]
    )
    assert items[-1]["body"].splitlines()[-1] == "Coordinator action: placement-proposal-500"
    assert all(key not in items[-1]["body"] for key in ("RHCLOUD-104", "RHCLOUD-106", "RHCLOUD-107"))
    initial = actions.placement.read(control["key"], "RHCLOUD-100")
    assert initial["revision"] == 1
    assert set(initial["data"]["rows"]) == {access["key"], framework["key"]}
    assert "/coord placement approve" in items[-1]["body"]
    assert "/coord placement status" in items[-1]["body"]
    assert catalog_header not in items[-1]["body"]
    assert [name for name, _ in writes] == ["jira_add_comment"]

    def command(command_id, body):
        items.append({"id": command_id, "author": {"account_id": "reviewer"}, "body": body})
        return actions.placement.run(actions, {**request, "request_comment_id": command_id}, CONFIG)

    items.extend([
        {"id": "1000", "author": {"account_id": "reviewer"}, "body": "/coord placement status"},
        {"id": "1001", "author": {"account_id": "reviewer"}, "body": "/coord placement status\nThanks."},
    ])
    older = actions.placement.run(actions, {**request, "request_comment_id": "1000"}, CONFIG)
    assert older["status"] == "placement_superseded"
    assert items[-1]["body"].splitlines()[-1] == "Coordinator action: placement-result-500-1000"
    assert not any(name == "jira_update_issue" for name, _ in writes)

    if manual:
        assert command("1100", f"/coord placement {verb}")["tickets"] == ["RHCLOUD-102", "RHCLOUD-103"]
        comment = items[-1]["body"]
        status_header = "| Ticket | Jira Team | Repository | Placement status |"
        assert comment.index("### Possible next steps") < comment.index(status_header)
        assert "| RHCLOUD-103 | Console - Framework | — | Add one configured short" in comment
        assert "- RHCLOUD-103:" not in comment
        assert catalog_header not in comment
        assert "### Commands" not in comment
        assert not any(name == "jira_update_issue" for name, _ in writes)
        # A proposal written by the earlier version must not overwrite ownership.
        mismatched = initial["data"]
        mismatched["rows"][framework["key"]] = {"team": TEAM_ID, "repos": ["rbac-config"]}
        actions.placement.save(control, mismatched, initial)
        assert command("1101", "/coord placement approve")["tickets"] == [framework["key"]]
        assert items[-1]["body"].splitlines()[-1] == "Coordinator action: placement-result-500-1101"
        assert not any(name == "jira_update_issue" for name, _ in writes)
        access["fields"][TEAM_FIELD] = TEAM_ID
        access["fields"]["labels"].append("repo:rbac-config")
        framework["fields"]["labels"].append("repo:rbac-config")
        assert command("1102", f"/coord placement {verb}")["status"] == "placement_accepted"
        assert "Repository is not supported by the selected Team" in items[-1]["body"]
        framework["fields"]["labels"].remove("repo:rbac-config")
        framework["fields"]["labels"].append("repo:insights-chrome")
        command_id = "1103"
    else:
        command_id = "1100"
    assert command(command_id, f"/coord placement {verb}\nThanks.")["status"] == "placement_accepted"
    assert catalog_header not in items[-1]["body"]
    if manual:
        comment = items[-1]["body"]
        assert comment.index("### Possible next steps") < comment.index("| Ticket | Jira Team | Repository | Placement status |")
        assert "| RHCLOUD-103 | Console - Framework | insights-chrome | Verified |" in comment
    assert items[-1]["body"].splitlines()[-1] == f"Coordinator action: placement-ready-500-{command_id}"
    assert coordinator.team_id(framework, TEAM_FIELD) == route["team_id"]
    assert coordinator.team_id(access, TEAM_FIELD) == TEAM_ID
    assert set(framework["fields"]["labels"]) == {"repo:insights-chrome", "track-progress"}
    assert control["fields"]["labels"] == [CONFIG[0]]
    if not manual:
        framework_update = next(
            payload for name, payload in writes
            if name == "jira_update_issue" and payload["issue_key"] == framework["key"]
        )
        assert json.loads(framework_update["fields"]) == {"labels": ["repo:insights-chrome", "track-progress"]}
    assert actions.placement.require_accepted(
        control, "500", [access, framework, closed, human], TEAM_FIELD,
        actions.placement.catalog_pairs(actions.bot_registry(), actions.load_project_repos(), TEAM_FIELD, "RHCLOUD"),
    )["command"] == command_id
    assert actions.placement.read(control["key"], "RHCLOUD-100")["revision"] == (4 if manual else 2)
    assert not {closed["key"], human["key"]}.intersection(args.get("issue_key") for _, args in writes)
    write_count = len(writes)
    assert actions.placement.run(
        actions, {**request, "request_comment_id": command_id}, CONFIG,
    )["status"] == "placement_already_handled"
    assert len(writes) == write_count




@pytest.mark.parametrize(("status", "assignee"), [
    ("Closed", None),
    ("Release Pending", None),
    ("Code Review", None),
    ("In Progress", {"accountId": "implementer"}),
])
def test_placement_approval_skips_a_ticket_that_left_scope(jira_store, bot_memory, monkeypatch, status, assignee):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD, None)
    control["fields"]["labels"] = [CONFIG[0]]
    store["RHCLOUD-100"]["fields"]["labels"] = ["repo:rbac-config"]
    child["fields"]["labels"] = []
    child["fields"].pop(TEAM_FIELD)
    history = control["fields"]["comment"]["comments"]
    history[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    request = {"control_key": control["key"], "plan_comment_id": "500"}
    assert actions.placement.run(actions, request, CONFIG)["status"] == "waiting_for_placement"

    child["fields"].update(status={"name": status}, assignee=assignee)
    history.append({"id": "505", "author": {"account_id": "reviewer"}, "body": "/coord placement approve"})
    result = actions.placement.run(actions, {**request, "request_comment_id": "505"}, CONFIG)

    assert result["status"] == "placement_accepted"
    assert "no open child tickets" in history[-1]["body"]
    assert child["key"] not in history[-1]["body"]
    assert all(tool == "jira_add_comment" for tool, _ in writes)


def test_already_assigned_children_continue_planning_without_approval(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    child["fields"]["labels"] = ["repo:rbac-config"]
    comments = control["fields"]["comment"]["comments"]
    comments[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    request = {"control_key": control["key"], "plan_comment_id": "500"}
    saved = {}
    monkeypatch.setattr(actions.placement, "read", lambda *_args: saved or None)
    monkeypatch.setattr(actions.placement, "save", lambda _control, data, _previous: saved.update(data=data))

    result = actions.placement.run(actions, request, CONFIG)

    assert result["status"] == "placement_accepted"
    assert [name for name, _ in writes] == ["jira_add_comment"]
    assert "| RHCLOUD-102 | Console - Access | rbac-config |" in comments[-1]["body"]
    assert comments[-1]["body"].splitlines()[-1] == "Coordinator action: placement-ready-500-500"
    pairs = actions.placement.catalog_pairs(
        actions.bot_registry(), actions.load_project_repos(), TEAM_FIELD, "RHCLOUD",
    )
    assert actions.placement.require_accepted(control, "500", [child], TEAM_FIELD, pairs) == saved["data"]
    child["fields"]["status"] = {"name": "Release Pending"}
    assert actions.placement.require_accepted(control, "500", [child], TEAM_FIELD, pairs) == saved["data"]
    assert actions.placement.run(actions, request, CONFIG)["status"] == "placement_already_handled"
    assert len(writes) == 1


@pytest.mark.parametrize("remaining_label", [
    "repo:project-kessel/insights-rbac", "repo:another-owner/insights-rbac", None,
])
def test_placement_approval_preserves_jira_values_set_since_proposal(jira_store, monkeypatch, remaining_label):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD, None)
    another = issue("RHCLOUD-103", team="", labels=[], summary="Document rbac-config")
    store[another["key"]] = another
    short_label = "repo:insights-rbac"
    labels = child["fields"]["labels"] = [short_label, "track-progress"]
    comments = control["fields"]["comment"]["comments"]
    comments[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    request = {"control_key": control["key"], "plan_comment_id": "500"}
    saved = {}

    def save(_control, data, _previous):
        saved["data"] = data

    monkeypatch.setattr(actions.placement, "read", lambda *_args: saved or None)
    monkeypatch.setattr(actions.placement, "save", save)
    assert actions.placement.run(actions, request, CONFIG)["status"] == "waiting_for_placement"
    assert saved["data"]["rows"][child["key"]]["repos"] == ["insights-rbac"]

    labels.remove(short_label)
    if remaining_label:
        labels.append(remaining_label)
    comments.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord placement approve"})
    approval = {**request, "request_comment_id": "501"}
    result = actions.placement.run(actions, approval, CONFIG)
    updates = [payload for name, payload in writes if name == "jira_update_issue"]
    assert result["status"] == "placement_accepted"
    assert child["key"] in comments[-1]["body"]
    assert [update["issue_key"] for update in updates] == [another["key"]]
    assert set(saved["data"]["rows"]) == {another["key"]}


@pytest.mark.parametrize(("summary", "description", "labels", "hints", "expected"), [
    ("Document the pipeline", "Put the diagram in RBAC-CONFIG.", [], set(), "rbac-config"),
    ("Document the pipeline", {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [
            {"type": "text", "text": "Add a diagram in "},
            {"type": "text", "text": "rbac-", "marks": [{"type": "code"}]},
            {"type": "text", "text": "config"},
        ]},
    ]}, [], set(), "rbac-config"),
    ("Document the pipeline", {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{
            "type": "text", "text": "Add a diagram to this repository",
            "marks": [{"type": "link", "attrs": {"href": "https://github.com/project-kessel/rbac-config"}}],
        }]},
    ]}, [], set(), "rbac-config"),
    ("Document the pipeline", "Add a diagram.", [], {"insights-rbac"}, "insights-rbac"),
])
def test_placement_uses_child_repository_evidence(summary, description, labels, hints, expected):
    child = issue("RHCLOUD-102", team="", summary=summary, description=description, labels=labels)
    pairs = {(TEAM_ID, repo): "Console - Access" for repo in ("rbac-config", "insights-rbac")}
    pairs[("framework-team", "insights-chrome")] = "Console - Framework"
    before = actions.placement.assignments([child], TEAM_FIELD)
    rows, evidence, _, _ = actions.placement.proposals([child], before, hints, pairs)
    assert rows == {child["key"]: {"team": TEAM_ID, "repos": [expected]}}
    assert f"repo:{expected}" in evidence[child["key"]]


@pytest.mark.parametrize(("team", "labels"), [
    ("", ["repo:insights-rbac"]),
    ("", ["repo:project-kessel/insights-rbac"]),
    ("", ["team:console-access"]),
    (TEAM_ID, ["repo:rbac-config", "repo:insights-rbac"]),
])
def test_placement_preserves_existing_labels(team, labels):
    child = issue("RHCLOUD-102", team=team, labels=labels, summary="Document rbac-config")
    pairs = {(TEAM_ID, "rbac-config"): "Console - Access"}
    before = actions.placement.assignments([child], TEAM_FIELD)
    approved = {"team": TEAM_ID, "repos": ["rbac-config"]}

    assert actions.placement.proposals([child], before, {"rbac-config"}, pairs)[0] == before
    assert not actions.placement.matches_placement_approval(
        child, before[child["key"]], before[child["key"]], approved,
    )


@pytest.mark.parametrize(("summary", "description", "hints", "expected"), [
    ("Document chrome-service-backend", "Explain its API", set(), "chrome-service-backend"),
    ("Report an insights-rbac problem", "Request served by chrome-service-backend", set(), "chrome-service-backend"),
    ("Document the menu", "", {"chrome-service-backend"}, "chrome-service-backend"),
])
def test_placement_selects_a_missing_repo_within_the_assigned_team(summary, description, hints, expected):
    child = issue("RHCLOUD-102", team="framework-team", summary=summary, description=description, labels=[])
    pairs = {
        (TEAM_ID, "insights-rbac"): "Console - Access",
        ("framework-team", "insights-chrome"): "Console - Framework",
        ("framework-team", "chrome-service-backend"): "Console - Framework",
    }
    before = actions.placement.assignments([child], TEAM_FIELD)
    proposed = actions.placement.proposals([child], before, hints, pairs)[0][child["key"]]

    assert proposed == {"team": "framework-team", "repos": [expected]}
    assert actions.placement.matches_placement_approval(child, before[child["key"]], before[child["key"]], proposed)
    assert not actions.placement.matches_placement_approval(
        child, before[child["key"]], before[child["key"]], {"team": TEAM_ID, "repos": ["insights-rbac"]},
    )


def test_repository_review_passes_a_split_to_planning_and_keeps_unknown_work_unplaced(jira_store, monkeypatch):
    store, writes = jira_store
    placement = actions.placement
    monkeypatch.setattr(placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, parent = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["labels"] = [CONFIG[0]]
    store["RHCLOUD-100"]["fields"]["labels"] = []
    parent["fields"].update(summary="Document event flow", description="Document policy and configuration", labels=[])
    unknown = issue("RHCLOUD-103", labels=[], summary="Investigate the gap", description="")
    store[unknown["key"]] = unknown
    history = control["fields"]["comment"]["comments"]
    history[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    saved = {}
    monkeypatch.setattr(placement, "read", lambda *_args: saved or None)
    monkeypatch.setattr(placement, "save", lambda _control, data, _previous: saved.update(data=data))
    monkeypatch.setattr(placement, "review_context", lambda *_args: "/tmp/placement-review.json")

    request = {"control_key": control["key"], "plan_comment_id": "500"}
    pending = placement.run(actions, request, CONFIG)
    assert pending["status"] == "placement_review_required"
    result = placement.run(actions, {
        **request, "repository_review_id": pending["repository_review_id"], "repository_review": {
            parent["key"]: {"repositories": ["insights-rbac", "rbac-config"], "basis": "repository",
                            "evidence": "Both README.md files identify separate changes."},
            unknown["key"]: {"repositories": [], "basis": "unknown",
                             "evidence": "The ticket does not identify a component or behavior."},
        },
    }, CONFIG)

    assert result["status"] == "placement_accepted"
    assert parent["fields"]["labels"] == unknown["fields"]["labels"] == []
    assert [name for name, _ in writes] == ["jira_add_comment"]
    assert "Recommend split in Planner | Repository review · Both README.md" in history[-1]["body"]
    assert "Don't know · The ticket does not identify" in history[-1]["body"]
    assert saved["data"]["rows"] == {}
    assert saved["data"]["split_recommendations"][parent["key"]]["repositories"] == ["insights-rbac", "rbac-config"]


def test_placement_leaves_the_repo_unset_for_a_team_without_configured_repos():
    child = issue("RHCLOUD-102", team="framework-team", summary="Document insights-rbac", labels=[])
    pairs = {(TEAM_ID, "insights-rbac"): "Console - Access"}
    before = actions.placement.assignments([child], TEAM_FIELD)

    assert actions.placement.proposals([child], before, set(), pairs)[0] == before


def test_placement_approval_applies_only_untouched_proposals_after_manual_placement(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, partial = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD, None)
    partial["fields"]["labels"] = []
    blank = issue("RHCLOUD-103", team="", labels=[], summary="Document rbac-config")
    store[blank["key"]] = blank
    history = control["fields"]["comment"]["comments"]
    history[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    request = {"control_key": control["key"], "plan_comment_id": "500"}
    saved = {}
    monkeypatch.setattr(actions.placement, "read", lambda *_args: saved or None)
    monkeypatch.setattr(actions.placement, "save", lambda _control, data, _previous: saved.update(data=data))
    assert actions.placement.run(actions, request, CONFIG)["status"] == "waiting_for_placement"

    partial["fields"]["labels"].append("repo:rbac-config")
    history.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord placement approve"})
    assert actions.placement.run(
        actions, {**request, "request_comment_id": "501"}, CONFIG,
    )["status"] == "placement_accepted"
    assert [args["issue_key"] for tool, args in writes if tool == "jira_update_issue"] == [blank["key"]]


def test_placement_uses_only_the_selected_control_team(jira_store, bot_memory, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, same_team = store["RHCLOUD-101"], store["RHCLOUD-102"]
    same_team["fields"]["labels"] = ["repo:rbac-config"]
    framework = coordinator.delegated_implementations()["insights-chrome"]["team_id"]
    other = issue("RHCLOUD-103", team=framework, labels=[])
    unowned = issue("RHCLOUD-104", team="", labels=[])
    store.update({item["key"]: item for item in [other, unowned]})
    history = control["fields"]["comment"]["comments"]
    history[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    result = actions.placement.run(
        actions, {"control_key": control["key"], "plan_comment_id": "500"}, CONFIG,
    )

    assert result["status"] == "placement_accepted"
    assert set(actions.placement.read(control["key"], "RHCLOUD-100")["data"]["rows"]) == {same_team["key"]}
    assert other["key"] not in history[-1]["body"]
    assert unowned["key"] not in history[-1]["body"]
    assert [name for name, _ in writes] == ["jira_add_comment"]


@pytest.mark.parametrize("change", ["completed_progress", "open_title", "open_label", "completed_label", "unverified_baseline", "legacy_baseline"])
def test_plan_continue_checks_remaining_work_against_approved_snapshot(jira_store, bot_memory, monkeypatch, change):
    store, writes = jira_store
    monkeypatch.setattr("planner_memory_tools.persist_approved_snapshot", persist_approved_snapshot)
    monkeypatch.setattr(actions, "require_active_task", require_active_task)
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    control, first = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD, None)
    control["fields"]["labels"] = [CONFIG[0], "repo:rbac-config", "dev-bot-coordinator:needs-plan"]
    first["fields"]["labels"] = ["repo:rbac-config"]
    later = [
        issue(key, labels=["repo:rbac-config"], links=[blocked_by(first["key"])])
        for key in ("RHCLOUD-103", "RHCLOUD-104")
    ]
    store.update({item["key"]: item for item in later})
    history = control["fields"]["comment"]["comments"]
    history[:] = []
    add_planner_comment(control, [first, *later], {
        first["key"]: {"phase": "phase:01", "repository": "rbac-config"},
        **{item["key"]: {"phase": "phase:02", "repository": "rbac-config"} for item in later},
    })
    PLANNER_STATES[control["key"]]["validation_manifest"] = {"placement_required": True}
    identity = {"external_key": control["key"], "source_type": "jira"}
    task = bot_memory.memory_call("task_add", {
        **identity, "instance_id": os.environ["BOT_INSTANCE_ID"], "status": "in_progress", "metadata": {},
    })
    history.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all"})
    applied = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert applied["handed_off"] == [first["key"]]
    approved_snapshot = task["metadata"]["approved_plan_snapshot"]
    assert f" {coordinator.ticket_plan_digest(approved_snapshot)}" in history[-1]["body"]

    first["fields"].update(
        status={"name": "Release Pending"}, assignee={"accountId": "implementation-bot"},
        summary="Clarified title after implementation",
    )
    if change == "open_title":
        later[0]["fields"]["summary"] = "New scope for unfinished work"
    if change == "open_label":
        later[0]["fields"]["labels"].append("changed-planning-input")
    if change == "completed_label":
        first["fields"]["labels"].append("changed-planning-input")
    if change == "legacy_baseline":
        task["metadata"] = {"plan_snapshot": approved_snapshot}
    if change == "unverified_baseline":
        task["metadata"]["approved_plan_snapshot"][later[0]["key"]]["priority"] = "Unverified metadata"
    history.append({"id": "502", "author": {"account_id": "reviewer"}, "body": "/coord plan continue"})
    actions.project_status({"control_key": control["key"], "request_comment_id": "502"}, CONFIG, continue_plan=True)

    expected_handoff = change in {"completed_progress", "legacy_baseline"}
    for item in later:
        assert (CONFIG[2] in item["fields"]["labels"]) is expected_handoff
    if expected_handoff:
        assert "Sent to implementation · RHCLOUD-103, RHCLOUD-104" in history[-1]["body"]
    elif change != "open_title":
        assert "no verified coordinator approval" in history[-1]["body"]


def test_placement_proceeds_with_verified_tickets_and_skips_assigned_work(jira_store, bot_memory, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    control, verified = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD, None)
    verified["fields"]["labels"] = ["repo:rbac-config"]
    pending = issue("RHCLOUD-103", team="", labels=["repo:not-configured"])
    assigned = issue("RHCLOUD-104", labels=[], summary="Document rbac-config")
    assigned["fields"]["assignee"] = {"accountId": "implementer"}
    store.update({item["key"]: item for item in [pending, assigned]})
    history = control["fields"]["comment"]["comments"]
    history[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]

    result = actions.placement.run(
        actions, {"control_key": control["key"], "plan_comment_id": "500"}, CONFIG,
    )

    assert result["status"] == "placement_accepted"
    assert set(actions.placement.read(control["key"], "RHCLOUD-100")["data"]["rows"]) == {verified["key"]}
    assert pending["key"] in history[-1]["body"]
    assert assigned["key"] not in history[-1]["body"]
    assert "2 ticket(s) will wait for placement" in history[-1]["body"]
    assert [name for name, _ in writes] == ["jira_add_comment"]


def test_approval_and_continue_keep_work_deferred_after_it_gets_placement(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    control, verified = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD, None)
    verified["fields"]["labels"] = ["repo:rbac-config"]
    pending = issue("RHCLOUD-103", team="", labels=[])
    store[pending["key"]] = pending
    history = control["fields"]["comment"]["comments"]
    history[:] = []
    add_planner_comment(control, [verified], {
        verified["key"]: {"phase": "phase:01", "repository": "rbac-config"},
    })
    state = PLANNER_STATES[control["key"]]
    state["validation_manifest"] = {
        "placement_required": True,
        "placement_teams": {"rbac-config": {TEAM_ID: "Console - Access"}},
        "deferred_placement_keys": [pending["key"]],
    }
    history.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all"})

    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

    assert result["handed_off"] == [verified["key"]]
    assert set(result["plan_snapshot"]) == {verified["key"]}
    pending["fields"][TEAM_FIELD] = {"id": TEAM_ID}
    pending["fields"]["labels"] = ["repo:rbac-config"]
    history.append({"id": "502", "author": {"account_id": "reviewer"}, "body": "/coord plan continue"})
    actions.project_status({"control_key": control["key"], "request_comment_id": "502"}, CONFIG, continue_plan=True)
    assert "No additional implementation tickets are ready to start." in history[-1]["body"]
    assert "Use /coord plan to include the newly placed tickets." in history[-1]["body"]
    assert not any(args.get("issue_key") == pending["key"] for _, args in writes)


def test_placement_tables_show_existing_repository_labels_as_assigned():
    rows = {
        "RHCLOUD-102": {"team": "framework-team", "repos": ["ai-web-clients"]},
        "RHCLOUD-103": {"team": "framework-team", "repos": []},
        "RHCLOUD-104": {"team": "framework-team", "repos": []},
    }
    pairs = {("framework-team", "insights-chrome"): "Console - Framework"}
    placement = actions.placement
    recorded = {"RHCLOUD-103": ["RedHatInsights/insights-chrome"]}
    proposal = placement.proposal_table(rows, rows, pairs, recorded)
    status = placement.assignment_table(rows, pairs, placement.gaps(rows, pairs), repo_labels=recorded)

    for table in (proposal, status):
        assert "ai-web-clients | Repository assigned · Repository is outside the configured catalog |" in table
        assert "RedHatInsights/insights-chrome | Repository assigned · Add one configured short" in table
    unassigned = next(line for line in proposal.splitlines() if "| RHCLOUD-104 |" in line)
    assert unassigned.endswith("| Needs input | — |")


def test_information_tables_handle_empty_lists_and_media_only_descriptions():
    assert actions.ticket_table([]) == "The Epic has no direct work tickets."
    assert actions.render_agent_catalog({"agents": {}}) == "The shared catalog has no agents."
    media = {"type": "doc", "version": 1, "content": [
        {"type": "mediaSingle", "content": [{"type": "media", "attrs": {"id": "file-id"}}]},
    ]}
    rows = actions.ticket_table([
        issue("RHCLOUD-10", summary="Use the screenshot", description=media),
        issue("RHCLOUD-2", description="Fix the default"),
    ]).splitlines()
    assert rows[2].startswith("| RHCLOUD-2 | New |")
    assert rows[3] == "| RHCLOUD-10 | New | Use the screenshot | Not specified |"


def test_large_ticket_table_preserves_rows_and_fits_jira_footer(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"}, "body": "/coord status",
    })
    for number in range(200, 240):
        store[f"RHCLOUD-{number}"] = issue(
            f"RHCLOUD-{number}", description="Implement the change.\nAcceptance criteria:\n" + "Pipe | 📋 " * 500,
        )
    actions.dispatch({"action": "status", "control_key": control["key"], "request_comment_id": "600"})
    body = writes[0][1]["comment"]
    assert len(body.encode("utf-16-le")) // 2 <= 32_767
    assert "more tickets omitted" in body
    assert "… |" in body
    assert "**Ticket dependencies**" in body
    assert "Coordinator action: reply-600" in body


@pytest.mark.parametrize(
    ("failure", "result_text"),
    [
        ("duplicate", "multiple active Coordinator control tickets"),
        ("create", "Bot Memory could not save the proposed placement"),
        ("read", "Bot Memory could not read the saved placement"),
        ("jira", "Jira did not confirm the placement write for RHCLOUD-102"),
        ("update", "Bot Memory could not save the verified placement"),
    ],
)
def test_placement_failures_have_one_jira_receipt(jira_store, bot_memory, monkeypatch, failure, result_text):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    control = store["RHCLOUD-101"]
    control["fields"].pop(TEAM_FIELD, None)
    child = store["RHCLOUD-102"]
    child["fields"]["labels"] = []
    child["fields"].pop(TEAM_FIELD)
    store["RHCLOUD-100"]["fields"]["labels"] = ["repo:rbac-config"]
    items = control["fields"]["comment"]["comments"]
    items[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    request = {"control_key": control["key"], "plan_comment_id": "500"}
    if failure in {"read", "jira", "update"}:
        assert actions.placement.run(actions, request, CONFIG)["status"] == "waiting_for_placement"
        items.append({"id": "601", "author": {"account_id": "reviewer"}, "body": "/coord placement approve"})
        request["request_comment_id"] = "601"
    if failure == "duplicate":
        competing = issue("RHCLOUD-103", labels=[CONFIG[0]])
        store[competing["key"]] = competing

    memory_call = bot_memory.memory_call
    failed_tool = {"create": "task_document_create", "read": "task_document_get", "update": "task_document_update"}.get(failure)

    def memory_tool(tool, args):
        if tool == failed_tool:
            # The real Python MCP client returns None for tool errors.
            return None
        return memory_call(tool, args)

    monkeypatch.setattr(bot_memory, "memory_call", memory_tool)
    jira_call = actions.jira_call

    def jira_tool(tool, args):
        if failure == "jira" and tool == "jira_update_issue":
            return {"success": False}
        return jira_call(tool, args)

    monkeypatch.setattr(actions, "jira_call", jira_tool)
    result = actions.placement.run(actions, request, CONFIG)
    assert result["status"] in {"placement_incomplete", "placement_failed"}
    marker = "placement-result-500-601" if "request_comment_id" in request else "placement-proposal-500"
    assert result_text in items[-1]["body"]
    assert items[-1]["body"].splitlines()[-1] == f"Coordinator action: {marker}"
    assert "placement-ready" not in items[-1]["body"]
    count = len(writes)
    actions.placement.run(actions, request, CONFIG)
    assert len(writes) == count


def test_placement_can_confirm_a_proposal_using_its_saved_revision(jira_store, bot_memory, monkeypatch):
    store, _ = jira_store
    control = store["RHCLOUD-101"]
    row = {"team": TEAM_ID, "repos": ["rbac-config"]}
    proposal = {
        "control": control["key"], "parent": "RHCLOUD-100", "request": "500",
        "command": None, "accepted": False, "before": {"RHCLOUD-102": row}, "rows": {"RHCLOUD-102": row},
    }
    first = actions.placement.save(control, proposal, None)
    accepted = {**proposal, "command": "500", "accepted": True}
    memory_call = bot_memory.memory_call

    def memory_tool(tool, args):
        response = memory_call(tool, args)
        # Lose the acknowledgement after Memory commits the update.
        return None if tool == "task_document_update" else response

    monkeypatch.setattr(bot_memory, "memory_call", memory_tool)
    saved = actions.placement.save(control, accepted, first)
    assert saved["id"] == first["id"]
    assert saved["revision"] == first["revision"] + 1
    assert saved["data"] == accepted


@pytest.mark.parametrize("change", ["none", "unplaced_child", "different_repo"])
def test_planner_repairs_a_premature_automatic_placement_receipt(jira_store, bot_memory, change):
    store, writes = jira_store
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"]["comment"]["comments"] = [
        {"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"},
        {"id": "501", "author": {"account_id": "jira-bot"},
         "body": "Coordinator action: placement-ready-500-500"},
        {"id": "502", "author": {"account_id": "jira-bot"},
         "body": "Coordinator action: placement-result-500-500"},
    ]
    child["fields"]["labels"] = ["repo:rbac-config"]
    row = {"team": TEAM_ID, "repos": ["rbac-config"]}
    draft = {
        "control": control["key"], "parent": "RHCLOUD-100", "request": "500",
        "command": None, "accepted": False, "before": {child["key"]: row}, "rows": {child["key"]: row},
    }
    if change == "unplaced_child":
        unplaced = issue("RHCLOUD-103", team="", labels=[])
        store[unplaced["key"]] = unplaced
        draft["rows"][unplaced["key"]] = {"team": "", "repos": []}
        draft["before"][unplaced["key"]] = {"team": "", "repos": []}
    children = [item for item in store.values() if coordinator.parent_key(item) == "RHCLOUD-100" and item != control]
    actions.placement.save(control, draft, None)
    pairs = {(TEAM_ID, "rbac-config"): "Access", (TEAM_ID, "other-repo"): "Access"}
    if change == "different_repo":
        child["fields"]["labels"] = ["repo:other-repo"]
        with pytest.raises(actions.placement.PlacementConfirmationError, match="missing or changed"):
            actions.placement.require_accepted(control, "500", children, TEAM_FIELD, pairs)
        assert actions.placement.read(control["key"], "RHCLOUD-100")["data"] == draft
    else:
        accepted = {**draft, "command": "500", "accepted": True,
                    "before": {child["key"]: row}, "rows": {child["key"]: row}}
        assert actions.placement.require_accepted(control, "500", children, TEAM_FIELD, pairs) == accepted
        assert actions.placement.require_accepted(control, "500", children, TEAM_FIELD, pairs) == accepted
        assert actions.placement.read(control["key"], "RHCLOUD-100")["revision"] == 2
    assert writes == []
