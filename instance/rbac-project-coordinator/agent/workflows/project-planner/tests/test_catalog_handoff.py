"""Planner uses the configured catalog Team when building a Jira request."""

import importlib
import json
import sys
import types
from pathlib import Path

import pytest


@pytest.fixture
def planner(monkeypatch):
    workflow = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(workflow.parent / "project-coordinator"))
    monkeypatch.syspath_prepend(str(workflow))
    stub = types.ModuleType("jira_mcp")
    stub.jira_call = lambda *_args, **_kwargs: None
    stub.jira_cleanup = lambda: None
    monkeypatch.setitem(sys.modules, "jira_mcp", stub)
    return importlib.import_module("planner")


def test_planner_reads_team_from_configured_catalog(planner, monkeypatch, tmp_path):
    catalog = tmp_path / "agents.yaml"
    catalog.write_text(json.dumps({
        "repositories": {"insights-rbac": {"upstream": "https://github.com/project-kessel/insights-rbac.git"}},
        "teams": {"other": {"name": "Other", "jira_team_id": "123", "jira_team_field_id": "customfield_9",
                            "jira-project": "SYNTH", "jira_labels": ["team-label"],
                            "repositories": [{"name": "insights-rbac"}]}},
        "agents": {"rbac-project-coordinator": {"teams": ["other"],
                                                "trigger": {"jira": {"labels": ["dev-bot-coordinator"]}}},
                   "implementer": {"teams": ["other"], "role": "implementation", "config_path": "instance/example",
                                   "trigger": {"jira": {"labels": ["start-agent"]}, "use_repository_label": True},
                                   "repositories": [{"name": "insights-rbac", "jira": [{"labels": ["repo:insights-rbac"]}]}]}},
    }))
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(catalog))
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("BOT_LABEL", "dev-bot-coordinator")
    monkeypatch.setattr(importlib.import_module("coordinator_helpers"), "coordinator_bot_id", lambda: "jira-bot")
    control = {"key": "SYNTH-1", "fields": {
        "parent": {"key": "SYNTH-2"}, "labels": ["dev-bot-coordinator"],
        "customfield_9": {"id": "123"},
        "comment": {"comments": [{"id": "7", "author": {"account_id": "human"}, "body": "PLANNER: /coord plan"}]},
    }}
    child = {"key": "SYNTH-3", "fields": {"parent": {"key": "SYNTH-2"}, "customfield_9": {"id": "123"}}}
    parent = {"key": "SYNTH-2", "fields": {}}
    issues = {issue["key"]: issue for issue in (control, child, parent)}
    monkeypatch.setattr(planner, "get_issue", lambda key, **_kwargs: issues[key])
    monkeypatch.setattr(planner, "search_all", lambda *_args: [control, child])

    monkeypatch.setattr(planner.placement, "enabled", lambda: False)
    request = planner.current_request("SYNTH-1", "7", "SYNTH-2")
    assert [item["key"] for item in request["implementation_tickets"]] == ["SYNTH-3"]
    assert request["team"]["jira_labels"] == ["team-label"]
    assert request["agent_routes"]["insights-rbac"]["trigger"]["jira"]["labels"] == ["start-agent"]
    control["fields"]["customfield_9"] = {"id": "wrong"}
    with pytest.raises(ValueError, match="differs from the bot catalog"):
        planner.current_request("SYNTH-1", "7", "SYNTH-2")
