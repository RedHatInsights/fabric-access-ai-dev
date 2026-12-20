#!/usr/bin/env python3
"""Schema and semantic validation for Coordinator planner task documents."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

from planner_memory_tools import resolve_memory_tools

DOC_NAME = "planner-plan-v1"
SCHEMA_PATH = Path(__file__).parent / "schemas" / "planner-plan.schema.json"
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
COMMENT_ID_RE = re.compile(r"^[1-9][0-9]*$")


class TaskDocumentError(RuntimeError):
    """Planner task document is absent, invalid, or could not be persisted safely."""


def snapshot_digest(snapshot: dict) -> str:
    raw = json.dumps(snapshot, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _validate_repository_review(record: object, *, published: bool = False) -> dict:
    if not isinstance(record, dict):
        raise TaskDocumentError("Planner repository review must be an object")
    manifest = record["validation_manifest"]
    if (
        record["plan_version"] != manifest["plan_version"]
        or record["ticket_snapshot_hash"] != manifest["ticket_snapshot_hash"]
        or record["ticket_snapshot_hash"] != snapshot_digest(record["ticket_snapshot"])
    ):
        raise TaskDocumentError("Planner repository review snapshot or version is inconsistent")
    expected = {item["key"] for item in manifest["implementation_tickets"]}
    if set(record["ticket_snapshot"]) != expected:
        raise TaskDocumentError("Planner repository review and ticket snapshot cover different Jira tickets")
    if record["comment_id"] is None and published:
        raise TaskDocumentError("Published planner repository review needs a Jira comment receipt")
    if not isinstance(record["request_id"], str) or not re.fullmatch(r"[0-9a-f]{64}", record["request_id"]):
        raise TaskDocumentError("Planner repository review request ID is invalid")

    from repository_review import validate_review

    review = {"tickets": record["tickets"]}
    errors = validate_review(review, {
        "implementation_tickets": manifest["implementation_tickets"],
        "available_repositories": manifest["available_repositories"],
        "placement_required": manifest.get("placement_required", False),
    })
    if errors:
        raise TaskDocumentError("Planner repository review failed semantic validation: " + "; ".join(errors[:8]))
    hints = set(record["repository_label_hints"])
    unresolved = sorted({
        item["ticket_id"] for item in record["tickets"]
        if item["repository"] is None or f"repo:{item['repository']}" not in hints
    })
    if record["needs_info"] != unresolved:
        raise TaskDocumentError("Planner repository review needs_info does not match its mappings and labels")
    return record


def validate_state(value: object, control_key: str, parent_key: str | None = None) -> dict:
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise TaskDocumentError("JSON Schema validator is unavailable; planner state was not stored") from exc
    if not isinstance(value, dict):
        raise TaskDocumentError("Planner task state must be a JSON object")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if errors:
        first = errors[0]
        path = ".".join(str(part) for part in first.absolute_path) or "$"
        raise TaskDocumentError(f"Planner task state failed JSON Schema at {path} (rule: {first.validator})")

    if value["task_key"] != control_key or value["control_key"] != control_key:
        raise TaskDocumentError("Planner task document identity does not match its Jira control ticket")
    if "minor_revision" in value and (type(value["minor_revision"]) is not int or value["minor_revision"] < 0):
        raise TaskDocumentError("Planner minor_revision must be a non-negative integer")
    if "change_log" in value and not isinstance(value["change_log"], list):
        raise TaskDocumentError("Planner change_log must be an array")
    if parent_key is not None and value["parent_key"] != parent_key:
        raise TaskDocumentError("Planner task document parent no longer matches the Jira control ticket")
    if value["parent_key"] != value["validation_manifest"]["parent"]["key"]:
        raise TaskDocumentError("Planner task document parent does not match its validation manifest")
    manifest = value["validation_manifest"]
    resolver_refs = value.get("resolver_plan_action_refs", [])
    resolver_source_version = value.get("resolver_plan_source_version")
    draft_guard = manifest.get("incremental_plan_guard")
    if resolver_refs:
        if type(resolver_source_version) is not int or resolver_source_version < 1:
            raise TaskDocumentError("Resolver Planner action references need a source plan version")
        if value["status"] == "prepared":
            expected_refs = draft_guard.get("action_refs") if isinstance(draft_guard, dict) else None
            if expected_refs != resolver_refs or draft_guard.get("plan_version") != resolver_source_version:
                raise TaskDocumentError("Prepared Planner action references differ from the incremental guard")
        elif draft_guard is not None:
            raise TaskDocumentError("Published planner state must not keep a draft-only incremental guard")
    elif resolver_source_version is not None:
        raise TaskDocumentError("Planner Resolver source version has no action references")
    if (
        value["plan_version"] != manifest["plan_version"]
        or value["input_snapshot_hash"] != manifest["ticket_snapshot_hash"]
        or value["input_snapshot_hash"] != snapshot_digest(value["ticket_snapshot"])
    ):
        raise TaskDocumentError("Planner task document version or ticket snapshot hashes are inconsistent")
    snapshot_keys = set(value["ticket_snapshot"])
    implementation_keys = {
        item["key"] for item in manifest["implementation_tickets"]
    }
    if snapshot_keys != implementation_keys:
        raise TaskDocumentError("Planner validation manifest and ticket snapshot cover different Jira tickets")
    if snapshot_keys.intersection(manifest.get("deferred_placement_keys", [])):
        raise TaskDocumentError("Planner ticket snapshot includes work still waiting for placement")
    if value["status"] == "mapping":
        if value["plan"] is not None or value["repository_review"] is not None or "publication_input" in value:
            raise TaskDocumentError("Repository-mapping state cannot contain a plan")
        pending = _validate_repository_review(value["pending_repository_review"])
        if (
            pending["request_comment_id"] != value["request_comment_id"]
            or pending["plan_version"] != value["plan_version"]
            or pending["ticket_snapshot_hash"] != value["input_snapshot_hash"]
            or pending["validation_manifest"] != manifest
            or pending["ticket_snapshot"] != value["ticket_snapshot"]
        ):
            raise TaskDocumentError("Repository-mapping state and pending review do not match")
    else:
        plan = value["plan"]
        if (
            value["plan_version"] != plan["plan_version"]
            or value["input_snapshot_hash"] != plan["input_snapshot_hash"]
        ):
            raise TaskDocumentError("Planner plan version or ticket snapshot hash is inconsistent")
        if plan["epic_key"] != value["parent_key"]:
            raise TaskDocumentError("Planner plan Epic does not match the task document parent")
        review_record = value["repository_review"]
        if review_record is None:
            if manifest["implementation_tickets"] and not manifest.get("placement_required"):
                raise TaskDocumentError("Planner plans with existing tickets require a repository review")
        else:
            review = _validate_repository_review(review_record, published=True)
            if (
                value.get("publication_input", review["request_id"]) != review["request_id"]
                or review["request_comment_id"] != value["request_comment_id"]
                or review["plan_version"] != value["plan_version"]
                or review["ticket_snapshot_hash"] != value["input_snapshot_hash"]
                or review["validation_manifest"] != manifest
                or review["ticket_snapshot"] != value["ticket_snapshot"]
            ):
                raise TaskDocumentError("Planner plan and repository review do not match")
        # The JSON Schema checks shape; this contract checks cross-field planning
        # rules: proposal IDs, dependencies, readiness, routing, criteria, and graph.
        planner_dir = Path(__file__).parent
        if str(planner_dir) not in sys.path:
            sys.path.insert(0, str(planner_dir))
        from plan_contract import validate_plan

        contract_errors = validate_plan(plan, manifest)
        if contract_errors:
            raise TaskDocumentError("Planner plan failed semantic validation: " + "; ".join(contract_errors[:8]))
    previous_review = value.get("previous_repository_review")
    if previous_review is not None:
        _validate_repository_review(previous_review, published=True)
    pending_review = value.get("pending_repository_review")
    if pending_review is not None and value["status"] != "mapping":
        pending = _validate_repository_review(pending_review)
        if value["status"] != "published":
            raise TaskDocumentError("Only a published plan can keep a pending repository review")
        if (
            pending["request_comment_id"] == value["request_comment_id"]
            or pending["plan_version"] != value["plan_version"] + 1
        ):
            raise TaskDocumentError("Pending repository review must belong to the next planner request")
    if value["status"] == "published" and not COMMENT_ID_RE.fullmatch(value["published_comment_id"]):
        raise TaskDocumentError("Published planner state needs a valid Jira comment ID")
    review_workflow = Path(__file__).resolve().parents[5] / "instance" / "rbac-config-review" / "agent" / "workflows" / "review-only"
    if str(review_workflow) not in sys.path:
        sys.path.insert(0, str(review_workflow))
    from public_comment_safety import ensure_public_content

    # The schema checks the publication fingerprint as a SHA-256 digest.
    # Scan the remaining content for recognizable credentials and personal data.
    scannable = {key: item for key, item in value.items() if key != "publication_input"}
    ensure_public_content(
        json.dumps(scannable, ensure_ascii=False), "Stored planner state", allow_email_addresses=True,
    )
    return value


def _memory_task(memory_call, control_key: str, *, allow_missing: bool = False) -> tuple[dict | None, list[dict]]:
    instance_id = os.environ.get("BOT_INSTANCE_ID", "")
    if not instance_id:
        raise TaskDocumentError("BOT_INSTANCE_ID is required for planner task documents")
    task = memory_call("task_get", {"external_key": control_key, "source_type": "jira"})
    if task is None and allow_missing:
        return None, []
    if (
        not isinstance(task, dict)
        or task.get("external_key") != control_key
        or task.get("source_type") != "jira"
        or task.get("instance_id") != instance_id
    ):
        raise TaskDocumentError("Selected Coordinator task is unavailable or owned by another instance")
    documents = memory_call("task_document_list", {"external_key": control_key, "source_type": "jira"})
    if not isinstance(documents, list) or any(not isinstance(item, dict) for item in documents):
        raise TaskDocumentError("Bot Memory could not list Coordinator task documents")
    return task, documents


def ensure_task_record(control_key: str, title: str, parent_key: str) -> dict:
    """Create the planner's Bot Memory task on first use, without duplicating it."""
    instance_id = os.environ.get("BOT_INSTANCE_ID", "")
    if not instance_id:
        raise TaskDocumentError("BOT_INSTANCE_ID is required for planner task documents")
    if not KEY_RE.fullmatch(control_key) or not KEY_RE.fullmatch(parent_key):
        raise TaskDocumentError("Planner task identity must use Jira issue keys")

    memory_call, cleanup = resolve_memory_tools()
    try:
        task = memory_call("task_get", {"external_key": control_key, "source_type": "jira"})
        if task is None:
            capacity = memory_call("task_check_capacity", {"instance_id": instance_id})
            if not isinstance(capacity, dict) or type(capacity.get("has_capacity")) is not bool:
                raise TaskDocumentError("Bot Memory returned an invalid task capacity response")
            if not capacity["has_capacity"]:
                raise TaskDocumentError("Coordinator task capacity is full; no planner task was created")
            try:
                task = memory_call("task_add", {
                    "external_key": control_key,
                    "source_type": "jira",
                    "instance_id": instance_id,
                    "repo": "coordinator",
                    "branch": "n/a",
                    "title": title.strip() or control_key,
                    "summary": "Drafting or updating the validated project plan",
                    "status": "in_progress",
                    "category": "grooming",
                    "metadata": {
                        "parent_key": parent_key,
                        "last_step": "planner_request_received",
                        "next_step": "build_planner_context",
                    },
                })
            except Exception:
                # A concurrent planner may have claimed the same control ticket
                # after our initial lookup. Re-read and accept only that exact
                # same-instance task; otherwise preserve the original failure.
                task = memory_call("task_get", {"external_key": control_key, "source_type": "jira"})
                if task is None:
                    raise

        if (not isinstance(task, dict) or task.get("external_key") != control_key
                or task.get("source_type") != "jira" or task.get("instance_id") != instance_id):
            raise TaskDocumentError("Selected Coordinator task is unavailable or owned by another instance")
        return task
    finally:
        cleanup()


def read_state(control_key: str, parent_key: str | None = None) -> dict | None:
    memory_call, cleanup = resolve_memory_tools()
    try:
        task, documents = _memory_task(memory_call, control_key, allow_missing=True)
        if task is None:
            return None
        if not any(item.get("name") == DOC_NAME for item in documents):
            return None
        result = memory_call("task_document_get", {
            "external_key": control_key,
            "name": DOC_NAME,
            "source_type": "jira",
        })
        if not isinstance(result, dict) or result.get("name") != DOC_NAME:
            raise TaskDocumentError("Bot Memory could not read the Coordinator task document")
        state = validate_state(result.get("data"), control_key, parent_key)
        return {"id": result.get("id"), "revision": result.get("revision"), "data": state}
    finally:
        cleanup()


def store_state(control_key: str, state: object, *, restart_from: dict | None = None) -> dict:
    value = validate_state(state, control_key)
    memory_call, cleanup = resolve_memory_tools()
    try:
        _task, documents = _memory_task(memory_call, control_key)
        current_meta = next((item for item in documents if item.get("name") == DOC_NAME), None)
        if current_meta is None:
            if restart_from is not None:
                raise TaskDocumentError("Planner draft disappeared during refresh")
            saved = memory_call("task_document_create", {
                "external_key": control_key,
                "name": DOC_NAME,
                "source_type": "jira",
                "data": value,
            })
        else:
            current = memory_call("task_document_get", {
                "external_key": control_key,
                "name": DOC_NAME,
                "source_type": "jira",
            })
            if not isinstance(current, dict) or not isinstance(current.get("data"), dict):
                raise TaskDocumentError("Existing Coordinator task document cannot be read safely")
            previous = validate_state(current["data"], control_key)
            if restart_from is not None and (
                current.get("id") != restart_from.get("id")
                or current.get("revision") != restart_from.get("revision")
                or previous != restart_from.get("data")
            ):
                raise TaskDocumentError("Planner draft changed during refresh; rebuild the context again")
            if value["plan_version"] < previous["plan_version"]:
                raise TaskDocumentError("Planner task document plan_version cannot move backwards")
            if value["plan_version"] > previous["plan_version"] + 1:
                raise TaskDocumentError("Planner task document plan_version cannot skip a request")
            placed_draft = (
                restart_from is not None
                and value["status"] == "prepared"
                and value["validation_manifest"].get("placement_required")
                and value["repository_review"] is None
                and value["parent_key"] == previous["parent_key"]
            )
            if value["plan_version"] == previous["plan_version"] and value != previous:
                minor_revision = (
                    previous["status"] == value["status"] == "published"
                    and value.get("minor_revision", 0) == previous.get("minor_revision", 0) + 1
                    and {key: item for key, item in previous.items()
                         if key not in {"plan", "validation_manifest", "minor_revision", "change_log"}}
                    == {key: item for key, item in value.items()
                        if key not in {"plan", "validation_manifest", "minor_revision", "change_log"}}
                    and isinstance(value.get("change_log"), list)
                    and len(value["change_log"]) >= len(previous.get("change_log", []))
                )
                allowed_publish = (
                    previous["status"] == "prepared"
                    and value["status"] == "published"
                    and previous["request_comment_id"] == value["request_comment_id"]
                    and previous["plan"] == value["plan"]
                    and previous.get("publication_input") == value.get("publication_input")
                    and previous["input_snapshot_hash"] == value["input_snapshot_hash"]
                    and previous["repository_review"] == value["repository_review"]
                    and previous["previous_repository_review"] == value["previous_repository_review"]
                    and previous["pending_repository_review"] is None
                    and value["pending_repository_review"] is None
                )
                pending_added = (
                    previous["status"] in {"mapping", "published"}
                    and {key: item for key, item in previous.items() if key != "pending_repository_review"}
                    == {key: item for key, item in value.items() if key != "pending_repository_review"}
                    and previous["pending_repository_review"] is None
                    and isinstance(value["pending_repository_review"], dict)
                    and value["pending_repository_review"]["comment_id"] is None
                )
                pending_receipt = (
                    previous["pending_repository_review"] is not None
                    and value["pending_repository_review"] is not None
                    and {key: item for key, item in previous["pending_repository_review"].items() if key != "comment_id"}
                    == {key: item for key, item in value["pending_repository_review"].items() if key != "comment_id"}
                    and previous["pending_repository_review"]["comment_id"] is None
                    and value["pending_repository_review"]["comment_id"] is not None
                    and {key: item for key, item in previous.items() if key != "pending_repository_review"}
                    == {key: item for key, item in value.items() if key != "pending_repository_review"}
                )
                initial_mapping_complete = (
                    previous["status"] == "mapping"
                    and value["status"] == "prepared"
                    and previous["request_comment_id"] == value["request_comment_id"]
                    and previous["pending_repository_review"] is not None
                    and previous["pending_repository_review"]["comment_id"] is not None
                    and value["repository_review"] == previous["pending_repository_review"]
                    and value["previous_repository_review"] == previous["previous_repository_review"]
                    and value["pending_repository_review"] is None
                )
                old_review = previous.get("pending_repository_review")
                if previous["status"] == "prepared":
                    old_review = previous.get("repository_review")
                new_review = value.get("pending_repository_review")
                restarted = (
                    restart_from is not None
                    and isinstance(old_review, dict) and isinstance(new_review, dict)
                    and new_review["request_id"] != old_review["request_id"]
                    and new_review["plan_version"] == old_review["plan_version"]
                    and new_review["comment_id"] is None
                    and value["parent_key"] == previous["parent_key"]
                    and (
                        (previous["status"] in {"mapping", "prepared"} and value["status"] == "mapping"
                         and value["previous_repository_review"] == previous["previous_repository_review"])
                        or (previous["status"] == value["status"] == "published"
                            and {key: item for key, item in previous.items() if key != "pending_repository_review"}
                            == {key: item for key, item in value.items() if key != "pending_repository_review"})
                    )
                )
                placed_refresh = (
                    placed_draft
                    and value["previous_repository_review"] == previous["previous_repository_review"]
                    and (
                        previous["status"] == "mapping"
                        or (previous["status"] == "prepared"
                            and previous.get("publication_input") is not None
                            and previous["publication_input"] != value.get("publication_input"))
                    )
                )
                if not (allowed_publish or pending_added or pending_receipt or initial_mapping_complete
                        or restarted or placed_refresh or minor_revision):
                    raise TaskDocumentError("Planner state cannot change within an existing plan version")
            elif value["plan_version"] == previous["plan_version"] + 1:
                pending = previous.get("pending_repository_review")
                allowed_new_plan = (
                    previous["status"] == "published"
                    and value["status"] == "prepared"
                    and isinstance(pending, dict)
                    and pending["comment_id"] is not None
                    and value["repository_review"] == pending
                    and value["previous_repository_review"] == previous["repository_review"]
                    and value["pending_repository_review"] is None
                    and value["request_comment_id"] == pending["request_comment_id"]
                    and value["plan_version"] == pending["plan_version"]
                )
                placed_next = (
                    placed_draft and previous["status"] == "published"
                    and value["request_comment_id"] != previous["request_comment_id"]
                    and value["previous_repository_review"] == previous["repository_review"]
                )
                if not (allowed_new_plan or placed_next):
                    raise TaskDocumentError("A new planner version must consume its published repository review")
            if previous == value:
                return {"stored": True, "id": current.get("id"), "revision": current.get("revision"), "unchanged": True}
            saved = memory_call("task_document_update", {
                "external_key": control_key,
                "name": DOC_NAME,
                "source_type": "jira",
                "data": value,
                "expected_id": current.get("id"),
                "expected_revision": current.get("revision"),
            })
        if not isinstance(saved, dict) or saved.get("name") != DOC_NAME:
            raise TaskDocumentError("Bot Memory did not confirm the Coordinator task document write")
        stored = validate_state(saved.get("data"), control_key)
        if stored != value:
            raise TaskDocumentError("Stored Coordinator task document differs from the validated input")
        return {"stored": True, "id": saved.get("id"), "revision": saved.get("revision"), "unchanged": False}
    finally:
        cleanup()
