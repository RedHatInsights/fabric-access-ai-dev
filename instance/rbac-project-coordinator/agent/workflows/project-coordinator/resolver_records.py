"""Optimistically persisted resolver receipts, scoped to a Jira request."""

from __future__ import annotations

import hashlib
import json
import re

from coordinator_helpers import key_of, parent_key, value
from planner_memory_tools import resolve_memory_tools
from planner_task_document_state import _memory_task, ensure_task_record


def _name(request_id: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]*", request_id):
        raise ValueError("Resolver request must have a Jira comment ID")
    return f"coordinator-resolve-v1-{request_id}"


def read_record(control: dict, request_id: str) -> dict | None:
    control_key = key_of(control)
    name = _name(request_id)
    memory, cleanup = resolve_memory_tools()
    try:
        _, documents = _memory_task(memory, control_key, allow_missing=True)
        if not any(document.get("name") == name for document in documents):
            return None
        result = memory("task_document_get", {"external_key": control_key, "source_type": "jira", "name": name})
        data = result.get("data") if isinstance(result, dict) else None
        if (not isinstance(data, dict) or data.get("control_key") != control_key
                or data.get("epic_key") != parent_key(control) or data.get("request_comment_id") != request_id
                or data.get("status") not in {"prepared", "published"} or not isinstance(data.get("report"), dict)
                or not isinstance(data["report"].get("body"), str) or not isinstance(data["report"].get("actions"), list)):
            raise RuntimeError("Invalid stored resolver record")
        return result
    finally:
        cleanup()


def prepare_record(control: dict, request_id: str, report: dict) -> dict:
    """Save a report before posting; retries keep the exact original report."""
    control_key = key_of(control)
    name = _name(request_id)
    ensure_task_record(control_key, str(value(control, "summary") or control_key), parent_key(control))
    existing = read_record(control, request_id)
    if existing:
        return existing
    payload = {"control_key": control_key, "epic_key": parent_key(control),
               "request_comment_id": request_id, "status": "prepared", "report": report}
    memory, cleanup = resolve_memory_tools()
    try:
        identity = {"external_key": control_key, "source_type": "jira", "name": name}
        try:
            saved = memory("task_document_create", {**identity, "data": payload})
        except Exception:
            saved = memory("task_document_get", identity)
            if not isinstance(saved, dict) or saved.get("data") != payload:
                raise
        if saved is None:
            saved = memory("task_document_get", identity)
        if not isinstance(saved, dict) or saved.get("data") != payload:
            raise RuntimeError("Bot Memory did not confirm the resolver report")
        return saved
    finally:
        cleanup()


def report_hash(record: dict) -> str:
    raw = json.dumps(record["report"], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def publish_record(control: dict, request_id: str, saved: dict, comment_id: str) -> dict:
    """Mark a record published only after the matching Jira receipt was read."""
    if not re.fullmatch(r"[1-9][0-9]*", comment_id):
        raise ValueError("Resolver Jira receipt must have a comment ID")
    data = {**saved["data"], "status": "published", "comment_id": comment_id}
    if saved["data"] == data:
        return saved
    memory, cleanup = resolve_memory_tools()
    try:
        identity = {"external_key": key_of(control), "source_type": "jira", "name": _name(request_id)}
        result = memory("task_document_update", {**identity, "data": data,
                                                 "expected_id": saved["id"], "expected_revision": saved["revision"]})
        if result is None:
            result = memory("task_document_get", identity)
        if not isinstance(result, dict) or result.get("data") != data:
            raise RuntimeError("Bot Memory did not confirm the resolver receipt")
        return result
    finally:
        cleanup()


def record_decisions(control: dict, request_id: str, saved: dict, decisions: dict) -> dict:
    """Store human proposal decisions without modifying the signed report."""
    if saved["data"].get("status") != "published":
        raise ValueError("Resolver report must be verified before proposals can be reviewed")
    previous = saved["data"].get("decisions", {})
    if not isinstance(previous, dict):
        raise RuntimeError("Invalid stored resolver decisions")
    merged = dict(previous)
    for ident, decision in decisions.items():
        if ident in merged and merged[ident] != decision:
            raise ValueError(f"Resolver proposal {ident} already has a different decision")
        merged[ident] = decision
    data = {**saved["data"], "decisions": merged}
    if saved["data"] == data:
        return saved
    memory, cleanup = resolve_memory_tools()
    try:
        identity = {"external_key": key_of(control), "source_type": "jira", "name": _name(request_id)}
        result = memory("task_document_update", {**identity, "data": data,
                                                 "expected_id": saved["id"], "expected_revision": saved["revision"]})
        if result is None:
            result = memory("task_document_get", identity)
        if not isinstance(result, dict) or result.get("data") != data:
            raise RuntimeError("Bot Memory did not confirm the resolver decisions")
        return result
    finally:
        cleanup()
