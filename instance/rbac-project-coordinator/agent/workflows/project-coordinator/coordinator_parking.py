"""Durable Coordinator parking records, scoped to one control and child."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from coordinator_helpers import key_of, parent_key, value
from planner_memory_tools import resolve_memory_tools
from planner_task_document_state import _memory_task, ensure_task_record

ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*\Z")
PREFIX = "coordinator-parking-v1-"


def name_for(ticket_key: str) -> str:
    if not ISSUE_KEY.fullmatch(ticket_key):
        raise ValueError("Parking requires a Jira ticket key")
    return PREFIX + ticket_key


def read_parking(control: dict, ticket_key: str) -> dict | None:
    control_key = key_of(control)
    memory, cleanup = resolve_memory_tools()
    try:
        _, documents = _memory_task(memory, control_key, allow_missing=True)
        name = name_for(ticket_key)
        if not any(document.get("name") == name for document in documents):
            return None
        result = memory("task_document_get", {"external_key": control_key, "source_type": "jira", "name": name})
        data = result.get("data") if isinstance(result, dict) else None
        if (not isinstance(data, dict) or data.get("control") != control_key
                or data.get("epic") != parent_key(control) or data.get("ticket") != ticket_key
                or not isinstance(data.get("active"), bool) or not isinstance(data.get("reasons"), list)):
            raise RuntimeError(f"Invalid Bot Memory parking record for {ticket_key}")
        return result
    finally:
        cleanup()


def save_parking(control: dict, ticket_key: str, plan_version: int, reasons: list[dict],
                 source_comment: str, author: str, *, active: bool = True) -> dict:
    """Create or update a parking record and verify the persisted revision."""
    control_key = key_of(control)
    ensure_task_record(control_key, str(value(control, "summary") or control_key), parent_key(control))
    previous = read_parking(control, ticket_key)
    payload = {
        "control": control_key, "epic": parent_key(control), "ticket": ticket_key,
        "plan_version": plan_version, "reasons": reasons, "active": active,
        "source_comment": source_comment, "author": author,
    }
    if previous and all(previous["data"].get(key) == value for key, value in payload.items()):
        return previous["data"]
    data = {**payload, "timestamp": datetime.now(timezone.utc).isoformat()}
    memory, cleanup = resolve_memory_tools()
    try:
        identity = {"external_key": control_key, "source_type": "jira", "name": name_for(ticket_key)}
        if previous is None:
            saved = memory("task_document_create", {**identity, "data": data})
        else:
            saved = memory("task_document_update", {
                **identity, "data": data, "expected_id": previous["id"],
                "expected_revision": previous["revision"],
            })
        if saved is None:
            saved = memory("task_document_get", identity)
        if not isinstance(saved, dict) or saved.get("data") != data:
            raise RuntimeError(f"Bot Memory did not confirm the parking record for {ticket_key}")
        return data
    finally:
        cleanup()
