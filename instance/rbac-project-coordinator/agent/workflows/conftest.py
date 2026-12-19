"""In-memory Bot Memory MCP client for Coordinator and Planner workflow tests."""

from __future__ import annotations

import json
import sys
import types

import pytest


@pytest.fixture(autouse=True)
def shared_agent_catalog(monkeypatch, tmp_path):
    """Give offline workflow tests the same shared-catalog contract as runtime."""
    repo_names = {
        "insights-rbac", "rbac-config", "turnpike", "inventory-api", "demo",
        "project-kessel", "another-owner", "entitlements-config",
        "backoffice-proxy-pipeline", "identity-schemas", "insights-chrome",
    }
    def repository_entry(name):
        if name == "backoffice-proxy-pipeline":
            return {
                "upstream": f"https://gitlab.cee.redhat.com/access-management/{name}",
                "host": "gitlab",
            }
        upstream_owner = "project-kessel" if name == "insights-rbac" else "RedHatInsights"
        return {"upstream": f"https://github.com/{upstream_owner}/{name}"}

    repositories = {name: repository_entry(name) for name in sorted(repo_names)}

    def routed_repositories(names, qualified=False):
        return [
            {
                "name": name,
                "jira": [{
                    "labels": [
                        f"repo:{'project-kessel' if name == 'insights-rbac' else 'RedHatInsights'}/{name}"
                        if qualified else f"repo:{name}"
                    ],
                }],
            }
            for name in names
        ]

    access_repositories = sorted(repo_names - {"insights-chrome", "another-owner"})
    framework_repositories = ["insights-chrome"]
    fullsend_repositories = ["insights-rbac"]
    catalog = {
        "repositories": repositories,
        "teams": {
            "console_access": {
                "name": "Console - Access",
                "jira_team_id": "b3a2bba6-3493-446f-aa14-a58d8b2334b8",
                "jira_team_field_id": "customfield_10001",
                "jira-project": "RHCLOUD",
                "jira_labels": [],
                "repositories": [{"name": name} for name in access_repositories],
            },
            "console_framework": {
                "name": "Console - Framework",
                "jira_team_id": "ae9633ff-0523-49b5-b99b-16342fc5a327",
                "jira_team_field_id": "customfield_10001",
                "jira-project": "RHCLOUD",
                "jira_labels": [],
                "repositories": [{"name": name} for name in framework_repositories],
            },
            "console_kessel": {
                "name": "Console - Kessel",
                "jira_team_id": "c31198ec-9f59-4968-a743-aee214f411f1",
                "jira_team_field_id": "customfield_10001",
                "jira-project": "RHCLOUD",
                "jira_labels": [],
                "repositories": [],
            },
        },
        "agents": {
            "rbac-project-coordinator": {
                "teams": ["console_access"],
                "trigger": {"jira": {"labels": ["dev-bot-coordinator"]}},
            },
            "rbac-config": {
                "role": "implementation",
                "teams": ["console_access"],
                "config_path": "instance/rbac-config/agent",
                "trigger": {
                    "jira": {"labels": ["hcc-ai-platform-accessmanagement"]},
                    "use_repository_label": True,
                },
                "repositories": routed_repositories(access_repositories),
            },
            "framework-config": {
                "role": "implementation",
                "teams": ["console_framework"],
                "config_path": "instance/framework-config/agent",
                "trigger": {"jira": {"labels": ["hcc-ai-bot"]}, "use_repository_label": True},
                "repositories": routed_repositories(framework_repositories),
            },
            "rbac-config-pr-label": {
                "role": "implementation",
                "teams": ["console_access"],
                "trigger": {"github": {"labels": ["dev-bot"]}},
                "repositories": routed_repositories(access_repositories),
            },
            "rbac-config-review": {
                "role": "reviewer",
                "teams": ["console_access"],
                "trigger": {"github": {"labels": ["dev-bot-review"], "comment": "/review-bot"}},
                "repositories": routed_repositories(access_repositories),
            },
            "fullsend-triage": {
                "role": "triage",
                "teams": ["console_access"],
                "trigger": {"jira": {"comment": "/fs-triage"}},
                "repositories": routed_repositories(fullsend_repositories, qualified=True),
            },
            "fullsend-implementation": {
                "role": "implementation",
                "teams": ["console_access"],
                "trigger": {"jira": {"comment": "/fs-code"}},
                "repositories": routed_repositories(fullsend_repositories, qualified=True),
            },
            "fullsend-review": {
                "role": "reviewer",
                "teams": ["console_access"],
                "trigger": {"github": {"comment": "/fs-review"}},
                "repositories": routed_repositories(fullsend_repositories),
            },
        },
    }
    path = tmp_path / "shared-agents.json"
    path.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(path))


@pytest.fixture
def bot_memory(monkeypatch):
    tasks = {}
    documents = {}
    next_id = 1

    def memory_call(tool, arguments):
        nonlocal next_id
        task_key = (arguments.get("source_type"), arguments.get("external_key"))
        if tool == "task_get":
            return tasks.get(task_key)
        if tool == "task_list":
            instance = arguments.get("instance_id")
            return [
                task for task in tasks.values()
                if (instance is None or task.get("instance_id") in (None, instance))
                and (arguments.get("include_archived") or task.get("status") != "archived")
            ]
        if tool == "task_check_capacity":
            return {"has_capacity": True}
        if tool == "task_add":
            task = {**arguments, "id": next_id}
            next_id += 1
            tasks[task_key] = task
            return task
        if tool == "task_update":
            task = tasks[task_key]
            if "status" in arguments:
                task["status"] = arguments["status"]
            if "paused_reason" in arguments:
                task.update(status="paused", paused_reason=arguments["paused_reason"])
            task.setdefault("metadata", {}).update(arguments.get("metadata") or {})
            return task
        document_key = (*task_key, arguments.get("name"))
        if tool == "task_document_list":
            return [
                {"name": name, "revision": value["revision"]}
                for (source, external, name), value in documents.items()
                if (source, external) == task_key
            ]
        if tool == "task_document_get":
            return documents.get(document_key)
        if tool == "task_document_create":
            saved = {
                "id": next_id,
                "revision": 1,
                "name": arguments["name"],
                "external_key": arguments["external_key"],
                "source_type": arguments["source_type"],
                "data": json.loads(json.dumps(arguments["data"])),
            }
            next_id += 1
            documents[document_key] = saved
            return saved
        if tool == "task_document_update":
            current = documents[document_key]
            if (current["id"] != arguments.get("expected_id")
                    or current["revision"] != arguments.get("expected_revision")):
                raise RuntimeError("stale task document revision")
            saved = {
                **current,
                "revision": current["revision"] + 1,
                "data": json.loads(json.dumps(arguments["data"])),
            }
            documents[document_key] = saved
            return saved
        raise AssertionError(f"Unexpected Bot Memory call: {tool}")

    bot = types.ModuleType("bot")
    bot.__path__ = []
    memory = types.ModuleType("bot.memory_mcp")
    memory.memory_call = memory_call
    memory.memory_cleanup = lambda: None
    bot.memory_mcp = memory
    monkeypatch.setitem(sys.modules, "bot", bot)
    monkeypatch.setitem(sys.modules, "bot.memory_mcp", memory)
    monkeypatch.setenv("BOT_INSTANCE_ID", "planner-test-instance")
    return memory
