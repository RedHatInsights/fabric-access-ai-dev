"""Focused offline checks for the planner request handoff and publishing."""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path

import pytest

PLANNER_DIR = Path(__file__).resolve().parents[1]
REPO = Path(__file__).resolve().parents[6]
ISOLATION_ROOTS = (REPO / "instance", REPO / "dev-bot" / "presets")
TEAM_FIELD = "customfield_10001"
TEAM_ID = "b3a2bba6-3493-446f-aa14-a58d8b2334b8"
CONTROL_LABEL = "dev-bot-coordinator"


@pytest.fixture
def planner(monkeypatch):
    """Import the planner workflow against a network-free Jira client.

    The stub replaces jira_mcp only for the import and is restored afterwards.
    Workflow modules loaded during the test (directly or lazily) are removed
    from sys.modules on teardown, so no module object carrying the stub
    callables leaks into other test modules.
    """
    stub = types.ModuleType("jira_mcp")
    stub.jira_call = lambda *_args, **_kwargs: None
    stub.jira_cleanup = lambda: None
    monkeypatch.setitem(sys.modules, "jira_mcp", stub)
    monkeypatch.syspath_prepend(str(REPO / "dev-bot" / "presets" / "shared" / "preflight"))
    monkeypatch.syspath_prepend(str(PLANNER_DIR.parent / "project-coordinator"))
    monkeypatch.syspath_prepend(str(PLANNER_DIR))
    loaded_before = set(sys.modules)
    try:
        yield importlib.import_module("planner")
    finally:
        for name, module in list(sys.modules.items()):
            source = getattr(module, "__file__", None)
            if name in loaded_before or not isinstance(source, str):
                continue
            if any(Path(source).is_relative_to(root) for root in ISOLATION_ROOTS):
                sys.modules.pop(name, None)


@pytest.fixture
def coordinator(planner):
    return importlib.import_module("coordinator_helpers")


def make_issue(key: str, *, parent: str | None = None, labels=None, team: str | None = TEAM_ID,
               description: str = "Clear acceptance criteria") -> dict:
    data = {
        "key": key,
        "fields": {
            "summary": key,
            "description": description,
            "status": {"name": "New"},
            "labels": list(labels or []),
            "issuelinks": [],
            "assignee": None,
            "priority": {"name": "P2"},
            "issuetype": {"name": "Task"},
        },
    }
    if team is not None:
        data["fields"][TEAM_FIELD] = {"id": team}
    if parent:
        data["fields"]["parent"] = {"key": parent}
    return data


def settings_path(tmp_path):
    return tmp_path / "RHCLOUD-101-504.json"


def legacy_settings():
    return {"control_label": CONTROL_LABEL, "parent_key": "RHCLOUD-100", "docs_base": "", "docs_glob": "*.md"}


@pytest.fixture
def jira(planner, coordinator, monkeypatch, tmp_path):
    control = make_issue("RHCLOUD-101", parent="RHCLOUD-100", labels=[CONTROL_LABEL])
    control["browse_url"] = "https://jira.example/browse/RHCLOUD-101"
    control["fields"]["comment"] = {"comments": [
        {"id": "503", "body": "COORDINATOR: earlier status update"},
        {"id": "504", "author": {"account_id": "human"}, "body": "/coord plan Focus on rollout"},
    ]}
    parent = make_issue("RHCLOUD-100", labels=["repo:rbac-config"], team=None, description="Parent project brief")
    child = make_issue("RHCLOUD-102", parent="RHCLOUD-100", labels=["phase:01"])
    store = {item["key"]: item for item in (control, parent, child)}

    def get_issue(key, *, comments=False, fields="*all"):
        return store[key]

    monkeypatch.setattr(planner, "get_issue", get_issue)
    monkeypatch.setattr(planner, "search_all", lambda jql, *_args, **_kwargs: list(store.values()))
    monkeypatch.setattr(coordinator, "coordinator_bot_id", lambda: "jira-bot")
    monkeypatch.delenv("REHOR_INPUT_SOURCE", raising=False)
    monkeypatch.delenv("FABRIC_TEAM_FIELD_ID", raising=False)
    monkeypatch.setenv("BOT_LABEL", CONTROL_LABEL)
    monkeypatch.delenv("BOT_TEAM_FIELD_ID", raising=False)
    monkeypatch.delenv("BOT_PLANNER_DOCS_BASE_URL", raising=False)
    monkeypatch.delenv("FABRIC_PLANNER_DOCS_BASE_URL", raising=False)
    monkeypatch.delenv("BOT_PLANNER_DOCS_GLOB", raising=False)
    return store, tmp_path


def test_sandbox_handoff_builds_request_in_memory(planner, jira, monkeypatch):
    store, tmp_path = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    previous = make_issue("RHCLOUD-103", parent="RHCLOUD-100", labels=[CONTROL_LABEL])
    previous["fields"]["status"] = {"name": "Closed"}
    store[previous["key"]] = previous
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert request["control_key"] == "RHCLOUD-101"
    assert request["comment_id"] == "504"
    assert request["parent"]["key"] == "RHCLOUD-100"
    assert request["focus"] == "Focus on rollout"
    assert request["docs_base"] == ""
    assert request["docs_glob"] == "*.md"
    assert [item["key"] for item in request["implementation_tickets"]] == ["RHCLOUD-102"]
    assert request["ticket_snapshot_hash"]
    assert "rbac-config" in request["available_repositories"]
    # The sandbox handoff is file-free.
    assert not settings_path(tmp_path).exists()
    # A retried build reproduces the same request.
    retry = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert retry["request_id"] == request["request_id"]


def test_sandbox_build_requires_parent_even_with_stale_file(planner, jira, monkeypatch):
    store, tmp_path = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    settings_path(tmp_path).write_text(json.dumps({**legacy_settings(), "parent_key": "RHCLOUD-999"}))
    with pytest.raises(RuntimeError, match="parent_key"):
        planner.current_request("RHCLOUD-101", "504")
    # A stale request file never overrides the explicit sandbox handoff.
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert request["parent"]["key"] == "RHCLOUD-100"


def test_sandbox_validates_control_and_comment_identifiers(planner, jira, monkeypatch):
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    with pytest.raises(ValueError, match="Invalid control ticket key or planner comment ID"):
        planner.current_request("rhcloud-101", "504", "RHCLOUD-100")
    with pytest.raises(ValueError, match="Invalid control ticket key or planner comment ID"):
        planner.current_request("RHCLOUD-101;DROP", "504", "RHCLOUD-100")
    with pytest.raises(ValueError, match="Invalid control ticket key or planner comment ID"):
        planner.current_request("RHCLOUD-101", "50a", "RHCLOUD-100")
    with pytest.raises(ValueError, match="Invalid control ticket key or planner comment ID"):
        planner.current_request("RHCLOUD-101", "0", "RHCLOUD-100")
    with pytest.raises(ValueError, match="Invalid control ticket key or planner comment ID"):
        planner.current_request("RHCLOUD-101", "../504", "RHCLOUD-100")


def test_handoff_rejects_changed_parent_label_command_and_receipt(planner, coordinator, jira, monkeypatch):
    store, tmp_path = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    control = store["RHCLOUD-101"]
    planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")

    control["fields"]["parent"]["key"] = "RHCLOUD-999"
    with pytest.raises(RuntimeError, match="parent changed after preflight"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    control["fields"]["parent"]["key"] = "RHCLOUD-100"

    control["fields"]["labels"] = []
    with pytest.raises(RuntimeError, match="parent changed after preflight"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    control["fields"]["labels"] = [CONTROL_LABEL]

    control["fields"]["comment"]["comments"][1]["body"] = "PLANNER: /coord status"
    with pytest.raises(RuntimeError, match="removed or changed"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    control["fields"]["comment"]["comments"][1]["body"] = "PLANNER: /coord plan Focus on rollout"

    control["fields"]["comment"]["comments"].append({"id": "505", "author": {"account_id": "jira-bot"}, "body": (
        f"{coordinator.PLANNER_HEADING} for RHCLOUD-100\n\n"
        f"{coordinator.PLANNER_RECEIPT} 504"
    )})
    with pytest.raises(RuntimeError, match="already has a published plan"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")

    with pytest.raises(ValueError, match="Invalid parent issue key"):
        planner.current_request("RHCLOUD-101", "504", "rhcloud-100")


def test_handoff_settings_come_from_configured_env_only(planner, jira, monkeypatch):
    store, tmp_path = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("BOT_PLANNER_DOCS_BASE_URL", "https://gitlab.example.com/team/docs/")
    monkeypatch.setenv("BOT_PLANNER_DOCS_GLOB", "docs/*.md")
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert request["docs_base"] == "https://gitlab.example.com/team/docs/"
    assert request["docs_glob"] == "docs/*.md"

    monkeypatch.delenv("BOT_LABEL", raising=False)
    assert planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")["control_key"] == "RHCLOUD-101"


def test_planner_prefers_secret_docs_base(planner, jira, monkeypatch):
    monkeypatch.setenv("BOT_PLANNER_DOCS_BASE_URL", "https://example.invalid/legacy/docs")
    monkeypatch.setenv("FABRIC_PLANNER_DOCS_BASE_URL", "https://example.invalid/secret/docs")
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert request["docs_base"] == "https://example.invalid/secret/docs"
    monkeypatch.setenv("FABRIC_PLANNER_DOCS_BASE_URL", "")
    assert planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")["docs_base"] == "https://example.invalid/legacy/docs"


def test_project_docs_require_an_approved_repository(planner, monkeypatch, tmp_path):
    builder = importlib.import_module("build_planner_context")
    monkeypatch.setattr(builder, "git", lambda *_: pytest.fail("unapproved repository reached Git"))
    request = {
        "parent": {"repo_labels": []},
        "control": {"key": "RHCLOUD-101", "description": "Project documentation: https://github.com/other/notes"},
        "docs_base": "https://gitlab.cee.redhat.com/project-kessel/ddr-context/",
        "docs_glob": "*.md",
        "docs_allowed_repositories": ["https://github.com/org/approved"],
    }
    assert builder.allowed_docs_repositories(request) == {
        "https://gitlab.cee.redhat.com/project-kessel/ddr-context",
        "https://github.com/org/approved",
    }
    docs, warnings = builder.read_project_docs(request, tmp_path, planner.load_jira_document)
    assert docs == []
    assert any("repository" in warning and "not configured" in warning for warning in warnings)


def test_team_values_come_from_bot_catalog(planner, jira, monkeypatch):
    store, tmp_path = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("FABRIC_TEAM_FIELD_ID", "customfield_777777")
    monkeypatch.setenv("BOT_TEAM_FIELD_ID", "customfield_888888")
    monkeypatch.setenv("FABRIC_JIRA_TEAM_ID", "wrong-team-id")
    monkeypatch.setenv("BOT_TEAM_ID", "wrong-team-id")
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert [item["key"] for item in request["implementation_tickets"]] == ["RHCLOUD-102"]
    assert request["ticket_snapshot_hash"]


def test_planner_rejects_control_team_different_from_catalog(planner, jira, monkeypatch):
    store, _ = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    store["RHCLOUD-101"]["fields"][TEAM_FIELD] = {"id": "another-team"}
    with pytest.raises(ValueError, match="differs from the bot catalog"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")

@pytest.mark.parametrize("repository_form", ["configured", "fullsend", "null", "omitted", "placed"])
def test_build_to_publish_continuity(planner, coordinator, jira, monkeypatch, tmp_path, repository_form):
    store, _ = jira
    store["RHCLOUD-102"]["fields"]["description"] += "\nContact planner-owner@support.example.com."
    repository = "insights-rbac" if repository_form == "fullsend" else "rbac-config"
    store["RHCLOUD-100"]["fields"]["labels"] = [f"repo:{repository}"]
    if repository_form == "placed":
        store["RHCLOUD-102"]["fields"]["labels"] = [f"repo:{repository}"]
        monkeypatch.setenv("BOT_COORDINATOR_PLACEMENT_REQUIRED", "true")
        monkeypatch.setattr(planner.placement, "require_accepted", lambda *_args: {"rows": {"RHCLOUD-102": {}}})
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    builder = importlib.import_module("build_planner_context")
    monkeypatch.setattr(builder, "update_related_repo", lambda url, destination: "deadbeef")
    monkeypatch.setattr(builder, "fetch_doc", lambda url: ("Related documentation text.", "https://example.com/doc"))
    if repository_form == "placed":
        def reject_clone(_url, _destination):
            raise builder.ContextError("git clone failed: could not read Username for 'http://runtime-proxy:8447'")

        def reject_doc(_url):
            raise builder.ContextError("gh: Bad credentials (HTTP 401)")

        monkeypatch.setattr(builder, "update_related_repo", reject_clone)
        monkeypatch.setattr(builder, "fetch_doc", reject_doc)

    def load_jira_document(key):
        raise AssertionError("no Jira document should be loaded for this request")

    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    built = builder.build_context(
        request, root=tmp_path / "planner-context", load_jira_document=load_jira_document,
    )
    assert built["status"] == "context_ready"
    manifest_path = Path(built["manifest"])
    manifest = json.loads(manifest_path.read_text())
    assert manifest["parent"]["key"] == "RHCLOUD-100"
    assert manifest["request_id"] == request["request_id"]

    plan = {
        "schema_version": 1,
        "plan_version": manifest["plan_version"],
        "epic_key": manifest["parent"]["key"],
        "input_snapshot_hash": manifest["ticket_snapshot_hash"],
        "project_goal": "Ship the routing change",
        "technical_design": "Update the configuration rule in one PR",
        "criteria": [{"id": "AC-1", "text": "The route resolves", "origin": "explicit", "status": "covered"}],
        "tickets": [{
            "id": "RHCLOUD-102", "action": "keep", "summary": "Update the rule",
            "description": "Use the configured route", "definition_of_done": ["The route resolves"],
            "verification": ["Check the route"], "touched_modules": ["config"], "dependencies": [],
            "routing": {"lane": "agent", "repository": repository}, "criterion_ids": ["AC-1"],
            "readiness": {field: True for field in [
                "clear_goal", "verifiable_done", "one_pr_scope", "touched_modules_known", "dependencies_known",
            ]},
        }],
        "questions": [], "assumptions": [], "diff": [],
    }
    if repository_form in {"null", "omitted"}:
        repository = None
        ticket = plan["tickets"][0]
        ticket["routing"] = {"lane": "agent"}
        ticket["readiness"]["touched_modules_known"] = False
        if repository_form == "null":
            ticket["routing"]["repository"] = None
            ticket["touched_modules"] = []
        else:
            del ticket["touched_modules"]
        # The repository is unknown, so the ticket is parked on a ticket-scoped
        # question and states the agent lane it will have after unparking; its
        # only covered criterion is therefore deferred.
        plan["criteria"][0]["status"] = "deferred"
        plan["questions"] = [{
            "id": "Q-1", "question": "Which repository publishes this guide?",
            "scope": "tickets", "ticket_ids": ["RHCLOUD-102"],
        }]
        # The agent post-unpark lane has no route while the repository is
        # unknown, so the deterministic parking list carries both the question
        # and the no_implementation_agent reason.
        parked_team = str(next(
            item.get("team_id") for item in manifest["implementation_tickets"]
            if item.get("key") == "RHCLOUD-102"
        ))
        plan["parking"] = [{
            "ticket_id": "RHCLOUD-102",
            "reasons": [
                {"type": "question", "question_ids": ["Q-1"]},
                {"type": "no_implementation_agent", "repository": "", "team": parked_team},
            ],
        }]
    assert planner.validate_plan(plan, manifest) == []
    manifest_path.with_name("plan.v1.yaml").write_text(json.dumps(plan))
    review_path = manifest_path.with_name("repository-review.yaml")
    if repository_form != "placed":
        review_path.write_text(json.dumps({
            "tickets": [{"ticket_id": "RHCLOUD-102", "repository": repository, "reason": "Publication mapping"}],
        }))
    posted = []
    def post(_tool, args):
        posted.append(args)
        comments = store["RHCLOUD-101"]["fields"]["comment"]["comments"]
        comments.append({"id": str(900 + len(comments)), "author": {"account_id": "jira-bot"}, "body": args["comment"]})
        return {"id": comments[-1]["id"]}

    monkeypatch.setattr(planner, "call", post)
    mapping = planner.publish_repository_review(manifest_path, review_path)
    if repository_form == "placed":
        assert mapping == {"status": "skipped", "reason": "placement_confirmed"}
        assert not posted
        assert planner.read_state("RHCLOUD-101", "RHCLOUD-100") is None
    else:
        assert mapping["status"] == ("ready" if repository else "needs_input")
    posted.clear()

    store["RHCLOUD-102"]["fields"]["labels"].append("repo:project-kessel/insights-rbac")
    after_triage = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert after_triage["request_id"] == request["request_id"]
    assert after_triage["ticket_snapshot_hash"] == request["ticket_snapshot_hash"]

    # A tampered manifest parent is revalidated against the live control parent.
    manifest["parent_key"] = "RHCLOUD-102"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError, match="parent changed after preflight"):
        planner.publish(manifest_path)
    manifest.pop("parent_key")
    manifest_path.write_text(json.dumps(manifest))

    # Environment drift since the build changes the recomputed fingerprint.
    monkeypatch.setenv("BOT_PLANNER_DOCS_GLOB", "docs/*.md")
    with pytest.raises(RuntimeError, match="planner inputs changed"):
        planner.publish(manifest_path)
    monkeypatch.delenv("BOT_PLANNER_DOCS_GLOB", raising=False)

    # A tampered request fingerprint is rejected.
    manifest["request_id"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError, match="planner inputs changed"):
        planner.publish(manifest_path)
    manifest["request_id"] = request["request_id"]

    # So is a live Jira change after the plan was drafted.
    store["RHCLOUD-103"] = make_issue("RHCLOUD-103", parent="RHCLOUD-100", labels=["phase:01"])
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError, match="planner inputs changed"):
        planner.publish(manifest_path)
    del store["RHCLOUD-103"]

    # And a changed live parent.
    store["RHCLOUD-101"]["fields"]["parent"]["key"] = "RHCLOUD-999"
    with pytest.raises(RuntimeError, match="parent changed after preflight"):
        planner.publish(manifest_path)
    store["RHCLOUD-101"]["fields"]["parent"]["key"] = "RHCLOUD-100"

    # The sandbox publish requires the manifest parent key at all.
    manifest.pop("parent")
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises((ValueError, RuntimeError), match="parent"):
        planner.publish(manifest_path)
    manifest["parent"] = {"key": "RHCLOUD-100"}
    manifest_path.write_text(json.dumps(manifest))

    if repository_form == "configured":
        old_mapping_id = mapping["comment_id"]
        store["RHCLOUD-101"]["fields"]["description"] = "Updated project assessment and rollout contract"
        with pytest.raises(RuntimeError, match="planner inputs changed"):
            planner.publish(manifest_path)
        refreshed = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
        assert refreshed["request_id"] != request["request_id"]
        assert refreshed["plan_version"] == request["plan_version"]
        built = builder.build_context(
            refreshed, root=tmp_path / "refreshed-context", load_jira_document=load_jira_document,
        )
        manifest_path = Path(built["manifest"])
        manifest_path.with_name("plan.v1.yaml").write_text(json.dumps(plan))
        refreshed_mapping = planner.publish_repository_review(manifest_path, review_path)
        assert refreshed_mapping["comment_id"] != old_mapping_id
        assert f"Repository review input: {refreshed['request_id']}" in posted[0]["comment"]
        assert planner.publish_repository_review(manifest_path, review_path) == refreshed_mapping
        assert len(posted) == 1
        posted.clear()

        stale_input = refreshed["request_id"]
        refreshed_path = None

        def refresh_during_post(tool, args):
            nonlocal refreshed_path
            assert planner.read_state("RHCLOUD-101", "RHCLOUD-100")["data"]["status"] == "prepared"
            monkeypatch.setattr(planner, "call", post)
            store["RHCLOUD-101"]["fields"]["description"] = "New project assessment"
            refreshed = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
            rebuilt = builder.build_context(
                refreshed, root=tmp_path / "raced-context", load_jira_document=load_jira_document,
            )
            refreshed_path = Path(rebuilt["manifest"])
            refreshed_path.with_name("plan.v1.yaml").write_text(json.dumps(plan))
            planner.publish_repository_review(refreshed_path, review_path)
            return post(tool, args)

        monkeypatch.setattr(planner, "call", refresh_during_post)
        with pytest.raises(RuntimeError, match="cannot change within an existing plan version"):
            planner.publish(manifest_path)
        assert planner.read_state("RHCLOUD-101", "RHCLOUD-100")["data"]["status"] == "mapping"
        stale_body = posted[-1]["comment"]
        assert f"Planner publication input: {stale_input}" in stale_body
        manifest_path = refreshed_path
        posted.clear()

    result = planner.publish(manifest_path)
    assert result["status"] == "published"
    assert posted[0]["issue_key"] == "RHCLOUD-101"
    assert "Technical plan for RHCLOUD-100" in posted[0]["comment"]
    assert "**Technical design**\n\n- Update the configuration rule in one PR" in posted[0]["comment"]
    next_steps = posted[0]["comment"].split("### Possible next steps", 1)[1].split("**Commands**", 1)[0]
    assert "/coord triage all" in next_steps
    assert "/coord triage RHCLOUD-102" in next_steps
    assert "`/coord" not in next_steps
    assert "`implementation:" not in next_steps
    assert "`review:" not in next_steps
    assert ("Start with tickets that have blocking questions" in next_steps) is (repository is None)
    assert "**Implementation** defaults to `rbac-config`" in next_steps
    assert "**Review** defaults to `rbac-config-review`" in next_steps
    assert ("implementation: fullsend-implementation" in next_steps) is (repository_form == "fullsend")
    assert ("review: rbac-config-review, fullsend-review" in next_steps) is (repository_form == "fullsend")
    assert f"{coordinator.PLANNER_RECEIPT} 504" in posted[0]["comment"]
    saved = planner.read_state("RHCLOUD-101", "RHCLOUD-100")["data"]
    assert saved["status"] == "published"
    assert saved["plan"] == plan
    if repository_form == "placed":
        assert len(posted) == 1
        body = posted[0]["comment"]
        assert "Evidence or question" not in body
        assert body.count("GitHub authentication failed") == 1
        assert "runtime-proxy:8447" not in body
        assert "Bad credentials (HTTP 401)" not in body
        assert saved["repository_review"] is None
        store["RHCLOUD-101"]["fields"]["comment"]["comments"].append({
            "id": "999", "body": "/coord plan Check rollout", "author": {"account_id": "human"},
        })
        revised_plan = {**plan, "plan_version": 2}
        revised_request = planner.current_request("RHCLOUD-101", "999", "RHCLOUD-100")
        revised_context = builder.build_context(
            revised_request, root=tmp_path / "placed-replan", load_jira_document=load_jira_document,
        )
        revised_path = Path(revised_context["manifest"])
        revised_path.with_name("plan.v2.yaml").write_text(json.dumps(revised_plan))

        def fail_to_post(_tool, _args):
            raise RuntimeError("Jira unavailable")

        monkeypatch.setattr(planner, "call", fail_to_post)
        with pytest.raises(RuntimeError, match="Jira unavailable"):
            planner.publish(revised_path)
        prepared = planner.read_state("RHCLOUD-101", "RHCLOUD-100")["data"]
        assert prepared["status"] == "prepared"
        assert prepared["repository_review"] is None
        store["RHCLOUD-101"]["fields"]["description"] += " and monitoring"
        refreshed = planner.current_request("RHCLOUD-101", "999", "RHCLOUD-100")
        assert refreshed["request_id"] != revised_request["request_id"]
        refreshed_context = builder.build_context(
            refreshed, root=tmp_path / "placed-refresh", load_jira_document=load_jira_document,
        )
        refreshed_path = Path(refreshed_context["manifest"])
        refreshed_path.with_name("plan.v2.yaml").write_text(json.dumps(revised_plan))
        monkeypatch.setattr(planner, "call", post)
        assert planner.publish(refreshed_path)["status"] == "published"
        assert len(posted) == 2
        assert all("Repository mapping" not in item["comment"] for item in posted)
    if repository_form == "configured":
        store["RHCLOUD-101"]["fields"]["comment"]["comments"].append({
            "id": "999", "body": "/coord plan Check rollout", "author": {"account_id": "human"},
        })
        pending_request = planner.current_request("RHCLOUD-101", "999", "RHCLOUD-100")
        pending_context = builder.build_context(
            pending_request, root=tmp_path / "pending-context", load_jira_document=load_jira_document,
        )
        previous_mapping = planner.publish_repository_review(Path(pending_context["manifest"]), review_path)
        store["RHCLOUD-101"]["fields"]["description"] += " and monitoring"
        latest_request = planner.current_request("RHCLOUD-101", "999", "RHCLOUD-100")
        latest_context = builder.build_context(
            latest_request, root=tmp_path / "latest-context", load_jira_document=load_jira_document,
        )
        latest_mapping = planner.publish_repository_review(Path(latest_context["manifest"]), review_path)
        assert latest_mapping["comment_id"] != previous_mapping["comment_id"]
        after = planner.read_state("RHCLOUD-101", "RHCLOUD-100")["data"]
        pending = after.pop("pending_repository_review")
        assert pending["request_id"] == latest_request["request_id"]
        assert pending["plan_version"] == 2
        assert after == {key: value for key, value in saved.items() if key != "pending_repository_review"}
    if repository is None:
        assert "Questions (blocking)" in posted[0]["comment"]
        assert "[RHCLOUD-102](https://jira.example/browse/RHCLOUD-102)" in posted[0]["comment"]
        invalid = {**saved, "plan": {**plan, "questions": []}}
        state = importlib.import_module("planner_task_document_state")
        with pytest.raises(state.TaskDocumentError, match="routing needs a configured repository"):
            state.validate_state(invalid, "RHCLOUD-101", "RHCLOUD-100")
    if repository_form == "null":
        store["RHCLOUD-101"]["fields"]["comment"]["comments"].extend([
            {"id": "990", "body": "answer Q-1: The configuration team owns it", "author": {"account_id": "human"}},
            {"id": "991", "body": "/coord plan Incorporate the answer", "author": {"account_id": "human"}},
        ])
        revised = planner.current_request("RHCLOUD-101", "991", "RHCLOUD-100")
        assert revised["answers"][0]["comment_id"] == "990"
        assert revised["prior_questions"][0]["id"] == "Q-1"
        revised_context = builder.build_context(
            revised, root=tmp_path / "prepared-context", load_jira_document=load_jira_document,
        )
        revised_path = Path(revised_context["manifest"])
        planner.publish_repository_review(revised_path, review_path)
        revised_path.with_name("plan.v2.yaml").write_text(json.dumps({**plan, "plan_version": 2}))

        def post_failure(_tool, _args):
            raise RuntimeError("Jira unavailable during publication")

        monkeypatch.setattr(planner, "call", post_failure)
        with pytest.raises(RuntimeError, match="Jira unavailable during publication"):
            planner.publish(revised_path)
        assert planner.read_state("RHCLOUD-101", "RHCLOUD-100")["data"]["status"] == "prepared"
        retried = planner.current_request("RHCLOUD-101", "991", "RHCLOUD-100")
        assert retried["answers"] == revised["answers"]
        assert retried["prior_questions"] == revised["prior_questions"]
        assert retried["request_id"] == revised["request_id"]
        monkeypatch.setattr(planner, "call", post)
        assert planner.publish(revised_path)["status"] == "published"



@pytest.mark.parametrize("newer_first", [False, True], ids=["receipt-first", "newer-command-first"])
def test_build_recovers_posted_plan_after_input_changes(planner, coordinator, jira, monkeypatch, capsys, newer_first):
    store, _ = jira
    control_key, parent_key = "RHCLOUD-101", "RHCLOUD-100"
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    del store["RHCLOUD-102"]
    request = planner.current_request(control_key, "504", parent_key)
    prepared = {
        "schema_version": 1, "task_key": control_key, "control_key": control_key, "parent_key": parent_key,
        "request_comment_id": "504", "published_comment_id": None, "publication_input": request["request_id"],
        "status": "prepared", "plan_version": 1, "input_snapshot_hash": request["ticket_snapshot_hash"],
        "ticket_snapshot": request["ticket_snapshot"],
        "validation_manifest": planner.planner_validation_manifest({**request, "context_available": False}),
        "repository_review": None, "previous_repository_review": None, "pending_repository_review": None,
        "plan": {
            "schema_version": 1, "plan_version": 1, "epic_key": parent_key,
            "input_snapshot_hash": request["ticket_snapshot_hash"],
            "project_goal": "Clarify the rollout", "technical_design": "Confirm scope before planning execution",
            "criteria": [], "tickets": [], "diff": [], "assumptions": [], "questions": [
                {"id": "Q-1", "question": "What is the rollout scope?", "ticket_ids": []},
            ],
        },
    }
    planner.store_state(control_key, prepared)
    control = store[control_key]["fields"]
    control["description"] = "Rollout scope changed after preparation"
    receipt = {
        "id": "602" if newer_first else "601", "author": {"account_id": "jira-bot"},
        "body": (f"{coordinator.PLANNER_HEADING} for {parent_key}\n\n"
                 f"{coordinator.PLANNER_PUBLICATION_INPUT} {request['request_id']}\n"
                 f"{coordinator.PLANNER_RECEIPT} 504"),
    }
    newer = {
        "id": "601" if newer_first else "603", "author": {"account_id": "human"},
        "body": "/coord plan revised scope",
    }
    answer = {"id": "602", "author": {"account_id": "human"}, "body": "answer Q-1: Start with canaries"}
    control["comment"]["comments"].extend([
        {**receipt, "id": "598", "body": receipt["body"].replace(request["request_id"], "0" * 64)},
        {**receipt, "id": "599", "author": {"account_id": "human"}},
        {**answer, "id": "600"},  # Predates the plan and must not count as an answer.
        *([newer, receipt] if newer_first else [receipt, answer, newer]),
    ])
    builder = importlib.import_module("build_planner_context")
    with monkeypatch.context() as recovery:
        recovery.setattr(builder, "build_context", lambda *args, **kwargs: pytest.fail("Recovery rebuilt context"))
        recovery.setattr(planner, "call", lambda *args: pytest.fail("Recovery posted to Jira again"))
        recovery.setattr(sys, "argv", ["planner.py", "build", control_key, "504", parent_key])
        planner.main()
    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["recovered"], result["comment_id"]) == ("published", True, receipt["id"])
    state = planner.read_state(control_key, parent_key)["data"]
    assert state == {**prepared, "status": "published", "published_comment_id": receipt["id"]}

    following = planner.current_request(control_key, newer["id"], parent_key)
    assert following["plan_version"] == 2
    assert following["control"]["description"] == control["description"]
    assert following["prior_questions"] == prepared["plan"]["questions"]
    assert following["answers"] == ([] if newer_first else [
        {"question_id": "Q-1", "answer": "Start with canaries", "comment_id": answer["id"]},
    ])


@pytest.mark.parametrize("corrected", [False, True], ids=["shared-comment", "later-correction"])
def test_planner_collects_and_validates_batched_answers(
    planner, coordinator, jira, monkeypatch, corrected,
):
    store, _ = jira
    control_key, parent_key = "RHCLOUD-101", "RHCLOUD-100"
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    del store["RHCLOUD-102"]
    human = {"account_id": "human"}
    bot = {"account_id": "jira-bot"}
    comments = store[control_key]["fields"]["comment"]["comments"]
    comments.extend([
        {"id": "506", "author": human, "body": (
            "answer Q-2: Keep docs brief.\nanswer Q-3: Document the contract.\n"
            "Q-6: We might do it soon.\nQ-7: Not yet asked."
        )},
        {"id": "508", "author": human, "body": "answer Q-4: Uncited answer from before the prior plan.\nQ-6: Also uncited."},
        {"id": "509", "author": human, "body": "/coord plan"},
        {"id": "510", "author": bot, "body": (
            f"{coordinator.PLANNER_HEADING} for {parent_key}\n\n{coordinator.PLANNER_RECEIPT} 509"
        )},
        {"id": "511", "author": human, "body": {
            "type": "doc", "version": 1, "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "answer Q-4: Start with canaries."}]},
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "Use staging first."},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "Q-5: Keep the walkthrough."},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "answer Q-99: Unknown question."},
                ]},
            ],
        }},
        {"id": "512", "author": bot, "body": "answer Q-7: Ignore bot answers."},
        {"id": "513", "author": human, "body": "Thanks.\nQ-5: This is not an answer command."},
    ])
    if corrected:
        comments.append({"id": "514", "author": human, "body": (
            "answer Q-4: Start in development.\nQ-6: Start the rollout Friday."
        )})
    comments.append({"id": "515", "author": human, "body": "/coord plan"})
    monkeypatch.setattr(planner, "read_state", lambda *_args: {"data": {
        "status": "published", "plan_version": 2, "request_comment_id": "509",
        "published_comment_id": "510", "repository_review": None,
        "plan": {"questions": [{"id": f"Q-{n}"} for n in (3, 4, 5, 6, 7)]},
        "validation_manifest": {
            "prior_questions": [{"id": f"Q-{n}"} for n in (2, 3, 4, 5, 6)],
            "answers": [
                {"question_id": "Q-2", "comment_id": "506", "answer": "Keep docs brief."},
                {"question_id": "Q-6", "comment_id": "506", "answer": "We might do it soon."},
            ],
        },
    }})

    request = planner.current_request(control_key, "515", parent_key)
    expected_answers = [
        {"question_id": "Q-3", "answer": "Document the contract.", "comment_id": "506"},
        {"question_id": "Q-4", "answer": "Start with canaries.\nUse staging first.", "comment_id": "511"},
        {"question_id": "Q-5", "answer": "Keep the walkthrough.", "comment_id": "511"},
    ]
    if corrected:
        expected_answers[1] = {
            "question_id": "Q-4", "answer": "Start in development.", "comment_id": "514",
        }
        expected_answers.append({
            "question_id": "Q-6", "answer": "Start the rollout Friday.", "comment_id": "514",
        })
    assert request["answers"] == expected_answers

    draft = {
        "schema_version": 1,
        "plan_version": request["plan_version"],
        "epic_key": parent_key,
        "input_snapshot_hash": request["ticket_snapshot_hash"],
        "project_goal": "Clarify the rollout",
        "technical_design": "Confirm scope before planning execution",
        "criteria": [], "tickets": [], "diff": [], "assumptions": [],
        "questions": [
            *([] if corrected else [{"id": "Q-6", "question": "When is the rollout?", "ticket_ids": []}]),
            {"id": "Q-7", "question": "Who owns the rollout?", "ticket_ids": []},
        ],
        "question_resolutions": [
            {
                "question_id": answer["question_id"], "answer_comment_id": answer["comment_id"],
                "decision": "confirmed", "summary": answer["answer"],
            }
            for answer in expected_answers
        ],
    }
    manifest = {**request, "context_available": False}
    assert planner.validate_plan(draft, manifest) == []
    if corrected:
        draft["question_resolutions"][1]["answer_comment_id"] = "511"
        assert planner.validate_plan(draft, manifest) == ["Q-4 does not cite the current human answer"]
        return

    stale_citation = {
        **draft,
        "questions": [item for item in draft["questions"] if item["id"] != "Q-6"],
        "question_resolutions": [
            *draft["question_resolutions"],
            {"question_id": "Q-6", "answer_comment_id": "506", "decision": "confirmed",
             "summary": "We might do it soon."},
        ],
    }
    assert planner.validate_plan(stale_citation, manifest) == ["Q-6 does not cite the current human answer"]

    # Citing the recovered Q-3 sibling in the next manifest must not replay Q-6.
    comments.extend([
        {"id": "516", "author": bot, "body": (
            f"{coordinator.PLANNER_HEADING} for {parent_key}\n\n{coordinator.PLANNER_RECEIPT} 515"
        )},
        {"id": "517", "author": human, "body": "/coord plan"},
    ])
    monkeypatch.setattr(planner, "read_state", lambda *_args: {"data": {
        "status": "published", "plan_version": request["plan_version"], "request_comment_id": "515",
        "published_comment_id": "516", "repository_review": None, "plan": draft,
        "validation_manifest": planner.planner_validation_manifest(manifest),
    }})
    following = planner.current_request(control_key, "517", parent_key)
    carried_ids = {
        record["resolution"]["question_id"] for record in following["carried_question_resolutions"]
    }
    assert carried_ids == {"Q-3", "Q-4", "Q-5"}
    assert {question["id"] for question in following["prior_questions"]} - carried_ids == {"Q-6", "Q-7"}
    assert following["answers"] == []


def test_legacy_build_to_publish_context_gap(planner, coordinator, jira, monkeypatch, tmp_path):
    store, _ = jira
    # No Jira brief, same-Team tickets, repo labels, or declarations yields a
    # question-only draft rather than stopping the planner.
    store["RHCLOUD-100"]["fields"]["labels"] = []
    store["RHCLOUD-100"]["fields"]["description"] = ""
    store.pop("RHCLOUD-102")
    monkeypatch.setenv("BOT_PLANNER_DOCS_BASE_URL", "https://gitlab.example.com/team/docs/")
    builder = importlib.import_module("build_planner_context")

    request = planner.current_request("RHCLOUD-101", "504")
    assert request["docs_base"] == "https://gitlab.example.com/team/docs/"
    built = builder.build_context(
        request, root=tmp_path / "planner-context", load_jira_document=planner.load_jira_document,
    )
    assert built["status"] == "context_missing"
    manifest_path = Path(built["manifest"])
    manifest = json.loads(manifest_path.read_text())
    plan = {
        "schema_version": 1,
        "plan_version": manifest["plan_version"],
        "epic_key": manifest["parent"]["key"],
        "input_snapshot_hash": manifest["ticket_snapshot_hash"],
        "project_goal": "Clarify the requested outcome before implementation.",
        "technical_design": "No implementation design is proposed until scope and repository are known.",
        "criteria": [],
        "tickets": [],
        "questions": [{"id": "Q-1", "question": "What outcome and acceptance criteria should this project deliver?", "ticket_ids": []}],
        "assumptions": [],
        "diff": [],
    }
    manifest_path.with_name("plan.v1.yaml").write_text(json.dumps(plan))

    posted = []
    monkeypatch.setattr(planner, "call", lambda tool, args: posted.append(args) or {"id": "901"})
    monkeypatch.setattr(planner, "require_repository_review", lambda *_args: None)
    result = planner.publish(manifest_path)
    assert result["status"] == "published"
    assert "Technical plan for RHCLOUD-100" in posted[0]["comment"]
    assert "Questions (blocking)" in posted[0]["comment"]
    assert "[RHCLOUD-100](https://jira.example/browse/RHCLOUD-100)" in posted[0]["comment"]
    assert "Context required" not in posted[0]["comment"]
    assert f"{coordinator.PLANNER_RECEIPT} 504" in posted[0]["comment"]


def test_plan_validator_accepts_proposed_work_with_empty_ticket_inventory(planner):
    contract = importlib.import_module("plan_contract")
    manifest = {
        "plan_version": 1,
        "parent": {"key": "RHCLOUD-100"},
        "ticket_snapshot_hash": "empty-inventory-hash",
        "implementation_tickets": [],
        "available_repositories": ["rbac-config"],
        "context_available": True,
    }
    plan = {
        "schema_version": 1,
        "plan_version": 1,
        "epic_key": "RHCLOUD-100",
        "input_snapshot_hash": "empty-inventory-hash",
        "project_goal": "Add the requested RBAC endpoint behavior.",
        "technical_design": "Implement the endpoint in the RBAC management API.",
        "criteria": [{
            "id": "AC-1",
            "text": "The requested endpoint behavior is available.",
            "origin": "explicit",
            "status": "gap",
        }],
        "tickets": [{
            "id": "P-1",
            "action": "create",
            "summary": "Implement the endpoint behavior",
            "description": "Add the requested endpoint behavior to the management API.",
            "definition_of_done": ["The endpoint behavior is implemented."],
            "verification": ["Run the focused management API checks."],
            "touched_modules": ["rbac.management"],
            "dependencies": [],
            "routing": {"lane": "agent", "repository": "rbac-config"},
            "criterion_ids": ["AC-1"],
            "readiness": {
                "clear_goal": True,
                "verifiable_done": True,
                "one_pr_scope": True,
                "touched_modules_known": True,
                "dependencies_known": True,
            },
        }],
        "questions": [],
        "assumptions": [],
        "diff": [{
            "id": "D1",
            "ticket_id": "P-1",
            "operation": "create",
            "summary": "Create endpoint implementation ticket",
        }],
    }

    assert contract.validate_plan(plan, manifest) == []
    plan["parking"] = [{"ticket_id": "P-1", "reasons": [{"type": "manual", "text": "not in context"}]}]
    assert any("parking list does not match" in error for error in contract.validate_plan(plan, manifest))
    plan.pop("parking")
    manifest["incremental_plan_guard"] = {
        "mode": "incremental", "baseline_ticket_ids": [], "allowed_ticket_ids": [],
        "baseline_ticket_hashes_without_phase": {}, "baseline_criteria": {},
        "allowed_criterion_ids": [], "max_new_tickets": 1, "actions": [],
    }
    assert contract.validate_plan(plan, manifest) == []
    plan["tickets"].append({
        **plan["tickets"][0], "id": "P-2", "touched_modules": ["rbac.other"],
    })
    plan["diff"].append({
        "id": "D2", "ticket_id": "P-2", "operation": "create", "summary": "Extra proposal",
    })
    assert any("more proposals than the accepted actions allow" in error
               for error in contract.validate_plan(plan, manifest))
    plan["tickets"].pop()
    plan["diff"].pop()
    manifest.pop("incremental_plan_guard")
    plan["questions"] = [{
        "id": "Q-1", "question": "Which endpoint behavior is approved?",
        "scope": "tickets", "ticket_ids": ["P-1"],
    }]
    plan["criteria"][0]["status"] = "deferred"
    plan["parking"] = [{"ticket_id": "P-1", "reasons": [{"type": "question", "question_ids": ["Q-1"]}]}]
    assert contract.validate_plan(plan, manifest) == []
    # R-B5: a parked ticket may not rest its human lane on the open question; it
    # must state the agent/human lane it will have after unparking.
    plan["tickets"][0]["routing"] = {"lane": "human", "reason": "Waiting on Q-1"}
    assert any("human routing cannot rest on an open question" in error
               for error in contract.validate_plan(plan, manifest))
    plan["tickets"][0]["routing"] = {"lane": "agent", "repository": "rbac-config"}
    assert contract.validate_plan(plan, manifest) == []
    rendered = contract.render_approval_sections(plan, manifest)
    assert "Q-1" in rendered and "applies to named tickets" in rendered
    plan["questions"][0]["ticket_ids"] = []
    assert any("scope tickets must name at least one ticket_id" in error
               for error in contract.validate_plan(plan, manifest))
    plan["questions"][0]["ticket_ids"] = ["P-1"]
    plan["questions"][0]["scope"] = "project"
    assert any("scope must be tickets or epic" in error
               for error in contract.validate_plan(plan, manifest))
    plan["questions"][0].pop("scope")
    plan["criteria"][0]["status"] = "gap"
    plan["parking"] = []
    assert contract.validate_plan(plan, manifest) == []  # Older plans default to Epic scope.
    plan["questions"] = []
    rendered = contract.render_approval_sections(plan, manifest)
    assert "## Proposed changes" in rendered
    assert "Use the change IDs to select what to approve." in rendered
    assert "**D1** `create` `P-1`" in rendered
    placed_manifest = {
        **manifest, "placement_required": True, "control_team_id": "access",
        "placement_teams": {"rbac-config": {"access": "Console - Access", "other": "Other Team"}},
    }
    assert any("routing.team_id" in error for error in contract.validate_plan(plan, placed_manifest))
    plan["tickets"][0]["routing"]["team_id"] = "other"
    assert contract.validate_plan(plan, placed_manifest)
    plan["tickets"][0]["routing"]["team_id"] = "access"
    assert contract.validate_plan(plan, placed_manifest) == []
    rendered = contract.render_approval_sections(plan, placed_manifest)
    assert "**D1** `create` `P-1` — Create endpoint implementation ticket · Team **Console - Access** · Repository `rbac-config`" in rendered
    del plan["tickets"][0]["routing"]["team_id"]
    retained = {
        "id": "RHCLOUD-103",
        "action": "keep",
        "summary": "Administrative record",
        "description": "Retain for reference.",
        "routing": {"lane": "excluded", "reason": "A human requested retention outside execution."},
        "criterion_ids": [],
        "dependencies": [],
    }
    legacy_question = {
        "id": "Q-2",
        "question": "Retain and ignore RHCLOUD-103. Should the workflow maintainer add exclusion support?",
        "ticket_ids": ["RHCLOUD-103"],
    }
    retained_plan = {**plan, "tickets": [*plan["tickets"], retained]}
    retained_manifest = {
        **manifest,
        "implementation_tickets": [{"key": retained["id"]}],
        "prior_questions": [legacy_question],
    }
    assert contract.validate_plan(retained_plan, retained_manifest) == []
    assert retained["id"] not in contract.compatibility_assignments(retained_plan, {retained["id"]})
    assert "Retained on the Epic outside execution" in contract.render_approval_sections(retained_plan)
    retained_plan["tickets"][0]["dependencies"] = [retained["id"]]
    assert any("excluded from execution" in error for error in contract.validate_plan(retained_plan, retained_manifest))
    retained_plan["tickets"][0]["dependencies"] = []
    product_question = {**legacy_question, "question": "Should RHCLOUD-103 be visible to customers?"}
    assert any("must remain open" in error for error in contract.validate_plan(
        retained_plan, {**retained_manifest, "prior_questions": [product_question]},
    ))

    for number in range(2, 6):
        plan["tickets"].append({
            **plan["tickets"][0], "id": f"P-{number}", "touched_modules": [f"rbac.module{number}"],
        })
        plan["diff"].append({**plan["diff"][0], "id": f"D{number}", "ticket_id": f"P-{number}"})
    assert contract.validate_plan(plan, manifest) == []
    assert "| phase:01 | rbac-config | P-1, P-2, P-3, P-4, P-5 |" in contract.render_approval_sections(plan)

    plan["tickets"][-1]["dependencies"] = ["P-1", "P-2", "P-3", "P-4"]
    assert contract.validate_plan(plan, manifest) == []
    assert "| phase:02 | rbac-config | P-5 |" in contract.render_approval_sections(plan)


def test_parking_reasons_include_ticket_questions_external_blockers_and_transitive_dependents(planner):
    contract = importlib.import_module("plan_contract")
    plan = {
        "questions": [{"id": "Q-2", "scope": "tickets", "ticket_ids": ["RHCLOUD-102"]}],
        "tickets": [
            {"id": "RHCLOUD-102", "action": "keep", "dependencies": [],
             "routing": {"lane": "human"}},
            {"id": "RHCLOUD-103", "action": "keep", "dependencies": ["RHCLOUD-102"],
             "routing": {"lane": "human"}},
            {"id": "RHCLOUD-104", "action": "keep", "dependencies": [],
             "routing": {"lane": "human"}},
        ],
    }
    manifest = {
        "implementation_tickets": [
            {"key": "RHCLOUD-102"}, {"key": "RHCLOUD-103"}, {"key": "RHCLOUD-104"},
        ],
        "external_dependencies": {
            "RHCLOUD-104": [
                {"key": "RHCLOUD-900", "status": "In Progress", "in_epic": False},
                {"key": "RHCLOUD-901", "status": "Done", "in_epic": False},
            ],
        },
    }

    assert contract.expected_parking(plan, manifest) == [
        {"ticket_id": "RHCLOUD-102", "reasons": [{"type": "question", "question_ids": ["Q-2"]}]},
        {"ticket_id": "RHCLOUD-103", "reasons": [{"type": "dependent_of", "ticket_ids": ["RHCLOUD-102"]}]},
        {"ticket_id": "RHCLOUD-104", "reasons": [{
            "type": "external_dependency", "blocker_key": "RHCLOUD-900",
            "status": "In Progress", "in_epic": False,
        }]},
    ]


def test_parking_detects_missing_team_route_and_records_manual_reason(planner):
    contract = importlib.import_module("plan_contract")
    plan = {"questions": [], "tickets": [
        {"id": "RHCLOUD-102", "action": "keep", "dependencies": [],
         "routing": {"lane": "agent", "repository": "restricted-repo"}},
        {"id": "RHCLOUD-103", "action": "keep", "dependencies": [],
         "routing": {"lane": "human", "reason": "Human review"}},
    ]}
    manifest = {
        "control_team_id": "access-team",
        "implementation_tickets": [
            {"key": "RHCLOUD-102", "team_id": "access-team", "assignee": None},
            {"key": "RHCLOUD-103", "team_id": "access-team"},
        ],
        "agent_routes": {},
        "manual_parking": [{
            "ticket_id": "RHCLOUD-103", "text": "Waiting for owner decision.",
            "author": "Reviewer", "source_comment_id": "501",
        }],
    }

    assert contract.expected_parking(plan, manifest) == [
        {"ticket_id": "RHCLOUD-102", "reasons": [{
            "type": "no_implementation_agent", "repository": "restricted-repo", "team": "access-team",
        }]},
        {"ticket_id": "RHCLOUD-103", "reasons": [{
            "type": "manual", "text": "Waiting for owner decision.",
            "author": "Reviewer", "source_comment_id": "501",
        }]},
    ]


def test_approval_comment_renders_parked_on_approval_for_every_reason_type(planner):
    # R-B6: the planner approval comment shows a "Parked on approval" section,
    # before "Proposed changes", rendering each parking reason human-readably.
    contract = importlib.import_module("plan_contract")
    plan = {
        "questions": [], "criteria": [], "diff": [],
        "tickets": [
            {"id": "RHCLOUD-102", "action": "keep", "summary": "Open question work",
             "routing": {"lane": "agent"}, "criterion_ids": [], "dependencies": []},
            {"id": "RHCLOUD-103", "action": "keep", "summary": "Downstream of 102",
             "routing": {"lane": "agent"}, "criterion_ids": [], "dependencies": []},
            {"id": "RHCLOUD-104", "action": "keep", "summary": "Blocked and unrouted",
             "routing": {"lane": "agent"}, "criterion_ids": [], "dependencies": []},
            {"id": "RHCLOUD-105", "action": "keep", "summary": "Manually parked",
             "routing": {"lane": "human"}, "criterion_ids": [], "dependencies": []},
        ],
        "parking": [
            {"ticket_id": "RHCLOUD-102", "reasons": [
                {"type": "question", "question_ids": ["Q-1", "Q-3"]}]},
            {"ticket_id": "RHCLOUD-103", "reasons": [
                {"type": "dependent_of", "ticket_ids": ["RHCLOUD-102"]}]},
            {"ticket_id": "RHCLOUD-104", "reasons": [
                {"type": "external_dependency", "blocker_key": "RHCLOUD-900",
                 "status": "In Progress", "in_epic": False},
                {"type": "no_implementation_agent", "repository": "restricted-repo",
                 "team": "access-team"}]},
            {"ticket_id": "RHCLOUD-105", "reasons": [
                {"type": "manual", "text": "Waiting for owner decision.",
                 "author": "Reviewer", "source_comment_id": "501"}]},
        ],
    }
    rendered = contract.render_approval_sections(plan, {})
    assert rendered.index("## Parked on approval") < rendered.index("## Proposed changes")
    assert "- **RHCLOUD-102** — Open question work · open questions Q-1, Q-3" in rendered
    assert "- **RHCLOUD-103** — Downstream of 102 · (dependent of RHCLOUD-102)" in rendered
    assert ("- **RHCLOUD-104** — Blocked and unrouted · blocked by RHCLOUD-900 (In Progress); "
            "no implementation route for restricted-repo on Team access-team") in rendered
    assert "- **RHCLOUD-105** — Manually parked · Waiting for owner decision." in rendered

    plan["parking"] = []
    assert "## Parked on approval" not in contract.render_approval_sections(plan, {})


def _single_ticket_parked_plan():
    """A valid plan with P-1 parked on an open ticket-scoped question Q-1."""
    manifest = {
        "plan_version": 1,
        "parent": {"key": "RHCLOUD-100"},
        "ticket_snapshot_hash": "empty-inventory-hash",
        "implementation_tickets": [],
        "available_repositories": ["rbac-config"],
        "context_available": True,
    }
    plan = {
        "schema_version": 1, "plan_version": 1, "epic_key": "RHCLOUD-100",
        "input_snapshot_hash": "empty-inventory-hash",
        "project_goal": "Add the requested RBAC endpoint behavior.",
        "technical_design": "Implement the endpoint in the RBAC management API.",
        "criteria": [{
            "id": "AC-1", "text": "The requested endpoint behavior is available.",
            "origin": "explicit", "status": "deferred",
        }],
        "tickets": [{
            "id": "P-1", "action": "create", "summary": "Implement the endpoint behavior",
            "description": "Add the requested endpoint behavior to the management API.",
            "definition_of_done": ["The endpoint behavior is implemented."],
            "verification": ["Run the focused management API checks."],
            "touched_modules": ["rbac.management"], "dependencies": [],
            "routing": {"lane": "agent", "repository": "rbac-config"},
            "criterion_ids": ["AC-1"],
            "readiness": {
                "clear_goal": True, "verifiable_done": True, "one_pr_scope": True,
                "touched_modules_known": True, "dependencies_known": True,
            },
        }],
        "questions": [{
            "id": "Q-1", "question": "Which endpoint behavior is approved?",
            "scope": "tickets", "ticket_ids": ["P-1"],
        }],
        "assumptions": [],
        "diff": [{
            "id": "D1", "ticket_id": "P-1", "operation": "create",
            "summary": "Create endpoint implementation ticket",
        }],
        "parking": [{"ticket_id": "P-1", "reasons": [{"type": "question", "question_ids": ["Q-1"]}]}],
    }
    return plan, manifest


def test_tickets_scoped_question_requires_a_non_empty_ticket_ids(planner):
    # R-A2: a scope:tickets question with no ticket_ids is rejected.
    contract = importlib.import_module("plan_contract")
    plan, manifest = _single_ticket_parked_plan()
    assert contract.validate_plan(plan, manifest) == []
    plan["questions"][0]["ticket_ids"] = []
    assert any("with scope tickets must name at least one ticket_id" in error
               for error in contract.validate_plan(plan, manifest))


def test_parked_human_lane_cannot_rest_on_an_open_question(planner):
    # R-B5: a parked ticket's human lane may not rest only on an open question;
    # it must state the lane it will have after unparking.
    contract = importlib.import_module("plan_contract")
    plan, manifest = _single_ticket_parked_plan()
    plan["tickets"][0]["routing"] = {"lane": "human", "reason": "Waiting on Q-1"}
    assert any("human routing cannot rest on an open question" in error
               for error in contract.validate_plan(plan, manifest))
    plan["tickets"][0]["routing"] = {"lane": "agent", "repository": "rbac-config"}
    assert contract.validate_plan(plan, manifest) == []


def test_coverage_only_by_parked_tickets_must_be_deferred(planner):
    # R-D3: a criterion covered only by parked tickets must be marked deferred.
    contract = importlib.import_module("plan_contract")
    plan, manifest = _single_ticket_parked_plan()
    assert contract.validate_plan(plan, manifest) == []
    plan["criteria"][0]["status"] = "covered"
    assert any("is covered only by parked tickets and must be marked deferred" in error
               for error in contract.validate_plan(plan, manifest))


def test_legacy_request_uses_deployment_settings_and_checks_parent(planner, jira, monkeypatch):
    _, tmp_path = jira
    settings_path(tmp_path).write_text(json.dumps({**legacy_settings(), "docs_base": "https://github.com/ignored/docs"}))
    monkeypatch.setenv("BOT_PLANNER_DOCS_BASE_URL", "https://gitlab.example.com/team/docs/")
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert request["docs_base"] == "https://gitlab.example.com/team/docs/"
    with pytest.raises(RuntimeError, match="parent changed after preflight"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-999")
    with pytest.raises(RuntimeError, match="removed or changed"):
        planner.current_request("RHCLOUD-101", "507")


def test_cli_build_receives_exact_preflight_payload(planner, jira, monkeypatch, capsys):
    store, tmp_path = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    payload = {"planner": {"control_key": "RHCLOUD-101", "comment_id": "504", "parent_key": "RHCLOUD-100"}}
    captured = []
    monkeypatch.setattr(
        planner, "current_request",
        lambda control_key, comment_id, preflight_parent=None, *, recover_publication=False: captured.append(
            (control_key, comment_id, preflight_parent, recover_publication)
        ) or {"control_key": control_key, "comment_id": comment_id},
    )
    stub = types.ModuleType("build_planner_context")
    stub.build_context = lambda request, load_jira_document=None: {
        "status": "context_ready", "manifest": "m.json", "warnings": [],
    }
    monkeypatch.setitem(sys.modules, "build_planner_context", stub)

    entry = payload["planner"]
    monkeypatch.setattr(sys, "argv", [
        "planner.py", "build", entry["control_key"], entry["comment_id"], entry["parent_key"],
    ])
    planner.main()
    assert captured == [(entry["control_key"], entry["comment_id"], entry["parent_key"], True)]
    assert json.loads(capsys.readouterr().out)["status"] == "context_ready"

    # The legacy two-argument invocation still passes no parent key.
    monkeypatch.delenv("REHOR_INPUT_SOURCE", raising=False)
    monkeypatch.setattr(sys, "argv", ["planner.py", "build", "RHCLOUD-101", "504"])
    planner.main()
    assert captured[-1] == ("RHCLOUD-101", "504", None, True)


def test_cli_build_leaves_pending_placement_quiet(planner, monkeypatch, capsys):
    def waiting(*args, **kwargs):
        raise planner.placement.PlacementConfirmationPending("Waiting for confirmation")

    monkeypatch.setattr(planner, "current_request", waiting)
    monkeypatch.setattr(sys, "argv", ["planner.py", "build", "RHCLOUD-101", "504", "RHCLOUD-100"])
    planner.main()
    output = capsys.readouterr()
    assert json.loads(output.out) == {"status": "waiting_for_placement"}
    assert output.err == ""


def test_cli_build_rejects_wrong_argument_shapes(planner, jira, monkeypatch, capsys):
    store, tmp_path = jira
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setattr(sys, "argv", ["planner.py", "build", "RHCLOUD-101", "504"])
    with pytest.raises(SystemExit):
        planner.main()
    assert "parent_key" in capsys.readouterr().err

    monkeypatch.delenv("REHOR_INPUT_SOURCE", raising=False)
    monkeypatch.setattr(sys, "argv", ["planner.py", "build", "RHCLOUD-101", "504", "RHCLOUD-999"])
    with pytest.raises(SystemExit):
        planner.main()
    assert "parent changed after preflight" in capsys.readouterr().err


def test_planner_validates_framework_route_when_control_has_no_team(planner, jira, monkeypatch):
    store, _ = jira
    chrome = store["RHCLOUD-102"]
    chrome["fields"][TEAM_FIELD] = {"id": "ae9633ff-0523-49b5-b99b-16342fc5a327"}
    chrome["fields"]["labels"] = ["repo:insights-chrome"]
    store["RHCLOUD-101"]["fields"][TEAM_FIELD] = None
    monkeypatch.setattr(planner.placement, "enabled", lambda: True)
    monkeypatch.setattr(planner.placement, "require_accepted", lambda *_args: {
        "rows": {chrome["key"]: {"team": "ae9633ff-0523-49b5-b99b-16342fc5a327", "repos": ["insights-chrome"]}},
        "split_recommendations": {},
    })
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert request["agent_routes"]["insights-chrome"]["agent"] == "framework-config"
    route = {"lane": "agent", "repository": "insights-chrome", "agent": "framework-config"}
    plan = {
        "schema_version": 1, "plan_version": 1, "epic_key": "RHCLOUD-100",
        "input_snapshot_hash": request["ticket_snapshot_hash"],
        "project_goal": "Publish Chrome guidance", "technical_design": "Write a short document",
        "criteria": [{"id": "AC-1", "text": "Publish the document", "origin": "explicit", "status": "covered"}],
        "tickets": [{
            "id": chrome["key"], "action": "keep", "summary": "Publish the document",
            "description": "Describe the Chrome contract", "criterion_ids": ["AC-1"],
            "definition_of_done": ["The contract is documented."], "verification": ["Read the document."],
            "touched_modules": ["docs"], "dependencies": [], "routing": route,
            "readiness": {
                "clear_goal": True, "verifiable_done": True, "one_pr_scope": True,
                "touched_modules_known": True, "dependencies_known": True,
            },
        }],
        "questions": [], "diff": [],
    }
    assert planner.validate_plan(plan, planner.planner_validation_manifest(request)) == []
    manifest = planner.planner_validation_manifest(request)
    manifest["implementation_tickets"][0]["team_id"] = TEAM_ID
    plan["criteria"][0]["status"] = "deferred"
    plan["parking"] = [{
        "ticket_id": "RHCLOUD-102",
        "reasons": [{"type": "no_implementation_agent", "repository": "insights-chrome", "team": TEAM_ID}],
    }]
    assert planner.validate_plan(plan, manifest) == [
        "RHCLOUD-102 requires its Jira Team's configured delegation for insights-chrome",
    ]
    route["agent"] = "rbac-config"
    manifest = planner.planner_validation_manifest(request)
    contract = importlib.import_module("plan_contract")
    plan["parking"] = contract.expected_parking(plan, manifest)
    plan["criteria"][0]["status"] = "deferred" if plan["parking"] else "covered"
    errors = planner.validate_plan(plan, manifest)
    assert [
        "RHCLOUD-102 requires its Jira Team's configured delegation for insights-chrome",
    ][0] in errors
    assert not any("parking list does not match" in error for error in errors)
    chrome["fields"][TEAM_FIELD] = {"id": TEAM_ID}
    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    assert request["implementation_tickets"][0]["team_id"] == TEAM_ID
    assert any("delegation" in error for error in planner.validate_plan(plan, planner.planner_validation_manifest(request)))


@pytest.mark.parametrize("change", ["unchanged", "new-answer", "reopen", "removed-criterion", "control-ticket"])
def test_replan_can_preserve_or_reopen_a_published_resolution(
    planner, coordinator, jira, monkeypatch, tmp_path, change,
):
    store, _ = jira
    control, parent = "RHCLOUD-101", "RHCLOUD-100"
    del store["RHCLOUD-102"]
    criterion = {
        "id": "AC-3", "text": "Publish diagnostics", "origin": "explicit",
        "status": "dropped", "dropped_by_human": True,
    }
    prior_question = {"id": "Q-1", "question": "Should diagnostics ship?", "criterion_id": "AC-3"}
    open_question = {"id": "Q-2", "question": "Where should the guide live?"}
    answer = {"question_id": "Q-1", "answer": "Drop diagnostics.", "comment_id": "598"}
    resolution = {
        "question_id": "Q-1", "criterion_id": "AC-3", "answer_comment_id": 598,
        "decision": "dropped", "summary": "Drop diagnostics.",
    }
    retained_criterion = {**criterion, "id": "AC-4", "text": "Publish benchmarks"}
    retained_question = {"id": "Q-3", "question": "Should benchmarks ship?", "criterion_id": "AC-4"}
    retained_answer = {"question_id": "Q-3", "answer": "Drop benchmarks.", "comment_id": "599"}
    retained_resolution = {
        "question_id": "Q-3", "criterion_id": "AC-4", "answer_comment_id": "599",
        "decision": "dropped", "summary": "Drop benchmarks.",
    }
    retained = {"resolution": retained_resolution, "answer": retained_answer}
    state = {
        "status": "published", "plan_version": 5, "request_comment_id": "504",
        "published_comment_id": "600", "repository_review": None,
        "plan": {"questions": [open_question], "question_resolutions": [resolution, retained_resolution]},
        "validation_manifest": {
            "prior_questions": [prior_question, retained_question], "answers": [answer, retained_answer],
        },
    }
    if change == "control-ticket":
        control_key = "RHCLOUD-54332"
        local_label = "dev-bot-coordinator-test"
        monkeypatch.setattr(planner, "coordinator_trigger_label", lambda: local_label)
        store[control]["fields"]["labels"] = [local_label]
        store[control_key] = make_issue(control_key, parent=parent, labels=["dev-bot-coordinator"])
        prior_question.update(question="Should this control ticket remain on the Epic?", ticket_ids=[control_key])
        state["plan"]["questions"].append({
            "id": "Q-4", "question": "Which repo should the sibling control use?", "ticket_ids": [control_key],
        })
    monkeypatch.setattr(planner, "read_state", lambda *_args: {"data": state})
    comments = store[control]["fields"]["comment"]["comments"]
    bot = {"account_id": "jira-bot"}
    human = {"account_id": "human"}

    def receipt(comment_id, request_id):
        return {"id": comment_id, "author": bot, "body": (
            f"{coordinator.PLANNER_HEADING} for {parent}\n\n{coordinator.PLANNER_RECEIPT} {request_id}"
        )}

    comments.extend([
        {"id": "598", "author": human, "body": "answer Q-1: Drop diagnostics."},
        {"id": "599", "author": human, "body": "answer Q-3: Drop benchmarks."},
        receipt("600", "504"),
    ])
    reply = {
        "new-answer": "Drop diagnostics from this rollout only.",
        "reopen": "Revisit diagnostics. What would it take to keep them?",
    }.get(change)
    if reply:
        comments.append({"id": "601", "author": human, "body": f"answer Q-1: {reply}"})
    comments.append({"id": "602", "author": human, "body": "/coord plan"})

    builder = importlib.import_module("build_planner_context")
    monkeypatch.setattr(builder, "read_project_docs", lambda *_args: ([], []))
    monkeypatch.setattr(builder, "review_sources", lambda *_args, **_kwargs: ([], [], []))
    request = planner.current_request(control, "602", parent)
    built = builder.build_context(request, tmp_path, load_jira_document=lambda _key: {})
    manifest = planner.planner_validation_manifest(json.loads(Path(built["manifest"]).read_text()))
    expected_questions = {"Q-2", "Q-3"} if change == "control-ticket" else {"Q-1", "Q-2", "Q-3"}
    assert {item["id"] for item in manifest["prior_questions"]} == expected_questions
    assert request["implementation_tickets"] == []
    carried = {"resolution": resolution, "answer": answer}
    if reply:
        assert manifest["carried_question_resolutions"] == [retained]
        assert manifest["answers"] == [{"question_id": "Q-1", "answer": reply, "comment_id": "601"}]
    elif change == "control-ticket":
        assert manifest["carried_question_resolutions"] == [retained]
        assert manifest["answers"] == []
    else:
        assert manifest["carried_question_resolutions"] == [carried, retained]
        assert manifest["answers"] == []

    plan = {
        "schema_version": 1, "plan_version": 6, "epic_key": parent,
        "input_snapshot_hash": request["ticket_snapshot_hash"],
        "project_goal": "Agree the rollout", "technical_design": "Review the diagnostics scope",
        "criteria": [criterion, retained_criterion], "tickets": [], "questions": [open_question],
        "diff": [], "assumptions": [], "question_resolutions": [resolution, retained_resolution],
    }
    if change == "new-answer":
        assert "Q-1 does not cite the current human answer" in planner.validate_plan(plan, manifest)
        plan["question_resolutions"] = [
            {**resolution, "answer_comment_id": "601", "summary": "Drop diagnostics from this rollout only."},
            retained_resolution,
        ]
        assert planner.validate_plan(plan, manifest) == []
    elif change == "control-ticket":
        plan["criteria"] = [retained_criterion]
        plan["question_resolutions"] = [retained_resolution]
        assert planner.validate_plan(plan, manifest) == []
    elif change in {"reopen", "removed-criterion"}:
        plan["criteria"] = [retained_criterion]
        if change == "removed-criterion":
            assert "Q-1 must reopen because its prior criterion AC-3 is absent" in planner.validate_plan(plan, manifest)
        plan["question_resolutions"] = [retained_resolution]
        plan["questions"] = [open_question, {"id": "Q-1", "question": "Is diagnostics still in scope?"}]
        assert planner.validate_plan(plan, manifest) == []
    else:
        assert planner.validate_plan(plan, manifest) == []
        changed = {
            **plan, "question_resolutions": [{**resolution, "summary": "A different decision."}, retained_resolution],
        }
        assert "Q-1 must preserve its previously cited human resolution" in planner.validate_plan(changed, manifest)
        dropped = {**plan, "question_resolutions": [retained_resolution]}
        assert "Q-1 must carry forward its previously cited human resolution" in planner.validate_plan(dropped, manifest)

    published = {
        "schema_version": 1, "task_key": control, "control_key": control, "parent_key": parent,
        "request_comment_id": "602", "published_comment_id": "603", "status": "published", "plan_version": 6,
        "input_snapshot_hash": request["ticket_snapshot_hash"], "ticket_snapshot": request["ticket_snapshot"],
        "validation_manifest": manifest, "plan": plan, "repository_review": None,
        "previous_repository_review": None, "pending_repository_review": None,
    }
    task_documents = importlib.import_module("planner_task_document_state")
    assert task_documents.validate_state(published, control, parent) == published
    state.update(published)
    comments.extend([receipt("603", "602"), {"id": "604", "author": human, "body": "/coord plan"}])
    following = planner.current_request(control, "604", parent)
    assert following["answers"] == []
    if change == "unchanged":
        assert following["carried_question_resolutions"] == [carried, retained]
    if change == "new-answer":
        assert following["carried_question_resolutions"] == [
            {"resolution": plan["question_resolutions"][0], "answer": manifest["answers"][0]},
            retained,
        ]
    if change in {"reopen", "removed-criterion"}:
        assert following["carried_question_resolutions"] == [retained]
        assert any(item == {"id": "Q-1", "question": "Is diagnostics still in scope?"}
                   for item in following["prior_questions"])


def test_pending_planner_request_stops_when_control_is_archived(planner, jira, monkeypatch):
    from bot.memory_mcp import memory_call

    memory_call("task_add", {
        "external_key": "RHCLOUD-101", "source_type": "jira",
        "instance_id": "planner-test-instance", "status": "archived",
    })
    monkeypatch.setattr(planner, "get_issue", lambda *_args, **_kwargs: pytest.fail("Accessed Jira"))
    with pytest.raises(planner.InactiveCoordinatorTask, match="paused or archived"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")


def test_planner_starts_from_version_one_after_a_verified_reset(planner, coordinator, jira):
    store, _ = jira
    history = store["RHCLOUD-101"]["fields"]["comment"]["comments"]
    history.extend([
        {"id": "505", "author": {"account_id": "human"}, "body": "/coord reset"},
        {"id": "506", "author": {"account_id": "human"}, "body": "/coord plan fresh scope"},
    ])
    with pytest.raises(RuntimeError, match="complete the reset"):
        planner.current_request("RHCLOUD-101", "506", "RHCLOUD-100")
    history.extend([
        {"id": "507", "author": {"account_id": "jira-bot"}, "body": (
            f"{coordinator.RESET_HEADING}\n\n{coordinator.RESET_RECEIPT} 505"
        )},
        {"id": "508", "author": {"account_id": "jira-bot"}, "body": (
            f"{coordinator.PLANNER_HEADING}\n\n{coordinator.PLANNER_RECEIPT} 504"
        )},
    ])
    with pytest.raises(RuntimeError, match="removed or changed"):
        planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")
    request = planner.current_request("RHCLOUD-101", "506", "RHCLOUD-100")
    assert request["plan_version"] == 1
    assert request["focus"] == "fresh scope"
    assert request["prior_questions"] == request["answers"] == []


@pytest.mark.parametrize(("status", "assignee", "planned"), [
    ("Closed", None, False),
    ("Release Pending", None, False),
    ("Code Review", None, False),
    ("In Progress", {"accountId": "human"}, False),
    ("In Progress", {"displayName": "Unassigned"}, True),
    ("New", {"accountId": "human"}, True),
])
def test_planner_inventory_contains_work_still_in_scope(planner, jira, status, assignee, planned):
    store, _ = jira
    child = store["RHCLOUD-102"]
    child["fields"].update(status={"name": status}, assignee=assignee)

    request = planner.current_request("RHCLOUD-101", "504", "RHCLOUD-100")

    expected = [child["key"]] if planned else []
    assert [ticket["key"] for ticket in request["implementation_tickets"]] == expected
    assert list(request["ticket_snapshot"]) == expected


def test_partial_placement_limits_planner_inventory(planner, jira, monkeypatch):
    store, _ = jira
    monkeypatch.setenv("BOT_COORDINATOR_PLACEMENT_REQUIRED", "true")
    control, placed = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"][TEAM_FIELD] = None
    placed["fields"]["labels"] = ["repo:rbac-config"]
    from copy import deepcopy

    unplaced = deepcopy(placed)
    unplaced["key"] = "RHCLOUD-103"
    unplaced["fields"]["labels"] = []
    store[unplaced["key"]] = unplaced
    split = deepcopy(unplaced)
    split["key"] = "RHCLOUD-104"
    store[split["key"]] = split
    recommendations = {split["key"]: {
        "assignment": {"team": TEAM_ID, "repos": []},
        "repositories": ["insights-rbac", "rbac-config"], "evidence": "Both repositories need changes.",
    }}
    rows = {placed["key"]: {"team": TEAM_ID, "repos": ["rbac-config"]}}
    planner.placement.save(control, {
        "control": control["key"], "parent": "RHCLOUD-100", "request": "504",
        "command": "504", "accepted": True, "before": rows, "rows": rows,
        "split_recommendations": recommendations,
    }, None)
    control["fields"]["comment"]["comments"].append({
        "id": "505", "author": {"account_id": "jira-bot"},
        "body": "Coordinator action: placement-ready-504-504",
    })

    request = planner.current_request(control["key"], "504", "RHCLOUD-100")

    assert list(request["ticket_snapshot"]) == [placed["key"], split["key"]]
    assert [ticket["key"] for ticket in request["implementation_tickets"]] == [placed["key"], split["key"]]
    assert request["split_recommendations"] == recommendations
    assert request["deferred_placement_keys"] == [unplaced["key"]]


def test_planner_waits_for_placement_and_rechecks_child_repository(planner, jira, monkeypatch):
    store, _ = jira
    monkeypatch.setenv("BOT_COORDINATOR_PLACEMENT_REQUIRED", "true")
    control, child = store["RHCLOUD-101"], store["RHCLOUD-102"]
    control["fields"].pop(TEAM_FIELD)
    child["fields"]["labels"] = ["repo:rbac-config"]
    data = {
        "control": control["key"], "parent": "RHCLOUD-100", "request": "504",
        "command": "506", "accepted": True,
        "before": {child["key"]: {"team": TEAM_ID, "repos": []}},
        "rows": {child["key"]: {"team": TEAM_ID, "repos": ["rbac-config"]}},
    }
    monkeypatch.setattr(planner.placement, "read", lambda *_args: {"data": data})
    replies = []
    monkeypatch.setattr(planner, "comment_control", lambda request, _: replies.append(request))
    items = control["fields"]["comment"]["comments"]
    items.extend([
        {"id": "505", "author": {"account_id": "jira-bot"},
         "body": "Placement proposal\n\nCoordinator action: placement-proposal-504"},
        {"id": "506", "author": {"account_id": "human"}, "body": "/coord placement status\nThanks."},
    ])
    with pytest.raises(ValueError, match="publish the placement confirmation"):
        planner.current_request(control["key"], "504", "RHCLOUD-100")
    assert replies == []
    items.append({
        "id": "507", "author": {"account_id": "jira-bot"},
        "body": "Coordinator action: placement-ready-504-506",
    })
    request = planner.current_request(control["key"], "504", "RHCLOUD-100")
    assert request["placement_required"] is True
    assert request["focus"] == "Focus on rollout"
    assert request["implementation_tickets"][0]["repo_labels"] == ["repo:rbac-config"]
    child["fields"]["labels"] = ["repo:insights-rbac"]
    with pytest.raises(ValueError, match="placement is missing or changed"):
        planner.current_request(control["key"], "504", "RHCLOUD-100")
    assert len(replies) == 1
    assert replies[0]["action_id"] == "placement-result-504-506"
    assert "/coord placement status" in replies[0]["body"]
    items.append({
        "id": "508", "author": {"account_id": "jira-bot"},
        "body": "Child placement changed.\n\nCoordinator action: placement-result-504-506",
    })
    with pytest.raises(ValueError, match="publish the placement confirmation"):
        planner.current_request(control["key"], "504", "RHCLOUD-100")
    assert len(replies) == 1


def test_accepted_resolver_answers_are_carried_into_the_next_plan(planner, monkeypatch):
    run_hash = "a" * 64
    resolver_state = types.ModuleType("resolver_state")
    resolver_state.read = lambda _key: {
        "runs": {
            run_hash: {
                "status": "published",
                "plan_version": 4,
                "created_at": "2026-12-18T10:00:00Z",
                "actions": {
                    "R-1": {
                        "type": "answer", "status": "accepted",
                        "answer_record": {
                            "question_id": "Q-2", "answer": "Use the staged migration.",
                            "comment_id": "345", "source": "human_comment",
                            "ticket": "RHCLOUD-345",
                        },
                    },
                    "R-2": {
                        "type": "answer", "status": "proposed",
                        "answer_record": {
                            "question_id": "Q-3", "answer": "Not accepted yet.",
                            "comment_id": "346", "source": "bot",
                        },
                    },
                },
            },
        },
    }
    monkeypatch.setitem(sys.modules, "resolver_state", resolver_state)

    result = planner.accepted_resolver_answers("RHCLOUD-100", 4, {"Q-2", "Q-3"})

    assert result == {
        "Q-2": {
            "question_id": "Q-2", "answer": "Use the staged migration.",
            "comment_id": "345", "source": "human_comment",
            "source_ticket": "RHCLOUD-345", "accepted_by": None,
        },
    }


def test_incremental_guard_allows_only_bounded_changes(planner):
    contract = importlib.import_module("plan_contract")
    import hashlib

    baseline_tickets = [
        {"id": "RHCLOUD-1", "summary": "Target", "phase": "phase:01", "criterion_ids": ["AC-1"]},
        {"id": "RHCLOUD-2", "summary": "Unrelated", "phase": "phase:02", "criterion_ids": ["AC-2"]},
    ]
    baseline_criteria = {
        "AC-1": {"id": "AC-1", "text": "Original target behavior", "origin": "explicit", "status": "covered"},
        "AC-2": {"id": "AC-2", "text": "Unrelated behavior", "origin": "explicit", "status": "deferred"},
    }
    guard = {
        "mode": "incremental",
        "baseline_ticket_ids": ["RHCLOUD-1", "RHCLOUD-2"],
        "allowed_ticket_ids": ["RHCLOUD-1"],
        "baseline_ticket_hashes_without_phase": {
            item["id"]: hashlib.sha256(json.dumps(
                {key: value for key, value in item.items() if key != "phase"},
                sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()
            for item in baseline_tickets
        },
        "baseline_criteria": baseline_criteria,
        "allowed_criterion_ids": ["AC-1"],
        "max_new_tickets": 0,
        "actions": [],
    }
    revised = {
        "tickets": [
            {**baseline_tickets[0], "summary": "Refined target", "phase": "phase:02"},
            {**baseline_tickets[1], "phase": "phase:03"},
        ],
        "criteria": [
            {**baseline_criteria["AC-1"], "text": "Approved target behavior"},
            {**baseline_criteria["AC-2"], "status": "covered"},
        ],
        "diff": [{"ticket_id": "RHCLOUD-1", "operation": "refine"}],
    }
    assert contract.incremental_plan_errors(revised, guard) == []

    revised["tickets"][1]["summary"] = "Unauthorized unrelated edit"
    assert any("out-of-scope ticket RHCLOUD-2" in error
               for error in contract.incremental_plan_errors(revised, guard))

    revised["tickets"][1]["summary"] = "Unrelated"
    revised["tickets"].append({"id": "P-1", "criterion_ids": ["AC-1"]})
    assert any("more proposals than the accepted actions allow" in error
               for error in contract.incremental_plan_errors(revised, guard))


def test_incremental_guard_falls_back_to_full_for_epic_questions_and_large_scope(planner):
    plan = {
        "tickets": [
            {"id": f"RHCLOUD-{number}", "dependencies": [], "criterion_ids": [], "routing": {"lane": "human"}}
            for number in range(1, 5)
        ],
        "criteria": [],
        "questions": [],
    }
    saved = {"status": "published", "plan_version": 3, "input_snapshot_hash": "same", "plan": plan}
    actions = [{"id": "R-1", "run_hash": "a" * 64, "ticket": "RHCLOUD-1", "type": "refine"}]
    assert planner.incremental_plan_guard(saved, "same", actions)["mode"] == "incremental"
    assert planner.incremental_plan_guard(saved, "same", actions, force_full=True)["mode"] == "full"
    plan["questions"] = [{"id": "Q-1", "scope": "epic"}]
    assert planner.incremental_plan_guard(saved, "same", actions)["mode"] == "full"
    plan["questions"] = []
    actions = [
        {"id": f"R-{number}", "run_hash": "a" * 64, "ticket": f"RHCLOUD-{number}", "type": "refine"}
        for number in (1, 2, 3)
    ]
    assert planner.incremental_plan_guard(saved, "same", actions)["mode"] == "full"


def test_accepted_resolver_comment_starts_incremental_planner_request(planner, jira, monkeypatch):
    store, _ = jira
    control = store["RHCLOUD-101"]
    control["fields"]["comment"]["comments"] = [
        {"id": "504", "author": {"account_id": "human"}, "body": "/coord plan"},
        {"id": "505", "author": {"account_id": "jira-bot"},
         "body": "PLANNER: Planner update - Technical plan for RHCLOUD-100\n\nPlanner request comment: 504"},
        {"id": "506", "author": {"account_id": "human"}, "body": "/coord accept R-1"},
    ]
    saved = {
        "data": {
            "status": "published", "plan_version": 1,
            "request_comment_id": "504", "published_comment_id": "505",
            "input_snapshot_hash": "old-snapshot",
            "plan": {"tickets": [], "criteria": [], "questions": []},
            "validation_manifest": {"prior_questions": [], "answers": []},
        },
    }
    action = {
        "id": "R-1", "run_hash": "a" * 64, "type": "refine", "status": "accepted",
        "application_track": "planner", "decision_comment_id": "506",
        "decision_author_id": "human", "ticket": "RHCLOUD-102",
    }
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setattr(planner, "ensure_task_record", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(planner, "read_state", lambda *_args, **_kwargs: saved)
    monkeypatch.setattr(planner, "accepted_resolver_planner_actions", lambda *_args: [action])
    captured = {}

    def guard(state, snapshot, actions, *, force_full=False):
        captured.update(state=state, snapshot=snapshot, actions=actions, force_full=force_full)
        return {"mode": "incremental", "action_ids": ["R-1"], "action_refs": [], "actions": [action]}

    monkeypatch.setattr(planner, "incremental_plan_guard", guard)
    request = planner.current_request("RHCLOUD-101", "506", "RHCLOUD-100")

    assert request["focus"] == "Accepted Resolver actions: R-1"
    assert request["incremental_plan_guard"]["mode"] == "incremental"
    assert captured["actions"] == [action]
    assert captured["force_full"] is False


def test_resolver_action_publication_consumes_only_exact_run_reference(planner, monkeypatch):
    selected_hash, other_hash = "a" * 64, "b" * 64
    memory = {"control_key": "RHCLOUD-101", "runs": {
        selected_hash: {"plan_version": 4, "actions": {
            "R-1": {"status": "accepted", "application_track": "planner"},
        }},
        other_hash: {"plan_version": 4, "actions": {
            "R-1": {"status": "accepted", "application_track": "planner"},
        }},
    }}
    writes = []
    resolver_state = types.ModuleType("resolver_state")
    resolver_state.read = lambda _key: memory

    def write(control_key, parent_key, title, data):
        writes.append((control_key, parent_key, title))
        memory.update(data)
        return memory

    resolver_state.write = write
    monkeypatch.setitem(sys.modules, "resolver_state", resolver_state)
    planner.mark_resolver_planner_actions_published(
        "RHCLOUD-101", "RHCLOUD-100", "Control", 4,
        [{"run_hash": selected_hash, "action_id": "R-1"}], "789",
    )
    planner.mark_resolver_planner_actions_published(
        "RHCLOUD-101", "RHCLOUD-100", "Control", 4,
        [{"run_hash": selected_hash, "action_id": "R-1"}], "789",
    )

    assert memory["runs"][selected_hash]["actions"]["R-1"]["application_status"] == "plan_published"
    assert "application_status" not in memory["runs"][other_hash]["actions"]["R-1"]
    assert writes == [("RHCLOUD-101", "RHCLOUD-100", "Control")]
