"""In-memory Bot Memory MCP client for Coordinator and Planner workflow tests."""

from __future__ import annotations

import json
import sys
import types

import pytest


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
            if arguments.get("only_if_active") and (
                task["status"] in {"paused", "archived"} or task.get("paused_reason")
            ):
                return None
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
