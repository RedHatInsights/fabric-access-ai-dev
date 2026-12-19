"""Guarded Bot Memory storage for proposed Resolver actions (not watermarks)."""

from __future__ import annotations

import os
import re

from planner_memory_tools import resolve_memory_tools

NAME = "coordinator-resolver-v1"
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _helpers():
    from planner_task_document_state import _memory_task, ensure_task_record

    return _memory_task, ensure_task_record


def _validate(document: object, control_key: str) -> dict:
    if (
        not isinstance(document, dict) or document.get("name") != NAME
        or not isinstance(document.get("data"), dict)
        or document["data"].get("control_key") != control_key
        or not isinstance(document["data"].get("runs"), dict)
        or type(document.get("id")) is not int or document["id"] < 1
        or type(document.get("revision")) is not int or document["revision"] < 1
    ):
        raise RuntimeError("Bot Memory returned an invalid Coordinator Resolver document")
    for run_id, run in document["data"]["runs"].items():
        if (
            not HASH_RE.fullmatch(run_id) or not isinstance(run, dict)
            or run.get("status") not in {"prepared", "published"}
            or not isinstance(run.get("actions"), dict)
        ):
            raise RuntimeError("Bot Memory returned an invalid Coordinator Resolver run")
        comment_audit = run.get("comment_audit")
        if comment_audit is not None:
            if not isinstance(comment_audit, list):
                raise RuntimeError("Bot Memory returned invalid Resolver comment audit data")
            seen_comments = set()
            for item in comment_audit:
                if (
                    not isinstance(item, dict)
                    or not KEY_RE.fullmatch(str(item.get("ticket") or ""))
                    or not str(item.get("comment_id") or "").isdigit()
                    or item.get("author_class") not in {"human", "triage", "review", "other_bot"}
                    or item.get("classification") not in {"actionable", "informational", "noise"}
                    or not isinstance(item.get("action_ids"), list)
                    or not isinstance(item.get("recommendation_ids"), list)
                    or not isinstance(item.get("note"), str)
                ):
                    raise RuntimeError("Bot Memory returned an invalid Resolver comment audit entry")
                if any(not re.fullmatch(r"A-[1-9][0-9]*", str(value)) for value in item["action_ids"]):
                    raise RuntimeError("Bot Memory returned invalid Resolver model action references")
                if any(not re.fullmatch(r"R-[1-9][0-9]*", str(value)) for value in item["recommendation_ids"]):
                    raise RuntimeError("Bot Memory returned invalid Resolver recommendation references")
                identity = (item["ticket"], item["comment_id"])
                if identity in seen_comments:
                    raise RuntimeError("Bot Memory returned duplicate Resolver comment audit entries")
                seen_comments.add(identity)
        watermark_range = run.get("watermark_range")
        if watermark_range is not None and (
            not isinstance(watermark_range, dict)
            or not isinstance(watermark_range.get("from"), str)
            or not isinstance(watermark_range.get("to"), str)
            or not isinstance(watermark_range.get("boundary_comment_ids"), list)
        ):
            raise RuntimeError("Bot Memory returned an invalid Resolver watermark range")
        parked_at_publish = run.get("parked_ticket_ids_at_publish")
        if parked_at_publish is not None and (
            not isinstance(parked_at_publish, list)
            or any(not KEY_RE.fullmatch(str(item)) for item in parked_at_publish)
            or len(set(parked_at_publish)) != len(parked_at_publish)
        ):
            raise RuntimeError("Bot Memory returned an invalid Resolver publication parking snapshot")
        for action_id, action in run["actions"].items():
            if not re.fullmatch(r"R-[1-9][0-9]*", action_id) or not isinstance(action, dict):
                raise RuntimeError("Bot Memory returned an invalid Coordinator Resolver action")
            if action.get("status") not in {"proposed", "accepted", "rejected", "needs_human_review"}:
                raise RuntimeError("Bot Memory returned an invalid Coordinator Resolver action status")
    return document


def read(control_key: str) -> dict:
    if not KEY_RE.fullmatch(control_key):
        raise ValueError("Invalid control key for Coordinator Resolver state")
    memory, cleanup = resolve_memory_tools()
    memory_task, _ = _helpers()
    try:
        task, documents = memory_task(memory, control_key, allow_missing=True)
        if task is None or not any(item.get("name") == NAME for item in documents):
            return {"control_key": control_key, "runs": {}}
        document = memory("task_document_get", {
            "external_key": control_key, "source_type": "jira", "name": NAME,
        })
        return _validate(document, control_key)["data"]
    finally:
        cleanup()


def write(control_key: str, parent_key: str, title: str, data: dict) -> dict:
    if (
        not KEY_RE.fullmatch(control_key) or not KEY_RE.fullmatch(parent_key)
        or not isinstance(data, dict) or data.get("control_key") != control_key
        or not isinstance(data.get("runs"), dict)
    ):
        raise ValueError("Invalid Coordinator Resolver state")
    if not os.environ.get("BOT_INSTANCE_ID"):
        raise RuntimeError("BOT_INSTANCE_ID is required for Coordinator Resolver state")
    memory, cleanup = resolve_memory_tools()
    memory_task, ensure_task = _helpers()
    try:
        ensure_task(control_key, title, parent_key)
        _, docs = memory_task(memory, control_key)
        meta = next((item for item in docs if item.get("name") == NAME), None)
        identity = {"external_key": control_key, "source_type": "jira", "name": NAME}
        payload = {**identity, "data": data}
        if meta is None:
            saved = memory("task_document_create", payload)
        else:
            current = _validate(memory("task_document_get", identity), control_key)
            saved = memory("task_document_update", {
                **payload, "expected_id": current["id"], "expected_revision": current["revision"],
            })
        if saved is None:
            saved = memory("task_document_get", identity)
        verified = _validate(saved, control_key)
        if verified["data"] != data:
            raise RuntimeError("Bot Memory did not confirm Coordinator Resolver state")
        return verified["data"]
    finally:
        cleanup()

