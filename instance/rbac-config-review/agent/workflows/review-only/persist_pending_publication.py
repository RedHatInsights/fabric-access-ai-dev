#!/usr/bin/env python3
"""Persist prepared review publication state through Bot Memory MCP."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from memory_tools import resolve_memory_tools
from post_review import load_comment_links, resolve_finding_links
from publication_artifacts import (
    ARTIFACT_PATHS,
    MAX_ARTIFACT_BYTES,
    ArtifactError,
    canonical,
    collect_cycle_artifacts,
    digest,
    load_json,
    validate_bundle,
)
from public_comment_safety import PublicContentError, ensure_public_content
from review_ledger import LedgerError, append_to_body
from task_document_state import TaskDocumentValidationError, TerminalFindingEditError, store_state


SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TERMINAL_EDIT_LIMIT = 2
TERMINAL_EDIT_KEY = "publication_terminal_edit_retry"


@dataclass(frozen=True)
class PublicationScope:
    head_sha: str
    base_sha: str
    operation: str


def record_publication_blocker(
    task_key: str, state_path: Path, *, scope: PublicationScope | None = None,
    terminal_edit: TerminalFindingEditError | None = None,
) -> str | None:
    if not re.fullmatch(r"review-only:github:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*", task_key):
        return "the task key does not identify a GitHub review"
    if scope is None:
        try:
            state = load_json(state_path, "pending publication state")
        except ArtifactError:
            return "pending state is unreadable and no dispatched revision was supplied"
        if not isinstance(state, dict) or state.get("operation") not in ("review", "verify"):
            return "pending state has no recognized publication operation"
        head, base = state.get("head_sha"), state.get("base_sha")
        if (not isinstance(head, str) or not SHA_RE.fullmatch(head)
                or not isinstance(base, str) or not SHA_RE.fullmatch(base)
                or task_key != f"review-only:github:{state.get('repo')}#{state.get('pr')}"):
            return "pending state does not identify the selected task and revision"
        scope = PublicationScope(head, base, state["operation"])
    head, base = scope.head_sha, scope.base_sha

    memory_call, cleanup = resolve_memory_tools()
    try:
        selector = {"external_key": task_key, "source_type": "github"}
        current = memory_call("task_get", selector)
        instance_id = os.environ.get("BOT_INSTANCE_ID")
        if (not isinstance(current, dict) or not instance_id
                or current.get("external_key") != task_key or current.get("source_type") != "github"
                or current.get("instance_id") != instance_id
                or current.get("status") != "in_progress"):
            return "review task is outside this instance or no longer in progress"
        metadata = current.get("metadata")
        if (not isinstance(metadata, dict)
                or metadata.get("active_head_sha") != head or metadata.get("active_base_sha") != base):
            return "the task is no longer working on this revision"
        pending = metadata.get("pending_publication")
        if isinstance(pending, dict) and pending.get("head_sha") == head and pending.get("base_sha") == base:
            return "a publication is already saved for this revision"
        if scope.operation == "verify" and not isinstance(metadata.get("pending_verification"), dict):
            return "the task no longer has an active verification"

        revision = {
            "head_sha": head,
            "base_sha": base,
            "operation": scope.operation,
        }
        changes: dict[str, object] = {TERMINAL_EDIT_KEY: None}
        retry = None
        if terminal_edit is not None:
            fingerprint = {
                **revision,
                "finding_id": terminal_edit.finding_id,
                "document_id": terminal_edit.document_id,
                "document_revision": terminal_edit.revision,
            }
            prior = metadata.get(TERMINAL_EDIT_KEY)
            attempts = 1
            if isinstance(prior, dict) and prior.get("fingerprint") == fingerprint:
                previous_attempts = prior.get("attempts")
                if type(previous_attempts) is int and 0 < previous_attempts < TERMINAL_EDIT_LIMIT:
                    attempts += previous_attempts
            if attempts < TERMINAL_EDIT_LIMIT:
                changes[TERMINAL_EDIT_KEY] = {"fingerprint": fingerprint, "attempts": attempts}
                retry = f"terminal finding edit {attempts}/{TERMINAL_EDIT_LIMIT}. Retry still available"
        if retry is None:
            changes["publication_blocker"] = {
                **revision,
                "reason": "validation",
                "failed_at": datetime.now(timezone.utc).isoformat(),
            }
        saved = memory_call("task_update", {
            **selector, "metadata": changes,
        })
        saved_metadata = saved.get("metadata") if isinstance(saved, dict) else None
        if (not isinstance(saved_metadata, dict)
                or any(saved_metadata.get(key) != value for key, value in changes.items())):
            raise RuntimeError("Bot Memory did not confirm the publication failure state")
        return retry
    finally:
        cleanup()


def persist(task_key: str, publication_path: Path, pending_state_path: Path,
            comment_links_path: Path | None = None, *, scope: PublicationScope | None = None) -> dict:
    state = load_json(pending_state_path, "pending publication state")
    if not isinstance(state, dict):
        raise ArtifactError("Pending publication state must be a JSON object")
    if "publication_body" in state or "publication_json" in state:
        raise ArtifactError("Pending state must not copy publication content; the script reads it directly")
    declared_publication = state.get("publication_json_path")
    if not isinstance(declared_publication, str) or Path(declared_publication).resolve() != publication_path.resolve():
        raise ArtifactError("Pending-state publication path must match the supplied publication file")
    if not publication_path.resolve().is_relative_to(pending_state_path.parent.resolve()):
        raise ArtifactError("Prepared publication must be inside the cycle directory")
    publication = load_json(publication_path, "prepared publication")
    if not isinstance(publication, dict) or not isinstance(publication.get("body"), str):
        raise ArtifactError("Prepared publication must contain a body string")

    repo = state.get("repo")
    pr = state.get("pr")
    head = state.get("head_sha")
    base = state.get("base_sha")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ArtifactError("Pending state needs a valid GitHub repository")
    if not isinstance(pr, int) or isinstance(pr, bool) or pr < 1:
        raise ArtifactError("Pending state needs a positive PR number")
    if task_key != f"review-only:github:{repo}#{pr}":
        raise ArtifactError("Task key does not match the pending publication repository and PR")
    if not isinstance(head, str) or not SHA_RE.fullmatch(head):
        raise ArtifactError("Pending state needs a valid head SHA")
    if not isinstance(base, str) or not SHA_RE.fullmatch(base):
        raise ArtifactError("Pending state needs a valid base SHA")
    if state.get("operation") not in ("review", "verify"):
        raise ArtifactError("Pending state operation must be review or verify")
    if scope is not None and scope != PublicationScope(head, base, state["operation"]):
        raise ArtifactError("Pending state does not match the dispatched revision and operation")
    verification = state["operation"] == "verify"
    update_count = state.get("update_count")
    if not isinstance(update_count, int) or isinstance(update_count, bool) or update_count < 0:
        raise ArtifactError("Pending state needs a non-negative update_count")

    body = publication["body"]
    links = load_comment_links(comment_links_path)
    if comment_links_path is not None:
        body = resolve_finding_links(body, links)

    ensure_public_content(canonical(publication), "Pending publication JSON")
    bundle = collect_cycle_artifacts(state, pending_state_path, repo, pr, head, base)
    artifacts = bundle["artifacts"]
    ledger = artifacts["ledger"]
    risk_assessment = artifacts["risk_assessment"]
    append_to_body(body, repo, pr, head, base, update_count, ledger)
    review_state = {
        "schema_version": 1,
        "task_key": task_key,
        "repo": repo,
        "pr": pr,
        "head_sha": head,
        "base_sha": base,
        "update_count": update_count,
        "findings": ledger,
        "risk_assessment": (
            {"stale": False, **risk_assessment} if risk_assessment is not None else None
        ),
    }
    combined_bytes = len(canonical(publication).encode("utf-8"))
    combined_bytes += sum(
        len(canonical(value).encode("utf-8"))
        for value in artifacts.values() if value is not None
    )
    if combined_bytes > MAX_ARTIFACT_BYTES:
        raise ArtifactError("Sanitized publication bundle exceeds the recovery size limit")

    publication["body"] = body
    if (comment_links_path is not None
            and artifacts["comment_links"] != links):
        raise ArtifactError("Pending comment-links path does not match the supplied links")
    local_path_fields = set(ARTIFACT_PATHS.values()) | {"publication_json_path", "manifest_path"}
    durable_state = {key: value for key, value in state.items() if key not in local_path_fields}
    pending = {
        **durable_state,
        "publication_json": publication,
        "publication_body": body,
        "publication_sha256": digest(publication),
        "publication_artifacts": bundle,
    }

    memory_call, memory_cleanup = resolve_memory_tools()
    try:
        current = memory_call("task_get", {"external_key": task_key, "source_type": "github"})
        instance_id = os.environ.get("BOT_INSTANCE_ID", "")
        if (not isinstance(current, dict) or not instance_id
                or current.get("instance_id") != instance_id):
            raise RuntimeError("Bot Memory task_get failed or the review task does not exist")
        if current.get("status") == "paused":
            raise RuntimeError("Review task is paused; pending publication was not changed")
        if current.get("status") == "archived":
            raise RuntimeError("Review task is archived; pending publication was not changed")

        current_metadata = current.get("metadata")
        if not isinstance(current_metadata, dict):
            current_metadata = {}
        existing = current_metadata.get("pending_publication")
        if existing is not None:
            if not isinstance(existing, dict):
                raise RuntimeError("Existing pending_publication is not an object")
            existing_body = existing.get("publication_body")
            existing_publication = existing.get("publication_json")
            if (existing.get("head_sha") != head or existing.get("base_sha") != base
                    or existing.get("operation") != state["operation"]
                    or not isinstance(existing_body, str) or not isinstance(existing_publication, dict)):
                raise RuntimeError("A different or incomplete pending publication must be recovered first")
            if existing.get("publication_sha256") != digest(existing_publication):
                raise RuntimeError("Existing pending publication digest does not match its prepared JSON")
            append_to_body(existing_body, repo, pr, head, base, update_count, ledger)
            if existing_body != body:
                if comment_links_path is None or resolve_finding_links(existing_body, links) != body:
                    raise RuntimeError("Pending body can only be refreshed with its matching inline-comment links")
            existing_bundle = existing.get("publication_artifacts")
            try:
                existing_artifacts = validate_bundle(
                    existing_bundle, repo, pr, head, base, verification=verification,
                )
            except ArtifactError as error:
                raise RuntimeError("Existing pending publication has invalid recovery artifacts") from error
            stable_names = artifacts.keys() - {"comment_links"}
            if any(existing_artifacts[name] != artifacts[name] for name in stable_names):
                raise RuntimeError("Pending publication artifacts changed after preparation")
            old_publication = {key: value for key, value in existing_publication.items() if key != "body"}
            new_publication = {key: value for key, value in publication.items() if key != "body"}
            if old_publication != new_publication:
                raise RuntimeError("Pending publication metadata changed after preparation")
            old_links = existing_artifacts["comment_links"]
            new_links = artifacts["comment_links"]
            if old_links is not None and old_links != new_links:
                raise RuntimeError("Pending inline-comment links changed after they were recorded")

        saved_document = store_state(task_key, repo, pr, review_state, verification=verification)

        cleared = {"publication_blocker": None, TERMINAL_EDIT_KEY: None}
        if existing != pending or any(current_metadata.get(key) is not None for key in cleared):
            updated = memory_call("task_update", {
                "external_key": task_key,
                "source_type": "github",
                "metadata": {
                    "pending_publication": pending,
                    **cleared,
                },
            })
            if not isinstance(updated, dict):
                raise RuntimeError("Bot Memory task_update failed; see the MCP error above")

        saved = memory_call("task_get", {"external_key": task_key, "source_type": "github"})
        if (not isinstance(saved, dict) or saved.get("instance_id") != instance_id
                or saved.get("status") in {"paused", "archived"}):
            raise RuntimeError("Could not verify pending publication after task update")
        saved_metadata = saved.get("metadata")
        saved_pending = saved_metadata.get("pending_publication") if isinstance(saved_metadata, dict) else None
        if saved_pending != pending:
            raise RuntimeError("Bot Memory did not retain the exact pending publication")
    finally:
        memory_cleanup()

    return {
        "persisted": True,
        "task_key": task_key,
        "task_document_id": saved_document["id"],
        "task_document_revision": saved_document["revision"],
        "head_sha": head,
        "base_sha": base,
        "body_chars": len(body),
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--publication", required=True, type=Path,
                        help="Prepared publication JSON; its body is read by this script")
    parser.add_argument("--pending-state", required=True, type=Path,
                        help="JSON object containing recovery metadata other than the body")
    parser.add_argument("--comment-links", type=Path,
                        help="Optional finding links used to refresh a previously persisted body")
    parser.add_argument("--head-sha", help="The head SHA supplied by preflight")
    parser.add_argument("--base-sha", help="The base SHA supplied by preflight")
    parser.add_argument("--operation", choices=("review", "verify"),
                        help="The publication operation for this work item")
    args = parser.parse_args()
    scope = None
    if any(value is not None for value in (args.head_sha, args.base_sha, args.operation)):
        if (not SHA_RE.fullmatch(args.head_sha or "") or not SHA_RE.fullmatch(args.base_sha or "")
                or args.operation is None):
            parser.error("--head-sha, --base-sha and --operation must identify the dispatched work together")
        scope = PublicationScope(args.head_sha, args.base_sha, args.operation)
    try:
        print(json.dumps(persist(
            args.task_key, args.publication, args.pending_state, args.comment_links, scope=scope,
        )))
    except (OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, (
            ArtifactError, LedgerError, PublicContentError, TaskDocumentValidationError, TerminalFindingEditError,
        )):
            terminal_edit = exc if isinstance(exc, TerminalFindingEditError) else None
            try:
                skipped = record_publication_blocker(
                    args.task_key, args.pending_state, scope=scope, terminal_edit=terminal_edit,
                )
                if skipped is not None:
                    print(f"Publication blocker was not recorded: {skipped}.", file=sys.stderr)
                else:
                    if terminal_edit is not None:
                        print(
                            f"Terminal finding edit retry limit reached ({TERMINAL_EDIT_LIMIT} matching failures).",
                            file=sys.stderr,
                        )
                    print(
                        "Automatic retry blocked for this revision. Use a new /review-bot re-review request.",
                        file=sys.stderr,
                    )
            except Exception:
                print("Could not record the publication blocker in Bot Memory", file=sys.stderr)
        parser.exit(1, f"Pending publication persistence failed: {exc}\n")


if __name__ == "__main__":
    main()
