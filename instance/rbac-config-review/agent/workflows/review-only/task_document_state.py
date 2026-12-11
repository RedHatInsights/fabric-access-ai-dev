#!/usr/bin/env python3
"""Read and write schema-validated review state in Bot Memory task documents."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from memory_tools import resolve_memory_tools
from public_comment_safety import ensure_public_content
from review_ledger import public_ledger

DOC_NAME = "review-ledger-v1"
SCHEMA_PATH = Path(__file__).parent / "schemas" / "review-state.schema.json"


class TaskDocumentError(RuntimeError):
    """Task document is missing, invalid, or could not be safely persisted."""


class TaskDocumentValidationError(TaskDocumentError):
    """Review state failed schema or ledger validation."""


class TerminalFindingEditError(TaskDocumentError):
    """The proposed state unexpectedly changed a terminal finding."""

    def __init__(self, finding_id: str, document_id: int | None, revision: int | None):
        super().__init__(
            f"Terminal finding {finding_id} changed unexpectedly. "
            "Inspect the saved ledger and current evidence before retrying."
        )
        self.finding_id = finding_id
        self.document_id = document_id
        self.revision = revision


def _allowed_terminal_change(old: dict, new: dict, findings: list[dict]) -> bool:
    expected = dict(old)
    decision = expected.pop("human_decision", None)
    participant = old.get("category") == "participant_feedback"
    if old["status"] == "rejected" and (decision or participant):
        expected["status"] = "open"
    if new == expected:
        return True
    if not participant or new["status"] != "superseded":
        return False
    # The evidence gate preserves a source comment's old version and adds
    # a new C entry when that comment was edited.
    expected.update(
        status="superseded", disposition="informational", status_note=new.get("status_note"),
    )
    return new == expected and any(
        item["id"].startswith("C")
        and item.get("source_comment_key") == old.get("source_comment_key")
        and item.get("source_comment_updated_at") != old.get("source_comment_updated_at")
        for item in findings
    )


def validate_state(value: object, task_key: str, repo: str, pr: int) -> dict:
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise TaskDocumentError("JSON Schema validator is unavailable; review state was not stored") from exc
    if not isinstance(value, dict):
        raise TaskDocumentValidationError("Review task state must be a JSON object")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda err: list(err.absolute_path))
    if errors:
        first = errors[0]
        path = "$" + "".join(
            f"[{item}]" if isinstance(item, int) else f".{item}" for item in first.absolute_path
        )
        message = f"Review task document {DOC_NAME} failed JSON Schema at {path} ({first.validator})."
        if first.validator == "additionalProperties":
            properties = first.schema.get("properties", {})
            if properties:
                message += f" Allowed fields are {', '.join(sorted(properties))}."
        raise TaskDocumentValidationError(message)
    if value.get("task_key") != task_key or task_key != f"review-only:github:{repo}#{pr}":
        raise TaskDocumentValidationError("Review task state identity does not match the selected GitHub PR task")
    normalized = public_ledger(value.get("findings"))
    if normalized != value.get("findings"):
        raise TaskDocumentValidationError("Review task state findings are not in canonical public-ledger form")
    for prefix in ("F", "C"):
        ids = [finding["id"] for finding in normalized if finding["id"].startswith(prefix)]
        expected_ids = [f"{prefix}{index}" for index in range(1, len(ids) + 1)]
        if ids != expected_ids:
            raise TaskDocumentValidationError(f"Review {prefix} IDs must be contiguous and ordered")
    for index, finding in enumerate(normalized):
        location = finding.get("location")
        if location is not None:
            path = location["file"]
            if path.startswith(("/", "\\")) or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
                raise TaskDocumentValidationError(f"Review finding F{index + 1} has an unsafe repository path")
        for reference in finding.get("refs", []):
            if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", reference["repo"]):
                raise TaskDocumentValidationError(f"Review finding F{index + 1} has an invalid repository reference")
    risk = value.get("risk_assessment")
    if risk is not None:
        stale = risk.get("head_sha") != value.get("head_sha") or risk.get("base_sha") != value.get("base_sha")
        if risk.get("stale") is not stale:
            raise TaskDocumentValidationError("Risk assessment stale flag does not match its stored revisions")
        if len(risk.get("evidence_files", [])) != len(set(risk.get("evidence_files", []))):
            raise TaskDocumentValidationError("Risk assessment evidence files must be unique")
        for path in risk.get("evidence_files", []):
            if path.startswith(("/", "\\")) or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
                raise TaskDocumentValidationError("Risk assessment evidence file must be a safe relative repository path")
        ensure_public_content(json.dumps(risk, ensure_ascii=False), "Stored risk assessment")
    return value


def _task_documents(task_key: str, source_type: str, memory_call) -> tuple[dict, list[dict]]:
    instance_id = os.environ.get("BOT_INSTANCE_ID", "")
    if not instance_id:
        raise TaskDocumentError("BOT_INSTANCE_ID is required for review task documents")
    task = memory_call("task_get", {"external_key": task_key, "source_type": source_type})
    if (not isinstance(task, dict) or task.get("external_key") != task_key
            or task.get("source_type") != source_type or task.get("instance_id") != instance_id):
        raise TaskDocumentError("Selected review task is unavailable or owned by another instance")
    documents = memory_call("task_document_list", {"external_key": task_key, "source_type": source_type})
    if not isinstance(documents, list) or any(not isinstance(item, dict) for item in documents):
        raise TaskDocumentError("Bot Memory could not list review task documents")
    return task, documents


def read_state(task_key: str, repo: str, pr: int) -> dict | None:
    memory_call, cleanup = resolve_memory_tools()
    try:
        task, documents = _task_documents(task_key, "github", memory_call)
        item = next((doc for doc in documents if doc.get("name") == DOC_NAME), None)
        if item is None:
            return None
        result = memory_call("task_document_get", {
            "external_key": task_key, "name": DOC_NAME, "source_type": "github",
        })
        if not isinstance(result, dict) or result.get("name") != DOC_NAME:
            raise TaskDocumentError("Bot Memory could not read the review task document")
        state = validate_state(result.get("data"), task_key, repo, pr)
        return {"id": result.get("id"), "revision": result.get("revision"), "data": state, "task": task}
    finally:
        cleanup()


def store_state(task_key: str, repo: str, pr: int, state: object, *,
                verification: bool = False) -> dict:
    state = validate_state(state, task_key, repo, pr)
    memory_call, cleanup = resolve_memory_tools()
    try:
        _task, documents = _task_documents(task_key, "github", memory_call)
        current_meta = next((doc for doc in documents if doc.get("name") == DOC_NAME), None)
        if current_meta is None:
            if verification:
                raise TaskDocumentValidationError("Verification requires an existing review task document")
            if state["update_count"] != 0:
                raise TaskDocumentValidationError("A new review task document must start at update_count 0")
            saved = memory_call("task_document_create", {
                "external_key": task_key, "name": DOC_NAME, "source_type": "github", "data": state,
            })
        else:
            current = memory_call("task_document_get", {
                "external_key": task_key, "name": DOC_NAME, "source_type": "github",
            })
            if not isinstance(current, dict) or not isinstance(current.get("data"), dict):
                raise TaskDocumentError("Existing review task document cannot be read safely")
            previous = validate_state(current["data"], task_key, repo, pr)
            if state["update_count"] < previous["update_count"]:
                raise TaskDocumentValidationError("Review task document update_count cannot move backwards")
            if state["update_count"] > previous["update_count"] + 1:
                raise TaskDocumentValidationError("Review task document update_count cannot skip a review cycle")
            same_count = state["update_count"] == previous["update_count"]
            if verification and not same_count:
                raise TaskDocumentValidationError("Verification must keep the current review update_count")
            if not verification and same_count and previous != state:
                raise TaskDocumentValidationError("Review task document cannot change at the same update_count")
            old_findings = {finding["id"]: finding for finding in previous["findings"]}
            new_findings = {finding["id"]: finding for finding in state["findings"]}
            if not old_findings.keys() <= new_findings.keys():
                raise TaskDocumentValidationError("Review task document cannot remove previously recorded findings")
            if verification:
                if any(key.startswith("F") for key in new_findings.keys() - old_findings.keys()):
                    raise TaskDocumentValidationError("Verification cannot add new code findings")
                prior_risk = previous["risk_assessment"]
                if prior_risk is not None:
                    prior_risk = {
                        **prior_risk,
                        "stale": prior_risk["head_sha"] != state["head_sha"]
                        or prior_risk["base_sha"] != state["base_sha"],
                    }
                if state["risk_assessment"] != prior_risk:
                    raise TaskDocumentValidationError("Verification must preserve the prior risk assessment")
            for finding_id, old in old_findings.items():
                new = new_findings[finding_id]
                if (old["status"] in {"addressed", "rejected"} and new != old
                        and not _allowed_terminal_change(old, new, state["findings"])):
                    raise TerminalFindingEditError(finding_id, current.get("id"), current.get("revision"))
            if previous == state:
                return {"stored": True, "id": current.get("id"), "revision": current.get("revision"), "unchanged": True}
            saved = memory_call("task_document_update", {
                "external_key": task_key, "name": DOC_NAME, "source_type": "github", "data": state,
                "expected_id": current.get("id"), "expected_revision": current.get("revision"),
            })
        if not isinstance(saved, dict) or saved.get("name") != DOC_NAME:
            raise TaskDocumentError("Bot Memory did not confirm the review task document write")
        verified = validate_state(saved.get("data"), task_key, repo, pr)
        if verified != state:
            raise TaskDocumentError("Stored review task document differs from the validated input")
        return {"stored": True, "id": saved.get("id"), "revision": saved.get("revision"), "unchanged": False}
    finally:
        cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    get = commands.add_parser("get")
    get.add_argument("--task-key", required=True)
    get.add_argument("--repo", required=True)
    get.add_argument("--pr", type=int, required=True)
    get.add_argument("--output", type=Path)
    save = commands.add_parser("save")
    save.add_argument("--task-key", required=True)
    save.add_argument("--repo", required=True)
    save.add_argument("--pr", type=int, required=True)
    save.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "get":
            current = read_state(args.task_key, args.repo, args.pr)
            if current is None:
                print(json.dumps({"status": "missing", "next_step": "/review-bot re-review"}))
                return
            if args.output:
                args.output.write_text(json.dumps(current["data"], indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"status": "ok", "revision": current["revision"], "data": current["data"]}))
        else:
            state = json.loads(args.state.read_text(encoding="utf-8"))
            print(json.dumps(store_state(args.task_key, args.repo, args.pr, state)))
    except (OSError, ValueError, TaskDocumentError) as exc:
        parser.exit(1, f"Review task document: {exc}\n")


if __name__ == "__main__":
    main()
