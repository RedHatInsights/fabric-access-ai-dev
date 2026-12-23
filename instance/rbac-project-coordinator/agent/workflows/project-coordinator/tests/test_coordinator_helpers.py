"""Focused project-gate and Jira-write checks for the coordinator instance."""

from __future__ import annotations

import json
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
import coordinator_agent_routes as agent_routes  # noqa: E402
import coordinator_helpers as coordinator  # noqa: E402

TEAM_FIELD = "customfield_10001"
TEAM_ID = "b3a2bba6-3493-446f-aa14-a58d8b2334b8"
CONFIG = ("dev-bot-coordinator", TEAM_FIELD, "hcc-ai-platform-accessmanagement")
DEFAULT_STEP_SETTINGS = {
    "triage-mode": "false", "triage": "built-in", "review": "review", "verify": "review-bot",
    "resolve-after-triage": "false", "resolve-answers": "auto-factual",
    "resolve-comment-limit": "30 20 10 5 100", "resolve-on-comments": "false",
    "resolve-on-unblock": "true",
}
PLANNER_STATES = {}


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


def test_plan_snapshot_ignores_configured_triage_output_labels_but_keeps_unclarified():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "planning-label-snapshot.json").read_text())
    child = issue(fixture["issue_key"], labels=fixture["labels"])
    snapshot = coordinator.ticket_plan_snapshot(
        [child], TEAM_FIELD, fixture["implementation_label"],
        triage_labels=set(fixture["triage_labels"]),
    )[fixture["issue_key"]]

    for field, expected in fixture["expected"].items():
        assert snapshot[field] == expected


def test_configured_triage_labels_include_catalog_completion_and_route_labels(monkeypatch):
    monkeypatch.setattr(coordinator, "load_bot_catalog", lambda: {"agents": {
        "fullsend-triage": {
            "role": "triage",
            "completion_label": "triaged-done",
            "completion_labels": ["triaged-reviewed"],
            "trigger": {"jira": {"labels": ["fullsend-queued"]}},
            "repositories": [{"jira": [{"labels": ["repo:demo", "fullsend-active"]}]}],
        },
    }})

    assert coordinator.configured_triage_labels() == {
        "triaged", "triaged-done", "triaged-reviewed", "fullsend-queued", "repo:demo", "fullsend-active",
    }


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


def test_parked_ticket_is_retained_but_excluded_from_readiness():
    control = issue("RHCLOUD-101", labels=["dev-bot-coordinator", "repo:rbac-config"])
    parked = issue("RHCLOUD-102", labels=["dev-bot-unclarified"])
    active = issue("RHCLOUD-103", labels=["phase:01", "dev-bot-agent-ready"])

    result = coordinator.evaluate(control, [parked, active], {"rbac-config"}, CONFIG[2])

    assert result["gaps"] == []
    assert result["parked"] == ["RHCLOUD-102"]
    assert {item["key"] for item in result["ready"]} == {"RHCLOUD-103"}


def test_parked_and_external_blocker_assessment_matches_shared_parity_fixture():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "parked-external-blocker.json").read_text())
    team = fixture["team_id"]
    control = issue(
        fixture["control_key"], parent=None, team=team,
        labels=["dev-bot-coordinator", "repo:demo"],
    )

    def work_ticket(raw):
        return issue(
            raw["key"], parent=fixture["parent_key"], team=team, labels=raw["labels"],
            links=[{
                "type": {"name": "Blocks", "inward": "is blocked by"},
                "inwardIssue": {"key": raw["blocker_key"]},
            }],
        )

    parked = work_ticket(fixture["parked_ticket"])
    active = work_ticket(fixture["active_ticket"])
    blocker = issue(
        fixture["external_blocker"]["key"], parent=None, team=team,
        status=fixture["external_blocker"]["status"],
    )
    blocked = coordinator.evaluate(
        control, [parked, active], {"demo"}, "implementation-bot", TEAM_FIELD,
        placement_team_id=team, prerequisite_children=(blocker,),
    )
    assert blocked["parked"] == fixture["expected"]["parked"]
    assert blocked["waiting"] == fixture["expected"]["waiting_while_blocked"]
    assert blocked["ready"] == []

    blocker["fields"]["status"] = {"name": "Done"}
    ready = coordinator.evaluate(
        control, [parked, active], {"demo"}, "implementation-bot", TEAM_FIELD,
        placement_team_id=team, prerequisite_children=(blocker,),
    )
    assert ready["parked"] == fixture["expected"]["parked"]
    assert [item["key"] for item in ready["ready"]] == fixture["expected"]["ready_after_blocker_completes"]


def test_team_scoping_matches_shared_parity_fixture():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "team-scope.json").read_text())
    assert fixture["team_field_id"] == TEAM_FIELD
    for case in fixture["cases"]:
        control = issue(
            fixture["control_key"], parent=fixture["parent_key"],
            labels=["dev-bot-coordinator"],
        )
        control["fields"][TEAM_FIELD] = (
            None if case["control_team"] is None else {"id": case["control_team"]}
        )
        children = []
        for entry in case["children"]:
            child = issue(entry["key"], parent=fixture["parent_key"])
            if entry.get("team_field_missing"):
                del child["fields"][TEAM_FIELD]
            else:
                child["fields"][TEAM_FIELD] = (
                    None if entry["team"] is None else {"id": entry["team"]}
                )
            children.append(child)
        scoped = sorted(
            coordinator.key_of(child)
            for child in coordinator.implementation_children(
                children, control, TEAM_FIELD, "dev-bot-coordinator",
            )
        )
        if case["expected"]["error"]:
            # A child missing the Team field is a hard error in the Rehor preflight
            # (R-D12); the Python coordinator consumes preflight-validated children,
            # so here it simply leaves a Team-less child out of the control Team's scope.
            missing = [e["key"] for e in case["children"] if e.get("team_field_missing")]
            assert all(key not in scoped for key in missing), case["name"]
            continue
        assert scoped == sorted(case["expected"]["in_scope"]), case["name"]
        for key in case["expected"]["other_team"]:
            assert key not in scoped, case["name"]


def test_approved_parking_writes_and_verifies_label_footer_and_memory_record(jira_store, monkeypatch):
    store, _writes = jira_store
    child = store["RHCLOUD-102"]
    records = {}
    writes = []
    monkeypatch.setattr(actions.parking_state, "read", lambda _key: {"records": records})
    monkeypatch.setattr(
        actions.parking_state, "write",
        lambda _key, _parent, _title, value: (writes.append(value), records.update(value)),
    )
    reason = {"type": "external_dependency", "blocker_key": "RHCLOUD-900", "status": "In Progress", "in_epic": False}
    approved_entries = {
        child["key"]: [{
            "plan_version": 4, "type": "decision", "subject": "Q-2",
            "comment_id": "499", "author": "Reviewer", "decision": "Keep the ticket in scope.",
            "impact": "Clarified the ticket scope.", "ref": "plan-v4/Q-2",
        }],
    }

    parked = actions.park_approved_tickets(
        store["RHCLOUD-101"], [child],
        {"plan_version": 4, "parking": [{"ticket_id": child["key"], "reasons": [reason]}]},
        {"id": "501", "author": {"displayName": "Reviewer"}}, CONFIG,
        coordinator_entries_by_ticket=approved_entries,
    )

    assert parked == [child["key"]]
    assert "dev-bot-unclarified" in child["fields"]["labels"]
    assert "plan-v4/park-RHCLOUD-102" in child["fields"]["description"]
    assert "plan-v4/Q-2" in child["fields"]["description"]
    assert "[park-reasons] external_dependency=RHCLOUD-900(In Progress|outside)" in child["fields"]["description"]
    assert records[child["key"]]["reasons"] == [reason]
    assert records[child["key"]]["source_comment_id"] == "501"
    assert len(writes) == 1
    ticket_updates = [
        args for name, args in _writes
        if name == "jira_update_issue" and args["issue_key"] == child["key"]
    ]
    assert len(ticket_updates) == 1
    assert {entry["ref"] for entry in approved_entries[child["key"]]} == {
        "plan-v4/Q-2", "plan-v4/park-RHCLOUD-102",
    }


def test_approved_decisions_are_attached_to_new_proposal_tickets():
    entries = actions.approved_coordinator_entries({
        "plan_version": 3,
        "question_resolutions": [{
            "question_id": "Q-2", "ticket_ids": ["P-1", "RHCLOUD-102"],
            "answer_comment_id": "777", "source_author": "Human",
            "summary": "Use the approved response path.",
        }],
        "tickets": [{"id": "P-1", "parent_id": "RHCLOUD-101"}],
        "diff": [{
            "id": "D1", "ticket_id": "RHCLOUD-101", "operation": "split",
            "summary": "Split the approved parent work.",
        }],
    }, {"id": "600", "author": {"displayName": "Reviewer"}}, {"D1"})

    assert [item["ref"] for item in entries["P-1"]] == [
        "plan-v3/Q-2", "plan-v3/split-D1-P-1",
    ]
    assert entries["P-1"][0]["comment_id"] == "777"


def test_managed_description_block_does_not_change_plan_hashes_or_refinement_matching(monkeypatch):
    from coordinator_updates import append_coordinator_updates

    child = issue("RHCLOUD-102", description="Clear acceptance criteria")
    entry = {
        "plan_version": 1, "type": "decision", "subject": "Q-1", "question_id": "Q-1",
        "comment_id": "123", "author": "Human", "decision": "Keep current behavior.",
        "impact": "Clarification recorded.", "ref": "plan-v1/Q-1",
        "timestamp": "2026-12-17T14:52:00+01:00",
    }
    noted_description = append_coordinator_updates(
        "Clear acceptance criteria", [entry], plan_version=1,
    )
    annotated = issue("RHCLOUD-102", description=noted_description)
    monkeypatch.setattr(coordinator, "delegated_implementations", lambda: {})

    assert coordinator.planner_ticket_snapshot([child], TEAM_FIELD) == coordinator.planner_ticket_snapshot(
        [annotated], TEAM_FIELD,
    )
    assert coordinator.ticket_plan_snapshot([child], TEAM_FIELD, "implementation-bot") == coordinator.ticket_plan_snapshot(
        [annotated], TEAM_FIELD, "implementation-bot",
    )
    assert coordinator.ticket_plan_digest(coordinator.planner_ticket_snapshot([child], TEAM_FIELD)) == \
        coordinator.ticket_plan_digest(coordinator.planner_ticket_snapshot([annotated], TEAM_FIELD))
    assert coordinator.refinement_search_text(noted_description) == "Clear acceptance criteria"
    assert actions.matches_planned_description(annotated, "Clear acceptance criteria")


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
        if name == "jira_get_issue":
            return store[args["issue_key"]]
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
        if name == "jira_delete_issue_link":
            link_id = str(args["link_id"])
            for stored in store.values():
                stored["fields"]["issuelinks"] = [
                    link for link in stored["fields"].get("issuelinks", [])
                    if str(link.get("id") or "") != link_id
                ]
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


def test_archive_closed_control_retries_after_staging_outcome(jira_store, monkeypatch):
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
    with pytest.raises(RuntimeError, match="did not confirm the closed control's archive"):
        actions.dispatch(request)
    assert actions.dispatch(request) == {"control_key": key, "status": "archived"}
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


def test_out_of_scope_framework_handoff_cannot_be_approved(jira_store, monkeypatch):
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
    with pytest.raises(ValueError, match="No current PLANNER technical plan"):
        actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert "hcc-ai-bot" not in coordinator.labels(chrome)
    assert writes == []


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
    with pytest.raises(ValueError, match="outside the control ticket's Jira Team"):
        actions.handoff({"control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-102", "repos": ["rbac-config"]}, CONFIG)
    assert len(writes) == write_count


def test_handoff_skips_parked_tickets(jira_store):
    # R-D6: a parked ticket is never handed off, even when otherwise agent-ready.
    store, _writes = jira_store
    request = approved_handoff(store)
    store["RHCLOUD-102"]["fields"]["labels"].append("dev-bot-unclarified")
    with pytest.raises(ValueError, match="is parked with dev-bot-unclarified and cannot be handed off"):
        actions.handoff(request, CONFIG)

    # A parked ticket is dropped from the ready set while an active sibling stays
    # ready, so a ticket-scoped question parks only its own work.
    control = issue("RHCLOUD-101", labels=["dev-bot-coordinator", "repo:rbac-config"])
    parked = issue("RHCLOUD-102", labels=["dev-bot-unclarified", "phase:01", "dev-bot-agent-ready"])
    active = issue("RHCLOUD-103", labels=["phase:01", "dev-bot-agent-ready"])
    result = coordinator.evaluate(control, [parked, active], {"rbac-config"}, CONFIG[2])
    assert result["parked"] == ["RHCLOUD-102"]
    assert {item["key"] for item in result["ready"]} == {"RHCLOUD-103"}


def test_complete_is_refused_while_parked_tickets_exist(monkeypatch):
    # R-D7: /coord complete is refused while any parked ticket remains, even
    # when every other in-scope ticket is already complete.
    control = issue("RHCLOUD-101", labels=[CONFIG[0], "dev-bot-coordinator:active"])
    done_child = issue("RHCLOUD-103", status="Done")
    monkeypatch.setattr(actions, "checked_control", lambda *_a, **_k: control)
    monkeypatch.setattr(actions, "request_comment", lambda *_a, **_k: None)
    monkeypatch.setattr(actions, "transition_to_release_pending", lambda *_a: True)
    monkeypatch.setattr(actions, "set_labels", lambda *_a: None)
    complete = {
        "control_key": "RHCLOUD-101", "state": "dev-bot-coordinator:complete",
        "request_comment_id": "502",
    }

    monkeypatch.setattr(actions, "fresh_assessment", lambda *_a, **_k: (
        [done_child], {"gaps": [], "excluded_ticket_keys": [], "parked": ["RHCLOUD-102"]},
    ))
    with pytest.raises(ValueError, match="not all complete"):
        actions.set_state(complete, CONFIG)

    # With nothing parked and all work done, completion proceeds.
    monkeypatch.setattr(actions, "fresh_assessment", lambda *_a, **_k: (
        [done_child], {"gaps": [], "excluded_ticket_keys": [], "parked": []},
    ))
    assert actions.set_state(complete, CONFIG)["state"] == "dev-bot-coordinator:complete"


def test_child_checks_reject_control_team_changes(jira_store):
    store, writes = jira_store
    control = {**store["RHCLOUD-101"], "fields": dict(store["RHCLOUD-101"]["fields"])}
    store["RHCLOUD-101"]["fields"][TEAM_FIELD] = {"id": "another-team"}
    with pytest.raises(ValueError, match="Control ticket Team or parent changed"):
        actions.checked_child(control, "RHCLOUD-102", CONFIG[0], team_field=TEAM_FIELD)
    assert writes == []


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


def test_approved_plan_adds_block_from_prerequisite_to_dependent(jira_store):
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

    result = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)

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
                else "Refined description. See [RHCLOUD-104](https://jira.example/browse/RHCLOUD-104)."
            )
            return {**item, "browse_url": f"https://jira.example/browse/{key}", "fields": {**fields, "description": description}}

        def issue_search(query, fields="*all"):
            if query == f'key = "{ticket_key}"':
                return [ticket]
            return [
                {**item, "fields": {**item["fields"], "description": "Refined description. See \nRHCLOUD-104\n."}}
                if item["key"] == ticket_key and item["fields"]["description"] == planned["description"] else item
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
    assert actions.strip_coordinator_updates(ticket["fields"]["description"]) == planned["description"]
    assert "[ref: plan-v1/refine-D1]" in ticket["fields"]["description"]

    result = actions.approve_setup(request, CONFIG)
    assert ticket["fields"]["summary"] == planned["summary"]
    assert actions.strip_coordinator_updates(ticket["fields"]["description"]) == planned["description"]
    assert "[ref: plan-v1/refine-D1]" in ticket["fields"]["description"]
    assert result["handed_off"] == [ticket_key]
    assert any("Coordinator plan applied:" in comment["body"] for comment in coordinator.comments(control))
    assert sum("Coordinator plan application:" in comment["body"] for comment in coordinator.comments(control)) == 1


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
        actions.update_planned_ticket(control, ticket["key"], approved, source, CONFIG[0], TEAM_FIELD)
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
    with pytest.raises(ValueError, match="outside.*scope"):
        actions.triage_tickets(request, CONFIG)
    comment["body"] = "/coord triage RHCLOUD-105"
    with pytest.raises(ValueError, match="outside.*scope"):
        actions.triage_tickets(request, CONFIG)
    assert writes == []


def test_fullsend_triage_only_dispatches_tickets_in_control_team(jira_store, monkeypatch):
    store, writes = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["labels"].append("repo:insights-rbac")
    store["RHCLOUD-102"]["fields"]["labels"].append("repo:insights-rbac")
    store["RHCLOUD-103"] = issue("RHCLOUD-103", team="another-team", labels=["repo:insights-rbac"])
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"},
        "body": "/coord triage all using fullsend-triage",
    })
    monkeypatch.setattr(actions, "load_project_repos", lambda: {"insights-rbac": {}})
    dispatched = []
    monkeypatch.setattr(actions, "dispatch_jira_comment", lambda key, *_args, **_kwargs: dispatched.append(key) or True)
    monkeypatch.setattr(actions, "current_planner_plan", lambda *_args: {"current": False})
    result = actions.triage_tickets({"control_key": control["key"], "request_comment_id": "600"}, CONFIG)
    assert [item["key"] for item in result["queued"]] == ["RHCLOUD-102"]
    assert dispatched == ["RHCLOUD-102"]
    assert writes == []


def test_triage_with_no_control_team_includes_all_teams(jira_store, monkeypatch):
    store, _ = jira_store
    control = store["RHCLOUD-101"]
    control["fields"][TEAM_FIELD] = None
    store["RHCLOUD-103"] = issue("RHCLOUD-103", team="another-team")
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"}, "body": "/coord triage all",
    })
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    result = actions.triage_tickets({"control_key": control["key"], "request_comment_id": "600"}, CONFIG)
    assert [item["key"] for item in result["tickets"]] == ["RHCLOUD-102", "RHCLOUD-103"]


def test_review_handoff_rejects_ticket_outside_control_team(jira_store, monkeypatch):
    store, writes = jira_store
    store["RHCLOUD-103"] = issue("RHCLOUD-103", team="another-team", status="Code Review")
    monkeypatch.setattr(actions, "run_gh", lambda *_args: pytest.fail("Accessed GitHub for an out-of-scope ticket"))
    with pytest.raises(ValueError, match="outside the control ticket's Jira Team"):
        actions.label_review_prs({"control_key": "RHCLOUD-101", "ticket_key": "RHCLOUD-103"}, CONFIG)
    assert writes == []


def test_list_tickets_posts_the_live_epic_table_once(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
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
        "id": "600", "author": {"account_id": "reviewer"}, "body": "COORDINATOR: /coord tickets",
    })
    request = {"action": "list", "control_key": control["key"], "request_comment_id": "600"}

    assert not actions.is_plan_feedback(control["fields"]["comment"]["comments"][-1])
    assert actions.dispatch(request)["commented"] is True
    assert actions.dispatch(request)["commented"] is False
    [(tool, payload)] = writes
    assert tool == "jira_add_comment"
    assert payload["issue_key"] == control["key"]
    body = payload["comment"]
    assert "| Ticket | Short description | Acceptance criteria |" in body
    assert (
        "| RHCLOUD-102 | Document the v2 contract for role/(definitions｜permissions). | "
        "Cover authorization. • Specify read｜write errors. • Include one example. |" in body
    )
    assert all(len(row.strip("|").split("|")) == 3 for row in body.split("\n") if row.startswith("|"))
    assert "RHCLOUD-103" not in body
    assert "Check the draft locally." not in body
    assert "RHCLOUD-104" not in body and "RHCLOUD-105" not in body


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
    with pytest.raises(ValueError, match="explicit /coord tickets or /coord agents"):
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


def test_create_refuses_open_epic_question_and_skips_parked_proposals(jira_store):
    # R-D9 / R-C3: /coord create is blocked by an open Epic question and never
    # creates a parked proposal.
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
        {"id": "502", "author": {"account_id": "reviewer"}, "body": "/coord create P-1"},
    ]
    request = {
        "control_key": "RHCLOUD-101", "request_comment_id": "502", "proposal_id": "P-1",
        "phase": "01", "summary": "Add routing test", "description": "Verify route selection",
    }

    PLANNER_STATES[control["key"]]["plan"]["questions"] = [
        {"id": "Q-1", "scope": "epic", "question": "What is the Epic really about?"},
    ]
    with pytest.raises(ValueError, match="Epic-scoped Planner question is open"):
        actions.create_ticket(request, CONFIG)
    assert not any(name == "jira_create_issue" for name, _ in writes)

    PLANNER_STATES[control["key"]]["plan"]["questions"] = []
    PLANNER_STATES[control["key"]]["plan"]["parking"] = [
        {"ticket_id": "P-1", "reasons": [{"type": "question", "question_ids": ["Q-1"]}]},
    ]
    with pytest.raises(ValueError, match="Unknown proposal IDs"):
        actions.create_ticket(request, CONFIG)
    assert not any(name == "jira_create_issue" for name, _ in writes)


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


def test_stock_mcp_rejects_comment_history_at_its_limit():
    control = {"key": "RHCLOUD-101", "comments": [{"id": str(index)} for index in range(1, 50)]}

    def call(tool, args):
        assert tool == "jira_get_issue"
        assert args == {"issue_key": control["key"], "fields": "*all", "comment_limit": 50}
        return control

    assert coordinator.get_issue_with_history(control["key"], "*all", call) == control
    control["comments"].append({"id": "50"})
    with pytest.raises(RuntimeError, match="configured 50-comment safety cap"):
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
    assert initial["settings"] == DEFAULT_STEP_SETTINGS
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
    assert changed["settings"] == {
        **DEFAULT_STEP_SETTINGS, "triage-mode": "only-unclear", "triage": "fullsend", "review": "both",
    }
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
    assert result["settings"] == DEFAULT_STEP_SETTINGS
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


def test_coordinator_routes_to_jira_implementation_with_multiple_implementation_roles():
    registry = actions.bot_registry()["agents"]
    assert registry["rbac-config-pr-label"]["role"] == "implementation"
    assert actions.implementation_bot() == registry["rbac-config"]
    assert actions.repository_handoff_labels(["insights-rbac"], CONFIG[2]) == [
        CONFIG[2], "repo:insights-rbac",
    ]
    with pytest.raises(ValueError, match="does not handle"):
        actions.repository_handoff_labels(["insights-chrome"], CONFIG[2])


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
def test_placement_confirms_every_child_without_control_team_or_repo(jira_store, monkeypatch, verb):
    store, writes = jira_store
    manual = verb != "approve"
    catalog_header = "| Agent | Team | Role | Trigger | Repositories |"
    monkeypatch.setenv("BOT_COORDINATOR_PLACEMENT_REQUIRED", "true")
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
    items = control["fields"]["comment"]["comments"]
    items[:] = [{"id": "500", "author": {"account_id": "reviewer"}, "body": "/coord plan"}]
    saved = {}

    def save(control, data, previous):
        assert previous == (saved or None)
        actions.placement.validate(data, control["key"], "RHCLOUD-100")
        saved["data"] = data

    monkeypatch.setattr(actions.placement, "save", save)
    monkeypatch.setattr(actions.placement, "read", lambda *_args: saved or None)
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
    assert "RHCLOUD-104" not in items[-1]["body"]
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
        saved["data"]["rows"][framework["key"]] = {"team": TEAM_ID, "repos": ["rbac-config"]}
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
        control, "500", [access, framework], TEAM_FIELD,
        actions.placement.catalog_pairs(actions.bot_registry(), actions.load_project_repos(), TEAM_FIELD, "RHCLOUD"),
    )["command"] == command_id
    write_count = len(writes)
    assert actions.placement.run(
        actions, {**request, "request_comment_id": command_id}, CONFIG,
    )["status"] == "placement_already_handled"
    assert len(writes) == write_count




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


@pytest.mark.parametrize("changed_open_ticket", [False, True])
def test_plan_continue_hands_off_after_completed_tickets_change(jira_store, monkeypatch, changed_open_ticket):
    store, writes = jira_store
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
    history.append({"id": "501", "author": {"account_id": "reviewer"}, "body": "/coord plan approve all"})
    applied = actions.approve_setup({"control_key": control["key"], "request_comment_id": "501"}, CONFIG)
    assert applied["handed_off"] == [first["key"]]

    first["fields"].update(
        status={"name": "Release Pending"}, assignee={"accountId": "implementation-bot"},
        summary="Clarified title after implementation",
    )
    if changed_open_ticket:
        later[0]["fields"]["summary"] = "New scope for unfinished work"
    history.append({"id": "502", "author": {"account_id": "reviewer"}, "body": "/coord plan continue"})
    actions.project_status({"control_key": control["key"], "request_comment_id": "502"}, CONFIG, continue_plan=True)

    for item in later:
        assert (CONFIG[2] in item["fields"]["labels"]) is not changed_open_ticket
    if not changed_open_ticket:
        assert "Sent to implementation · RHCLOUD-103, RHCLOUD-104" in history[-1]["body"]


def test_placement_proceeds_with_verified_tickets_and_skips_assigned_work(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions.placement, "enabled", lambda: True)
    monkeypatch.setattr(actions, "load_project_repos", coordinator.load_project_repos)
    saved = {}
    monkeypatch.setattr(actions.placement, "read", lambda *_args: saved or None)
    monkeypatch.setattr(actions.placement, "save", lambda _control, data, _previous: saved.update(data=data))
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
    assert rows[2].startswith("| RHCLOUD-2 |")
    assert rows[3] == "| RHCLOUD-10 | Use the screenshot | Not specified |"


def test_large_ticket_table_preserves_rows_and_fits_jira_footer(jira_store, monkeypatch):
    store, writes = jira_store
    monkeypatch.setattr(actions, "require_config", lambda: CONFIG)
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"}, "body": "/coord tickets",
    })
    for number in range(200, 240):
        store[f"RHCLOUD-{number}"] = issue(
            f"RHCLOUD-{number}", description="Implement the change.\nAcceptance criteria:\n" + "Pipe | 📋 " * 500,
        )
    actions.dispatch({"action": "list", "control_key": control["key"], "request_comment_id": "600"})
    body = writes[0][1]["comment"]
    assert len(body.encode("utf-16-le")) // 2 <= 32_767
    assert "more tickets omitted" in body
    assert "… |" in body
    assert "Coordinator action: list-tickets-600" in body


def test_resolver_decision_records_human_acceptance_and_separates_tracks(monkeypatch):
    control = {"key": "RHCLOUD-101", "fields": {"summary": "Coordinator", "parent": {"key": "RHCLOUD-1"}}}
    run_hash = "a" * 64
    run = {
        "status": "published",
        "published_comment_id": "500",
        "actions": {
            "R-1": {"status": "proposed", "application_track": "direct", "type": "park", "ticket": "RHCLOUD-2"},
            "R-2": {"status": "proposed", "application_track": "planner", "type": "refine", "ticket": "RHCLOUD-3"},
        },
    }
    state = {"control_key": "RHCLOUD-101", "runs": {run_hash: run}}
    saved = {}
    source_comment = {
        "id": "600", "author": {"accountId": "human-1", "accountType": "atlassian"},
        "body": "/coord accept R-1,R-2",
    }
    recent_control = {"key": "RHCLOUD-101", "fields": {"comment": {"comments": [
        {"id": "500", "author": {"accountId": "coordinator-bot"},
         "body": f"RESOLVER: published\nResolver run: 499 {run_hash}"},
        source_comment,
    ]}}}
    monkeypatch.setattr(actions, "checked_resolver_control", lambda *_args: control)
    monkeypatch.setattr(
        actions, "verified_human_control_comment",
        lambda *_args: (recent_control, source_comment),
    )
    monkeypatch.setattr(actions, "is_bot_authored", lambda item: item.get("author", {}).get("accountId") == "coordinator-bot")
    monkeypatch.setattr(actions, "apply_direct_resolver_answers", lambda _control, _hash, _run, values, _ids, _config: (values, None))
    monkeypatch.setattr(actions, "apply_direct_resolver_parking", lambda _control, _run, values, _ids, _config: (values, None))
    monkeypatch.setattr(actions, "apply_direct_resolver_dependencies", lambda _control, _run, values, _ids, _config: (values, None))
    monkeypatch.setattr(actions, "apply_direct_resolver_closures", lambda _control, _run, values, _ids, _config: (values, None))
    monkeypatch.setattr(actions, "incremental_resolver_plan_context", lambda *_args, **_kwargs: {"mode": "incremental"})
    monkeypatch.setattr(actions.resolver_state, "read", lambda _key: state)
    monkeypatch.setattr(actions.resolver_state, "write", lambda _key, _parent, _title, value: saved.update(value))
    monkeypatch.setattr(actions, "call_write", lambda *_args: {"id": "501"})
    monkeypatch.setattr(actions, "_read_coordinator_plan_state", lambda *_args: None)

    result = actions.resolve_decision({
        "control_key": "RHCLOUD-101",
        "resolver_decision": {
            "control_key": "RHCLOUD-101", "parent_key": "RHCLOUD-1",
            "request_comment_id": "600", "latest_resolver_run_hash": run_hash,
            "command": {"kind": "accept", "action_ids": ["R-1", "R-2"]},
            "author_id": "human-1", "author_name": "Human", "author_type": "atlassian",
        },
    }, CONFIG)

    assert result["status"] == "accepted_pending_application"
    assert [item["ticket"] for item in result["direct_actions"]] == ["RHCLOUD-2"]
    assert [item["ticket"] for item in result["planner_actions"]] == ["RHCLOUD-3"]
    assert saved["runs"][run_hash]["actions"]["R-1"]["status"] == "accepted"
    assert saved["runs"][run_hash]["actions"]["R-1"]["decision_comment_id"] == "600"


def test_verified_resolver_command_rejects_bot_or_untyped_jira_authors(monkeypatch):
    comment = {
        "id": "600", "author": {"accountId": "human-1", "accountType": "atlassian"},
        "body": "/coord accept R-1",
    }
    issue_data = {"key": "RHCLOUD-101", "fields": {"comment": {"comments": [comment]}}}
    monkeypatch.setattr(actions, "get_resolver_issue", lambda *_args, **_kwargs: issue_data)
    monkeypatch.setattr(actions, "is_own_comment", lambda _comment: False)
    monkeypatch.setattr(actions, "is_coordination_feedback", lambda _comment: True)

    assert actions.verified_human_control_comment(
        "RHCLOUD-101", "600", "human-1", "atlassian",
    )[1] is comment

    comment["author"]["accountType"] = "app"
    with pytest.raises(ValueError, match="recent human-authored"):
        actions.verified_human_control_comment("RHCLOUD-101", "600", "human-1", "atlassian")

    comment["author"]["accountType"] = "atlassian"
    with pytest.raises(ValueError, match="human Jira account"):
        actions.verified_human_control_comment("RHCLOUD-101", "600", "human-1", "")

    # mcp-atlassian serializes live comment authors without an account type
    # (account_id/display_name only); a missing live type defers to the
    # Rehor-supplied type verified from raw Jira, while the author-id and
    # own-comment checks still run against the live comment.
    comment["author"] = {"account_id": "human-1", "display_name": "Human"}
    assert actions.verified_human_control_comment(
        "RHCLOUD-101", "600", "human-1", "atlassian",
    )[1] is comment


def test_resolver_issue_comment_reads_default_to_latest_fifty(monkeypatch):
    calls = []
    issue_data = {"key": "RHCLOUD-123", "fields": {"comment": {"comments": []}}}
    monkeypatch.setattr(actions, "jira_call", lambda name, args: (calls.append((name, args)), issue_data)[1])

    assert actions.get_resolver_issue("RHCLOUD-123", fields="comment") is issue_data
    assert calls[0][1]["comment_limit"] == 50
    with pytest.raises(ValueError, match="latest 50"):
        actions.get_resolver_issue("RHCLOUD-123", fields="comment", comment_limit=100)


def test_approved_plan_builds_ticket_footer_entries_for_decisions_and_changes():
    entries = actions.approved_coordinator_entries({
        "plan_version": 4,
        "question_resolutions": [{
            "question_id": "Q-2", "answer_comment_id": "602", "source_author": "Human",
            "summary": "Use the supported API.", "ticket_ids": ["RHCLOUD-102", "P-2"],
        }],
        "tickets": [
            {"id": "RHCLOUD-102", "action": "split"},
            {"id": "P-1", "parent_id": "RHCLOUD-102"},
            {"id": "P-2", "action": "create"},
        ],
        "diff": [
            {"id": "D1", "ticket_id": "RHCLOUD-102", "operation": "split", "summary": "Split by API surface."},
            {"id": "D2", "ticket_id": "RHCLOUD-103", "operation": "link", "summary": "RHCLOUD-103 waits for RHCLOUD-102."},
            {"id": "D3", "ticket_id": "RHCLOUD-104", "operation": "remove_from_epic", "summary": "Move to the owning Epic."},
            {"id": "D4", "ticket_id": "RHCLOUD-105", "operation": "refine", "summary": "Update Definition of Done."},
        ],
    }, {"id": "700", "author": {"displayName": "Approver"}}, {"D1", "D2", "D3", "D4"})

    assert {entry["ref"] for entry in entries["RHCLOUD-102"]} == {
        "plan-v4/Q-2", "plan-v4/split-D1",
    }
    assert entries["P-1"][0]["type"] == "split"
    assert entries["P-2"][0]["type"] == "decision"
    assert entries["RHCLOUD-103"][0]["type"] == "new_dependency"
    assert entries["RHCLOUD-104"][0]["type"] == "scope_moved"
    assert entries["RHCLOUD-105"][0]["type"] == "dod_changed"


def test_minor_plan_revision_keeps_the_original_agent_selection(monkeypatch):
    old_digest, new_digest, applied_hash = "a" * 64, "b" * 64, "c" * 64
    history = [
        {
            "author": {"account_id": "coordinator-bot"},
            "body": "\n".join([
                agent_routes.APPLYING_HEADING,
                agent_routes.agent_selection_marker(old_digest, {"implementation": "framework-config"}),
                coordinator.PLAN_APPLICATION_PREFIX + f" 500 {old_digest}",
                f"Coordinator plan applied: {old_digest} {applied_hash}",
            ]),
        },
        {
            "author": {"account_id": "coordinator-bot"},
            "body": "\n".join([
                "COORDINATOR: Coordinator update - Applied direct plan revision",
                f"Coordinator plan minor revision: {old_digest} {new_digest}",
                coordinator.PLAN_APPLICATION_PREFIX + f" 500 {new_digest}",
                f"Coordinator plan applied: {new_digest} {applied_hash}",
            ]),
        },
    ]
    monkeypatch.setattr(agent_routes, "is_bot_authored", lambda item: item.get("author", {}).get("account_id") == "coordinator-bot")

    result = agent_routes.stored_agent_choices(
        {"fields": {"comment": {"comments": history}}}, new_digest,
    )

    assert result == {"implementation": "framework-config"}


def test_remove_block_link_uses_live_link_id_and_is_idempotent(jira_store):
    store, writes = jira_store
    blocked_key, blocker_key = "RHCLOUD-102", "RHCLOUD-101"
    link_type = {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"}
    store[blocked_key]["fields"]["issuelinks"] = [{
        "id": "77", "type": link_type, "inwardIssue": {"key": blocker_key},
    }]

    assert actions.remove_block_link(blocked_key, blocker_key) is True
    assert actions.remove_block_link(blocked_key, blocker_key) is False
    assert store[blocked_key]["fields"]["issuelinks"] == []
    assert [args for tool, args in writes if tool == "jira_delete_issue_link"] == [{"link_id": "77"}]


def test_close_evidence_requires_a_merged_pr_that_mentions_the_exact_ticket(monkeypatch):
    state = {"plan": {"tickets": [{
        "id": "RHCLOUD-102", "routing": {"repository": "rbac-config"},
    }]}}
    monkeypatch.setattr(actions, "load_project_repos", lambda: {
        "rbac-config": {"upstream": "https://github.com/org/rbac-config"},
    })
    monkeypatch.setattr(actions, "run_gh", lambda args: json.dumps([{
        "number": 42, "state": "MERGED", "url": "https://github.com/org/rbac-config/pull/42",
        "title": "Fix RHCLOUD-102", "body": "Resolves RHCLOUD-102",
    }]))

    assert actions._verified_merged_pr({}, state, "RHCLOUD-102") == {
        "repository": "org/rbac-config", "number": 42,
        "url": "https://github.com/org/rbac-config/pull/42",
    }

    monkeypatch.setattr(actions, "run_gh", lambda _args: json.dumps([{
        "number": 43, "state": "MERGED", "url": "https://github.com/org/rbac-config/pull/43",
        "title": "Fix RHCLOUD-1020", "body": "",
    }]))
    with pytest.raises(ValueError, match="No merged PR"):
        actions._verified_merged_pr({}, state, "RHCLOUD-102")


def test_direct_closure_retries_after_jira_write_without_duplicate_comment(jira_store, monkeypatch):
    store, writes = jira_store
    ticket = store["RHCLOUD-102"]
    ticket["fields"]["status"] = {"name": "Done"}
    ticket["fields"]["resolution"] = {"name": "Done"}
    state = PLANNER_STATES["RHCLOUD-101"]
    state["minor_revision"] = 0
    saved = []
    planner_dir = Path(__file__).resolve().parents[1].parent / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    import planner_task_document_state

    monkeypatch.setattr(planner_task_document_state, "store_state", lambda _key, value: saved.append(value))
    monkeypatch.setattr(actions, "_verified_merged_pr", lambda *_args: {
        "repository": "org/rbac-config", "number": 42,
        "url": "https://github.com/org/rbac-config/pull/42",
    })
    action = {
        "status": "accepted", "application_track": "direct", "type": "close",
        "ticket": "RHCLOUD-102", "close_reason": "already_done",
        "decision_comment_id": "500", "decision_author": "Reviewer",
        "citations": [{"type": "comment", "ticket": "RHCLOUD-101", "comment_id": "500", "quote": "verified"}],
    }
    action_map = {"A-1": action}

    result, warning = actions.apply_direct_resolver_closures(
        store["RHCLOUD-101"], {"plan_version": 1}, action_map, ["A-1"], CONFIG,
    )
    assert warning is None
    assert result["A-1"]["application_status"] == "applied"
    marker = "Coordinator closure: plan-v1/closed-RHCLOUD-102-A-1"
    assert sum(marker in item.get("body", "") for item in ticket["fields"]["comment"]["comments"]) == 1

    # Simulate Jira accepting the writes but Bot Memory not recording the
    # application result; retry must reuse both verified ticket receipts.
    action_map["A-1"]["application_status"] = "pending"
    call_count = len([item for item in writes if item[0] == "jira_add_comment"])
    result, warning = actions.apply_direct_resolver_closures(
        store["RHCLOUD-101"], {"plan_version": 1}, action_map, ["A-1"], CONFIG,
    )
    assert warning is None
    assert result["A-1"]["application_status"] == "applied"
    assert len([item for item in writes if item[0] == "jira_add_comment"]) == call_count
    assert saved[-1]["minor_revision"] == 1


def test_reopen_requires_a_coordinator_closure_footer(jira_store, monkeypatch):
    # R-J3: /coord reopen restores a ticket the Coordinator closed, and refuses
    # a ticket that carries no verified Coordinator closure footer.
    store, _writes = jira_store
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    child["fields"]["status"] = {"name": "To Do"}
    child["fields"].pop("resolution", None)
    child["fields"].setdefault("comment", {"comments": []})
    source_comment = {
        "id": "700", "author": {"account_id": "human-1", "accountType": "atlassian"},
        "body": "/coord reopen RHCLOUD-102",
    }
    monkeypatch.setattr(actions, "checked_resolver_control", lambda *_a, **_k: control)
    monkeypatch.setattr(
        actions, "verified_human_control_comment", lambda *_a, **_k: (control, source_comment),
    )
    planner_dir = Path(__file__).resolve().parents[1].parent / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    import planner_task_document_state
    monkeypatch.setattr(planner_task_document_state, "store_state", lambda *_a, **_k: None)

    request = {
        "control_key": "RHCLOUD-101",
        "coordinator_reopen": {
            "control_key": "RHCLOUD-101", "parent_key": "RHCLOUD-100",
            "request_comment_id": "700", "author_id": "human-1",
            "author_type": "atlassian", "author_name": "Reviewer",
            "command": {"kind": "reopen", "ticket_key": "RHCLOUD-102"},
        },
    }

    # Refusal: the ticket was not closed by the Coordinator.
    child["fields"]["description"] = "Work completed outside the Coordinator."
    with pytest.raises(ValueError, match="has no verified Coordinator closure footer"):
        actions.reopen_command(request, CONFIG)

    # Happy path: a ticket carrying the Coordinator closure footer is reopened.
    child["fields"]["description"] = "Work completed.\n[ref: plan-v1/closed-RHCLOUD-102-A-1]"
    result = actions.reopen_command(request, CONFIG)
    assert result["status"] == "reopened"
    assert result["ticket_key"] == "RHCLOUD-102"
    assert result["application_revision"] == "1.1"
    assert "plan-v1/reopen-RHCLOUD-102-700" in child["fields"]["description"]
    assert any(
        "Coordinator reopen command: 700" in item.get("body", "")
        for item in child["fields"]["comment"]["comments"]
    )


def test_direct_dependency_change_parks_dependents_in_same_minor_revision(jira_store, monkeypatch):
    store, writes = jira_store
    dependent = issue("RHCLOUD-103", labels=["phase:01", "repo:rbac-config"])
    store[dependent["key"]] = dependent
    parked_reason = {
        "type": "manual", "text": "Waiting for a policy decision",
        "author": "Reviewer", "source_comment_id": "700",
    }
    initial_parking = [{"ticket_id": "RHCLOUD-102", "reasons": [parked_reason]}]
    state = {
        "status": "published", "plan_version": 4, "minor_revision": 0, "change_log": [],
        "published_comment_id": "600", "input_snapshot_hash": "a" * 64,
        "ticket_snapshot": coordinator.planner_ticket_snapshot(
            [store["RHCLOUD-102"], dependent], TEAM_FIELD,
        ),
        "validation_manifest": {
            "implementation_tickets": [{"key": "RHCLOUD-102"}, {"key": "RHCLOUD-103"}],
            "manual_parking": [{"ticket_id": "RHCLOUD-102", **parked_reason}],
        },
        "plan": {
            "plan_version": 4,
            "tickets": [
                {"id": "RHCLOUD-102", "action": "keep", "dependencies": [],
                 "routing": {"lane": "agent", "repository": "rbac-config"}},
                {"id": "RHCLOUD-103", "action": "keep", "dependencies": [],
                 "routing": {"lane": "agent", "repository": "rbac-config"}},
            ],
            "criteria": [], "questions": [], "diff": [], "parking": initial_parking,
        },
    }
    saved_state = {"data": state}
    persisted = []
    parking_records = {
        "RHCLOUD-102": {"status": "parked", "reasons": [parked_reason], "plan_version": 4},
    }
    monkeypatch.setattr(actions, "stored_coordinator_plan_digest", lambda _state: "b" * 64)
    monkeypatch.setattr(actions.parking_state, "read", lambda _key: {"records": parking_records})
    monkeypatch.setattr(
        actions.parking_state, "write",
        lambda _key, _parent, _title, records: (parking_records.update(records), persisted.append(records)),
    )
    planner_dir = Path(__file__).resolve().parents[1].parent / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    import plan_contract
    import planner_task_document_state

    monkeypatch.setattr(planner_task_document_state, "read_state", lambda *_args: saved_state)
    monkeypatch.setattr(planner_task_document_state, "store_state", lambda _key, value: persisted.append(value))

    def expected_parking(plan, _manifest):
        result = list(initial_parking)
        by_id = {item["id"]: item for item in plan["tickets"]}
        if "RHCLOUD-102" in by_id["RHCLOUD-103"]["dependencies"]:
            result.append({
                "ticket_id": "RHCLOUD-103",
                "reasons": [{"type": "dependent_of", "ticket_ids": ["RHCLOUD-102"]}],
            })
        return result

    monkeypatch.setattr(plan_contract, "expected_parking", expected_parking)
    monkeypatch.setattr(plan_contract, "validate_plan", lambda *_args, **_kwargs: [])
    action = {
        "status": "accepted", "application_track": "direct", "type": "add_dependency",
        "ticket": "RHCLOUD-103", "blocker": "RHCLOUD-102", "decision_comment_id": "700",
        "decision_author": "Reviewer",
        "citations": [{"type": "comment", "ticket": "RHCLOUD-101", "comment_id": "700"}],
    }

    result, warning = actions.apply_direct_resolver_dependencies(
        store["RHCLOUD-101"], {"plan_version": 4, "plan_applied": False},
        {"R-1": action}, ["R-1"], CONFIG,
    )

    assert warning is None
    assert result["R-1"]["application_status"] == "applied"
    assert result["R-1"]["auto_parked_ticket_ids"] == ["RHCLOUD-103"]
    assert "dev-bot-unclarified" in dependent["fields"]["labels"]
    description = dependent["fields"]["description"]
    assert "plan-v4/dependency-R-1" in description
    assert "plan-v4/parked-dependency-RHCLOUD-103-R-1" in description
    assert parking_records["RHCLOUD-103"]["reasons"] == [
        {"type": "dependent_of", "ticket_ids": ["RHCLOUD-102"]},
    ]
    updates = [
        args for name, args in writes
        if name == "jira_update_issue" and args["issue_key"] == "RHCLOUD-103"
    ]
    assert len(updates) == 1


def test_duplicate_closure_checks_transition_before_dependency_transfer(jira_store, monkeypatch):
    store, _writes = jira_store
    control = store["RHCLOUD-101"]
    closing = store["RHCLOUD-102"]
    duplicate = issue("RHCLOUD-103")
    dependent = issue("RHCLOUD-104")
    store["RHCLOUD-103"] = duplicate
    store["RHCLOUD-104"] = dependent
    closing["fields"]["issuelinks"].append({
        "type": {"name": "Duplicate"}, "outwardIssue": {"key": "RHCLOUD-103"},
    })

    state = PLANNER_STATES["RHCLOUD-101"]
    state["plan"]["tickets"].extend([
        {"id": "RHCLOUD-103", "action": "implement", "criterion_ids": [], "dependencies": [],
         "routing": {"lane": "agent", "repository": "rbac-config", "agent": "rbac-config"}},
        {"id": "RHCLOUD-104", "action": "implement", "criterion_ids": [], "dependencies": ["RHCLOUD-102"],
         "routing": {"lane": "agent", "repository": "rbac-config", "agent": "rbac-config"}},
    ])
    state["ticket_snapshot"].update(
        coordinator.planner_ticket_snapshot([duplicate, dependent], TEAM_FIELD),
    )
    monkeypatch.setattr(actions, "_has_duplicate_link", lambda *_args: True)
    dependency_calls = []
    monkeypatch.setattr(
        actions, "apply_direct_resolver_dependencies",
        lambda *_args: (dependency_calls.append("transfer") or _args[2], None),
    )

    def no_close_transition(name, arguments):
        if name == "jira_get_issue":
            return store[arguments["issue_key"]]
        if name == "jira_get_transitions":
            return {"transitions": []}
        return {"success": True}

    monkeypatch.setattr(actions, "jira_call", no_close_transition)
    action_map = {"A-2": {
        "status": "accepted", "application_track": "direct", "type": "close",
        "ticket": "RHCLOUD-102", "close_reason": "duplicate", "duplicate_of": "RHCLOUD-103",
        "decision_comment_id": "500", "decision_author": "Reviewer",
        "citations": [{"type": "comment", "ticket": "RHCLOUD-101", "comment_id": "500", "quote": "duplicate"}],
    }}

    result, warning = actions.apply_direct_resolver_closures(
        control, {"plan_version": 1}, action_map, ["A-2"], CONFIG,
    )

    assert warning
    assert result["A-2"]["application_status"] == "blocked"
    assert dependency_calls == []


def test_duplicate_closure_requires_a_live_duplicate_issue_link():
    duplicate = {"fields": {"issuelinks": [{
        "type": {"name": "Duplicate"}, "outwardIssue": {"key": "RHCLOUD-103"},
    }]}}
    assert actions._has_duplicate_link(duplicate, "RHCLOUD-103")
    assert not actions._has_duplicate_link(duplicate, "RHCLOUD-104")


def test_duplicate_dependency_transfer_routes_self_edge_to_planner():
    dependents = [
        {"id": "RHCLOUD-103", "dependencies": ["RHCLOUD-102"]},
        {"id": "RHCLOUD-104", "dependencies": ["RHCLOUD-102", "RHCLOUD-100"]},
    ]
    assert actions._duplicate_transfer_dependents(
        "RHCLOUD-102", "RHCLOUD-105", dependents,
    ) == ["RHCLOUD-103", "RHCLOUD-104"]
    assert actions._duplicate_transfer_dependents(
        "RHCLOUD-102", "RHCLOUD-103", dependents,
    ) is None


def test_same_cycle_unpark_handoff_candidates_survive_retries():
    run = {
        "parked_ticket_ids_at_publish": ["RHCLOUD-102", "invalid"],
        "actions": {"R-1": {
            "status": "accepted", "application_track": "direct", "type": "unpark",
            "ticket": "RHCLOUD-103", "application_status": "pending",
        }},
    }

    assert actions.unpark_handoff_candidates(set(), set(), run) == {"RHCLOUD-102", "RHCLOUD-103"}
    assert actions.unpark_handoff_candidates(
        {"RHCLOUD-104"}, {"RHCLOUD-104"}, run,
    ) == {"RHCLOUD-102", "RHCLOUD-103"}


def test_unparking_restores_the_approved_execution_labels(monkeypatch):
    monkeypatch.setattr(actions.placement, "enabled", lambda: False)
    issue_data = {
        "key": "RHCLOUD-102",
        "fields": {"labels": ["dev-bot-unclarified", "repo:rbac-config", "phase:99", "dev-bot-human-ready"]},
    }
    plan = {"tickets": [{
        "id": "RHCLOUD-102", "action": "implement",
        "routing": {"repository": "rbac-config", "lane": "agent", "agent": "rbac-config"},
    }]}

    restored = actions._unparked_ticket_labels(issue_data, "RHCLOUD-102", plan, TEAM_FIELD)

    assert restored == ["dev-bot-agent-ready", "phase:01", "repo:rbac-config"]


def test_remove_ticket_from_epic_clears_the_discovered_epic_link_field(monkeypatch):
    # mcp-atlassian drops a null parent and a null epicKey alias but passes
    # None through for a direct custom-field id, so the unlink must go
    # through the discovered Epic Link field.
    child = {"key": "RHCLOUD-43", "fields": {"parent": {"key": "RHCLOUD-42"}}}
    epic = {"key": "RHCLOUD-42", "fields": {"issuetype": {"name": "Epic"}}}
    unlinked = {"key": "RHCLOUD-43", "fields": {"parent": None}}
    state = {"unlinked": False}

    def fake_get_issue(key):
        if key == "RHCLOUD-42":
            return epic
        return unlinked if state["unlinked"] else child

    monkeypatch.setattr(actions, "get_issue", fake_get_issue)

    def fake_write(_name, args):
        writes.append(args)
        state["unlinked"] = True

    writes = []
    monkeypatch.setattr(actions, "call_write", fake_write)
    monkeypatch.setattr(actions, "epic_link_field_id", lambda: "customfield_10014")

    assert actions.remove_ticket_from_epic("RHCLOUD-43", "RHCLOUD-42") is True
    assert writes[0]["fields"] == json.dumps({"customfield_10014": None})

    # Without a discovered field the unlink fails loudly instead of no-oping.
    state["unlinked"] = False
    monkeypatch.setattr(actions, "epic_link_field_id", lambda: None)
    with pytest.raises(RuntimeError, match="Could not discover the Epic Link field"):
        actions.remove_ticket_from_epic("RHCLOUD-43", "RHCLOUD-42")


def test_epic_link_field_id_discovers_the_epic_link_custom_field(monkeypatch):
    rows = json.dumps([
        {"id": "customfield_10011", "name": "Epic Name"},
        {"id": "customfield_10014", "name": "Epic Link"},
    ])
    monkeypatch.setattr(actions, "jira_call", lambda _name, _args: rows)
    actions.epic_link_field_id.cache_clear()
    try:
        assert actions.epic_link_field_id() == "customfield_10014"
    finally:
        actions.epic_link_field_id.cache_clear()


def test_unwrap_issue_reference_links_only_unwraps_same_site_links():
    issue = {"key": "RHCLOUD-101", "browse_url": "https://redhat.atlassian.net/browse/RHCLOUD-101"}
    text = (
        "Depends on [RHCLOUD-102](https://redhat.atlassian.net/browse/RHCLOUD-102) "
        "and [RHCLOUD-103](https://evil.example/browse/RHCLOUD-103)."
    )
    unwrapped = coordinator.unwrap_issue_reference_links(text, issue)
    assert "Depends on RHCLOUD-102" in unwrapped
    # Links to any other site or path are preserved verbatim.
    assert "[RHCLOUD-103](https://evil.example/browse/RHCLOUD-103)" in unwrapped
    # A mismatched browse_url disables the unwrapping entirely.
    assert coordinator.unwrap_issue_reference_links(text, {"key": "RHCLOUD-999"}) == text


def test_triage_all_skips_already_triaged_tickets_and_retriage_forces(jira_store, monkeypatch):
    store, _writes = jira_store
    control = store["RHCLOUD-101"]
    control["fields"]["labels"].append("repo:insights-rbac")
    triaged = store["RHCLOUD-102"]
    triaged["fields"]["labels"] = ["repo:insights-rbac", "triaged"]
    fresh = store["RHCLOUD-103"] if "RHCLOUD-103" in store else None
    if fresh is None:
        fresh = issue("RHCLOUD-103", labels=["repo:insights-rbac"])
        store[fresh["key"]] = fresh
    monkeypatch.setattr(actions, "load_project_repos", lambda: {"insights-rbac": {}})
    monkeypatch.setattr(actions, "current_planner_plan", lambda *_args: {"current": False})
    dispatched = []
    monkeypatch.setattr(actions, "dispatch_jira_comment", lambda key, *_args, **_kwargs: dispatched.append(key) or True)

    control["fields"]["comment"]["comments"].append({
        "id": "600", "author": {"account_id": "reviewer"},
        "body": "/coord triage all using fullsend-triage",
    })
    result = actions.triage_tickets({"control_key": control["key"], "request_comment_id": "600"}, CONFIG)
    assert [item["key"] for item in result["queued"]] == [fresh["key"]]
    assert [item["key"] for item in result["skipped"]] == [triaged["key"]]
    assert "retriage" in result["skipped"][0]["reason"]

    # /coord retriage forces the already-triaged ticket through again.
    control["fields"]["comment"]["comments"].append({
        "id": "601", "author": {"account_id": "reviewer"},
        "body": "/coord retriage all using fullsend-triage",
    })
    dispatched.clear()
    result = actions.triage_tickets({"control_key": control["key"], "request_comment_id": "601"}, CONFIG)
    assert sorted(item["key"] for item in result["queued"]) == sorted([fresh["key"], triaged["key"]])
    assert result["skipped"] == []
