#!/usr/bin/env python3
"""Restore one tracked review ledger inside the runner, without remote writes."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from uuid import uuid4

from memory_tools import resolve_memory_tools
from public_comment_safety import ensure_public_content
from publication_artifacts import ARTIFACT_PATHS, ArtifactError, digest, materialize, validate_bundle
from resolve_review_threads import bot_login
from review_ledger import (
    SHA_RE,
    REVIEW_NUMBER_RE,
    REVISION_RE,
    status_summary,
    write_cycle_ledger,
)
from task_document_state import read_state


class RestoreError(ValueError):
    """A restoration blocker safe to report without including remote input."""


def task_metadata(task_key: str, review_id: int | None = None) -> dict:
    instance_id = os.environ.get("BOT_INSTANCE_ID")
    if not instance_id:
        raise RestoreError("BOT_INSTANCE_ID is required")
    memory_call, memory_cleanup = resolve_memory_tools()
    try:
        task = memory_call("task_get", {"external_key": task_key, "source_type": "github"})
    finally:
        memory_cleanup()
    if (not isinstance(task, dict) or task.get("external_key") != task_key
            or task.get("source_type") != "github" or task.get("instance_id") != instance_id
            or task.get("status") not in ("in_progress", "pr_open", "pr_changes", "done")):
        raise RestoreError("Selected review task is unavailable, inactive, or owned by another instance")
    metadata = task.get("metadata")
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    if not isinstance(metadata, dict):
        raise RestoreError("Task metadata is unavailable")
    if review_id is not None and (
        type(metadata.get("review_id")) is not int or metadata["review_id"] != review_id
    ):
        raise RestoreError("Task's tracked review ID does not match preflight")
    return metadata


def require_current_revision(repo: str, pr: int, head: str, base: str) -> None:
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RestoreError("Could not read the selected GitHub PR")
    state = json.loads(result.stdout)
    if (not isinstance(state, dict) or state.get("state") != "open"
            or not isinstance(state.get("head"), dict) or state["head"].get("sha") != head
            or not isinstance(state.get("base"), dict) or state["base"].get("sha") != base):
        raise RestoreError("Selected PR is no longer open at the pinned head and base")


def pending_payload(metadata: dict, repo: str, pr: int, head: str, base: str,
                    state: dict) -> dict:
    pending = metadata.get("pending_publication")
    if (not isinstance(pending, dict) or pending.get("repo") != repo
            or type(pending.get("pr")) is not int or pending["pr"] != pr
            or pending.get("head_sha") != head or pending.get("base_sha") != base
            or pending.get("operation") not in ("review", "verify")):
        raise RestoreError("No matching pending publication for the selected revision")
    body = pending.get("publication_body")
    publication = pending.get("publication_json")
    if not isinstance(body, str) or not isinstance(publication, dict) or publication.get("body") != body:
        raise RestoreError("Pending publication is missing its exact prepared body")
    if pending.get("publication_sha256") != digest(publication):
        raise RestoreError("Pending prepared publication digest does not match")
    ensure_public_content(body, "Pending status review")
    update_count = pending.get("update_count")
    if (type(update_count) is not int or update_count < 0
            or update_count != state["update_count"]
            or REVISION_RE.findall(body) != [(head, base)]
            or REVIEW_NUMBER_RE.findall(body) != [str(update_count + 1)]
            or "<!-- dev-review-bot:review-ledger:v1:" in body
            or "<!-- dev-review-bot:risk-assessment:v1:" in body
            or state["head_sha"] != head or state["base_sha"] != base):
        raise RestoreError("Pending publication ledger does not match its revision or count")
    try:
        verification = pending["operation"] == "verify"
        artifacts = validate_bundle(
            pending.get("publication_artifacts"), repo, pr, head, base, verification=verification,
        )
        risk_assessment = state["risk_assessment"]
        stored_risk = (
            {key: value for key, value in risk_assessment.items() if key != "stale"}
            if isinstance(risk_assessment, dict) and risk_assessment.get("stale") is False
            else risk_assessment
        )
        if (artifacts["ledger"] != state["findings"]
                or artifacts["risk_assessment"] != stored_risk):
            raise ArtifactError("Pending publication artifacts do not match the task document")
        artifact_paths = materialize(
            pending.get("publication_artifacts"), Path("data/review-context/restored-publications")
            / f"{repo.replace('/', '--')}--{pr}--{head[:12]}--{base[:12]}--{uuid4().hex[:8]}",
            repo, pr, head, base, publication, verification=verification,
        )
    except ArtifactError as exc:
        raise RestoreError(str(exc)) from exc
    durable_state = {
        key: value for key, value in pending.items()
        if key not in {"publication_json", "publication_body", "publication_sha256", "publication_artifacts"}
    }
    restored_state = {
        **durable_state,
        "publication_json_path": artifact_paths["publication"],
        "manifest_path": None,
        **{field: artifact_paths[name] for name, field in ARTIFACT_PATHS.items()},
    }
    state_path = Path(artifact_paths["publication"]).parent / "pending-state.json"
    state_path.write_text(json.dumps(restored_state, ensure_ascii=False, indent=2) + "\n")
    return {
        "head_sha": head,
        "base_sha": base,
        "update_count": update_count,
        "status_summary": status_summary(body),
        "artifact_paths": artifact_paths,
        "pending_state_path": str(state_path.resolve()),
    }


def tracked_review(repo: str, pr: int, review_id: int, bot: str) -> str:
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}/reviews/{review_id}"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RestoreError("Could not read the tracked GitHub status review")
    review = json.loads(result.stdout)
    author = (review.get("user") or {}).get("login") if isinstance(review, dict) else None
    body = review.get("body") if isinstance(review, dict) else None
    if (not isinstance(author, str) or author.casefold() != bot.casefold()
            or review.get("state") != "COMMENTED" or not isinstance(body, str)):
        raise RestoreError("Tracked review is unavailable or not owned by this bot")
    # The task document, not this comment, owns findings and risk. A tracked
    # summary can still describe the previous revision if a task-document or
    # publication metadata write was interrupted; it is safe to update that
    # bot-owned summary after the live PR pair is rechecked. Historical
    # payloads are ignored and the body is never decoded.
    return status_summary(body)


def require_pending_review(repo: str, pr: int, review_id: int, head: str, bot: str) -> None:
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}/reviews/{review_id}"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RestoreError("Could not read the pending GitHub review")
    review = json.loads(result.stdout)
    author = (review.get("user") or {}).get("login") if isinstance(review, dict) else None
    if (not isinstance(author, str) or author.casefold() != bot.casefold()
            or review.get("state") != "PENDING" or review.get("body") != ""
            or review.get("commit_id") != head):
        raise RestoreError("Tracked pending review is not an empty draft for this bot and revision")
    comments_result = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}/reviews/{review_id}/comments",
         "--paginate", "--slurp"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if comments_result.returncode:
        raise RestoreError("Could not inspect pending GitHub review comments")
    pages = json.loads(comments_result.stdout)
    if (not isinstance(pages, list) or any(not isinstance(page, list) for page in pages)
            or any(pages)):
        raise RestoreError("Tracked pending review has comments and cannot be reused")


def restore(repo: str, pr: int, head: str, base: str, review_id: int | None,
            task_key: str, use_pending: bool = False,
            allow_missing_state: bool = False) -> dict:
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or any(part in (".", "..") for part in repo.split("/"))
            or pr < 1 or (review_id is not None and review_id < 1)
            or not SHA_RE.fullmatch(head) or not SHA_RE.fullmatch(base)
            or task_key != f"review-only:github:{repo}#{pr}"):
        raise RestoreError("Invalid repository, PR, revision, task key, or review ID")
    require_current_revision(repo, pr, head, base)
    stored = read_state(task_key, repo, pr)
    if stored is None:
        if allow_missing_state:
            path = write_cycle_ledger(repo, pr, head, base, [])
            risk_path = Path(path).with_suffix(".risk.json")
            risk_path.write_text("null\n", encoding="utf-8")
            return {
                "ledger_path": str(Path(path).resolve()),
                "risk_assessment_path": str(risk_path.resolve()),
                "source": "fresh",
                "update_count": 0,
                "reinitialized": True,
            }
        raise RestoreError(
            "Saved review state is missing from Bot Memory. Existing comment payloads are not imported; "
            "request /review-bot re-review to create a fresh ledger."
        )
    payload = dict(stored["data"])
    metadata = task_metadata(task_key, review_id)
    if use_pending:
        if review_id is None:
            raise RestoreError("Pending publication requires a tracked review ID")
        saved = metadata.get("pending_publication")
        if isinstance(saved, dict) and saved.get("operation") == "verify":
            tracked_review(repo, pr, review_id, bot_login())
        else:
            require_pending_review(repo, pr, review_id, head, bot_login())
        pending = pending_payload(metadata, repo, pr, head, base, payload)
        payload["status_summary"] = pending["status_summary"]
    elif review_id is not None:
        payload["status_summary"] = tracked_review(repo, pr, review_id, bot_login())
    require_current_revision(repo, pr, head, base)
    if use_pending:
        path = pending["artifact_paths"].get("ledger")
        risk_path = pending["artifact_paths"].get("risk_assessment")
    else:
        path = None
        risk_path = None
    if not isinstance(path, str):
        path = str(Path(write_cycle_ledger(repo, pr, head, base, payload["findings"])).resolve())
        risk_path = str(Path(path).with_suffix(".risk.json").resolve())
        Path(risk_path).write_text(json.dumps(payload["risk_assessment"], indent=2) + "\n", encoding="utf-8")
    result = {
        "ledger_path": path,
        "risk_assessment_path": risk_path,
        "source": "pending" if use_pending else "review",
        "update_count": payload["update_count"],
        "pr_summary": payload.get("status_summary"),
    }
    if use_pending:
        result["publication_artifacts"] = pending["artifact_paths"]
        result["pending_state_path"] = pending["pending_state_path"]
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--review-id", type=int)
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--pending", action="store_true", help="Restore only for an existing publication retry")
    parser.add_argument("--allow-missing-state", action="store_true",
                        help="Initialize an empty ledger only for a preflight-approved re-review")
    args = parser.parse_args()
    try:
        result = restore(args.repo, args.pr, args.head_sha, args.base_sha,
                         args.review_id, args.task_key, args.pending, args.allow_missing_state)
    except RestoreError as exc:
        parser.exit(1, f"Ledger restoration blocked: {exc}\n")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, AttributeError, TypeError):
        # Existing GitHub helpers can include remote output in error messages.
        # Do not send that output (or the fetched body) to the caller.
        parser.exit(1, "Ledger restoration blocked: could not validate the tracked ledger inputs\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
