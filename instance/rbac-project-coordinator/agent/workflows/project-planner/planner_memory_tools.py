"""Resolve the Bot Memory MCP client used by planner helper scripts."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def resolve_memory_tools():
    home = os.environ.get("HOME")
    if home:
        sys.path.insert(0, str(Path(home) / "app"))
    try:
        from bot.memory_mcp import memory_call, memory_cleanup
    except ImportError as exc:
        raise RuntimeError(f"Bot Memory MCP client is unavailable: {exc}") from exc
    return memory_call, memory_cleanup


class InactiveCoordinatorTask(RuntimeError):
    """The control task no longer accepts work."""


def read_coordinator_task(control_key: str, memory_call) -> dict | None:
    """Find a Jira task owned by this Coordinator instance."""
    instance = os.environ.get("BOT_INSTANCE_ID", "")
    if not instance:
        raise RuntimeError("BOT_INSTANCE_ID is required to check the Coordinator task")
    task = memory_call("task_get", {"external_key": control_key, "source_type": "jira"})
    if task is None:
        # The MCP wrapper also returns None on errors. Verify absence with
        # a successful list before treating this as a new control.
        tasks = memory_call("task_list", {"instance_id": instance, "include_archived": True})
        if not isinstance(tasks, list):
            raise RuntimeError("Could not verify the Coordinator task state")
        task = next((
            item for item in tasks
            if item.get("external_key") == control_key and item.get("source_type") == "jira"
        ), None)
        if task is None:
            return None
    if (
        not isinstance(task, dict)
        or task.get("external_key") != control_key
        or task.get("source_type") != "jira"
        or task.get("instance_id") != instance
    ):
        raise RuntimeError("Bot Memory returned a task outside this Coordinator instance")
    return task


def require_active_task(control_key: str) -> dict | None:
    """Allow a new control and stop work for a paused or archived task."""
    memory_call, cleanup = resolve_memory_tools()
    try:
        task = read_coordinator_task(control_key, memory_call)
        if task and (task.get("status") in {"paused", "archived"} or task.get("paused_reason")):
            raise InactiveCoordinatorTask(f"{control_key} is paused or archived in Bot Memory")
        return task
    finally:
        cleanup()


def persist_approved_snapshot(control_key: str, snapshot: dict) -> None:
    """Save the exact snapshot that the Coordinator signs in its Jira receipt."""
    memory_call, cleanup = resolve_memory_tools()
    try:
        task = read_coordinator_task(control_key, memory_call)
        if task is None:
            raise RuntimeError("The Coordinator task is missing its Bot Memory record")
        if task.get("status") in {"paused", "archived"} or task.get("paused_reason"):
            raise InactiveCoordinatorTask(f"{control_key} is paused or archived in Bot Memory")
        saved = memory_call("task_update", {
            "external_key": control_key, "source_type": "jira",
            "metadata": {"approved_plan_snapshot": snapshot},
        })
        if (
            not isinstance(saved, dict) or saved.get("external_key") != control_key
            or saved.get("instance_id") != task["instance_id"]
            or (saved.get("metadata") or {}).get("approved_plan_snapshot") != snapshot
        ):
            raise RuntimeError("Bot Memory did not confirm the approved ticket snapshot")
    finally:
        cleanup()
