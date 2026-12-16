"""Bot Memory access for the Coordinator and Planner."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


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


def require_active_task(control_key: str) -> dict | None:
    """Allow a new control and stop work for a paused or archived task."""
    instance = os.environ.get("BOT_INSTANCE_ID", "")
    if not instance:
        raise RuntimeError("BOT_INSTANCE_ID is required to check the Coordinator task")
    memory_call, cleanup = resolve_memory_tools()
    try:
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
                return
        if (
            not isinstance(task, dict)
            or task.get("external_key") != control_key
            or task.get("source_type") != "jira"
            or task.get("instance_id") != instance
        ):
            raise RuntimeError("Bot Memory returned a task outside this Coordinator instance")
        if task.get("status") in {"paused", "archived"} or task.get("paused_reason"):
            raise InactiveCoordinatorTask(f"{control_key} is paused or archived in Bot Memory")
        return task
    finally:
        cleanup()


def pause_active_task(control_key: str, reason: str) -> bool:
    """Claim the failure pause using the same atomic operation as the dashboard."""
    import httpx

    instance = os.environ.get("BOT_INSTANCE_ID", "")
    if not instance or not re.fullmatch(r"[A-Z][A-Z0-9]+-[0-9]+", control_key):
        raise RuntimeError("A Coordinator instance and Jira control key are required to pause a task")

    endpoint = os.environ.get("BOT_MEMORY_URL", "").rstrip("/")
    route = urlsplit(endpoint)
    prefix, separator, resource = route.path.rpartition("/")
    if (
        route.scheme not in {"http", "https"} or not route.hostname
        or route.username is not None or route.password is not None
        or "?" in endpoint or "#" in endpoint or not separator or resource != "mcp"
        or "\\" in endpoint or any(ord(char) <= 32 or ord(char) == 127 for char in endpoint)
    ):
        raise RuntimeError("Bot Memory pause requires a configured MCP endpoint")
    target = urlunsplit((route.scheme, route.netloc, f"{prefix}/api/tasks/{control_key}/pause", "source_type=jira", ""))
    headers = {"X-Bot-Instance-Id": instance.encode("utf-8")}
    if os.environ.get("REHOR_INPUT_SOURCE") == "sandbox":
        from bot.sandbox_transport import mcp_headers

        # Use the bootstrap credential only for the pause URL derived from
        # the validated Memory origin, with redirects disabled.
        headers.update(mcp_headers("memory", endpoint))
    elif token := os.environ.get("BOT_MEMORY_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"

    try:
        with httpx.Client(headers=headers, timeout=15, follow_redirects=False) as client:
            response = client.post(target, json={"paused_reason": reason})
    except httpx.HTTPError as error:
        raise RuntimeError(f"Bot Memory pause request failed ({type(error).__name__})") from error

    if response.status_code != 200:
        if response.status_code == 404:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if payload == {"error": f"Task {control_key} not found or not active"}:
                return False
        raise RuntimeError(f"Bot Memory pause failed (HTTP {response.status_code})")

    payload = response.json()
    task = payload.get("task") if isinstance(payload, dict) else None
    if (
        not isinstance(task, dict) or payload.get("paused") is not True
        or payload.get("external_key") != control_key or task.get("external_key") != control_key
        or task.get("source_type") != "jira" or task.get("instance_id") != instance
        or task.get("status") != "paused"
    ):
        raise RuntimeError("Bot Memory did not confirm the pause for this Coordinator task")
    return True
