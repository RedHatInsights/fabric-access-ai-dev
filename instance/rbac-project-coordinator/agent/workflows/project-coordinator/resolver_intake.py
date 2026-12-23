"""Resolver comment intake: manifest, external context, collection."""

from __future__ import annotations

from _actions_late import actions as _actions
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


def window_saturated(comments: list, *, watermark, boundary_ids, now, cap: int) -> bool:
    """R-F6: True when a full read window is entirely newer than the watermark.

    The preflight caps the per-ticket window at `cap` (50). When every comment
    in a full window is newer than the watermark, the preflight may have dropped
    older new comments, so the exact new-comment count cannot be known.
    """
    return len(comments) >= cap and all(
        (created := _actions.resolve_comment_time(comment)) is not None
        and str(comment.get("id") or "") not in boundary_ids
        and watermark <= created < now
        for comment in comments
    )


def _resolver_manifest_from_preflight(request: dict, control: dict, config: tuple[str, str, str]) -> dict:
    """Build the Resolver manifest from Rehor's paged latest-comment snapshot."""
    context = request.get("resolver_context")
    if not isinstance(context, dict):
        raise ValueError("A Rehor latest-comment resolver_context is required")
    control_key = _actions.key_of(control)
    parent = _actions.parent_key(control)
    request_id = str(request.get("request_comment_id") or "")
    if (
        context.get("control_key") != control_key or context.get("parent_key") != parent
        or context.get("request_comment_id") != request_id
    ):
        raise ValueError("Resolver context does not match the live control ticket")
    raw_sources = context.get("sources")
    if not isinstance(raw_sources, list):
        raise ValueError("Resolver context must include its issue comment sources")
    sources = []
    for source in raw_sources:
        if not isinstance(source, dict) or not isinstance(source.get("key"), str):
            raise ValueError("Resolver context has an invalid or oversized comment source")
        ticket_key = source["key"]
        if not _actions.ISSUE_KEY_RE.fullmatch(ticket_key):
            raise ValueError("Resolver context contains an invalid Jira key")
        if ticket_key == control_key:
            raise ValueError("Resolver context must not include the control ticket as a comment source")
        if (
            source.get("role") not in {"epic", "child", "external"}
            or not isinstance(source.get("comments"), list)
            or len(source["comments"]) > _actions.RESOLVE_COMMENT_LIMIT
        ):
            raise ValueError("Resolver context has an invalid or oversized comment source")
        sources.append({
            "ticket": ticket_key, "role": source["role"],
            "priority": source.get("priority", 99), "comments": source["comments"],
        })
    # The control ticket's comments are command and receipt traffic, not work
    # feedback: they are never classified and arrive separately from the
    # sources, for command, reset, and watermark verification only.
    control_comments = context.get("control_comments")
    if not isinstance(control_comments, list) or len(control_comments) > _actions.RESOLVE_COMMENT_LIMIT:
        raise ValueError("Resolver context is missing the bounded control comment history")
    builtin_triage_verdicts = context.get("triage_verdicts", [])
    if not isinstance(builtin_triage_verdicts, list) or len(builtin_triage_verdicts) > 200:
        raise ValueError("Resolver context has invalid built-in triage verdicts")
    planned_keys = {
        str(item.get("id")) for item in (context.get("plan") or {}).get("tickets", [])
        if isinstance(item, dict) and item.get("id")
    } if isinstance(context.get("plan"), dict) else set()
    for verdict in builtin_triage_verdicts:
        if not isinstance(verdict, dict) or verdict.get("source") != "builtin" or verdict.get("extracted") is not False:
            raise ValueError("Built-in triage verdict is malformed")
        key = str(verdict.get("key") or "")
        citation = verdict.get("citation")
        if (
            key not in planned_keys or verdict.get("verdict") not in {"ready", "clarify", "split", "close"}
            or not isinstance(verdict.get("reason"), str) or not verdict["reason"].strip()
            or not isinstance(verdict.get("evidence"), str) or not verdict["evidence"].strip()
            or not isinstance(citation, dict) or citation.get("ticket") != control_key
            or not str(citation.get("comment_id") or "").isdigit()
            or not isinstance(citation.get("quote"), str) or len(citation["quote"]) > 500
        ):
            raise ValueError("Built-in triage verdict has invalid scope or citation")
        source_comment = next((item for item in control_comments
                               if str(item.get("id") or "") == str(citation["comment_id"])), None)
        quote = " ".join(str(citation["quote"]).split())
        body = " ".join(_actions.comment_body(source_comment).split()) if source_comment else ""
        if (
            not source_comment or not _actions.is_bot_authored(source_comment) or not quote or quote not in body
            or not quote.startswith(f"[triage-verdict] {key}:")
        ):
            raise ValueError("Built-in triage verdict source comment or quote is invalid")
        if verdict.get("verdict") == "close" and verdict.get("reason") not in {"already_done", "duplicate", "obsolete"}:
            raise ValueError("Built-in close verdict needs an allowed close reason")
    now = datetime.now(timezone.utc)
    context_started = context.get("run_started")
    if isinstance(context_started, str):
        try:
            parsed_started = datetime.fromisoformat(context_started.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("Resolver context has an invalid run start time") from error
        if parsed_started.tzinfo is None:
            raise ValueError("Resolver context run start time must include a timezone")
        now = parsed_started.astimezone(timezone.utc)
    trigger_kind = context.get("trigger_kind")
    automatic_unblock = trigger_kind == "on_unblock"
    automatic_comments = trigger_kind == "on_comments"
    automatic_after_triage = trigger_kind == "after_triage"
    command = None
    triage_completion = context.get("triage_completion") if isinstance(context.get("triage_completion"), dict) else None
    if automatic_unblock or automatic_comments or automatic_after_triage:
        expected_id = (
            r"auto-unblock-[0-9a-f]{20}" if automatic_unblock
            else r"auto-comments-[0-9a-f]{20}" if automatic_comments
            else r"auto-triage-[0-9a-f]{20}"
        )
        if not re.fullmatch(expected_id, request_id) or context.get("target_ticket") is not None:
            raise ValueError("Automatic Resolver request is invalid")
        if automatic_comments:
            settings = context.get("resolve_settings") if isinstance(context.get("resolve_settings"), dict) else {}
            if settings.get("resolve-on-comments") != "true":
                raise ValueError("Automatic comment Resolver scans are disabled in Coordinator settings")
        if automatic_after_triage:
            settings = context.get("resolve_settings") if isinstance(context.get("resolve_settings"), dict) else {}
            batch_id = str(triage_completion.get("batch_id") or "") if triage_completion else ""
            items = triage_completion.get("items") if triage_completion else None
            completion_label = str(triage_completion.get("completion_label") or "") if triage_completion else ""
            timeout_hours = triage_completion.get("timeout_hours") if triage_completion else None
            author_hints = triage_completion.get("author_hints") if triage_completion else None
            if (
                settings.get("resolve-after-triage") != "true"
                or not batch_id or not isinstance(items, list) or not items
                or not _actions.LABEL_RE.fullmatch(completion_label)
                or type(timeout_hours) is not int or not 1 <= timeout_hours <= 168
                or not isinstance(author_hints, list)
                or any(not isinstance(item, str) or not item.strip() for item in author_hints)
                or request_id != "auto-triage-" + hashlib.sha256(batch_id.encode()).hexdigest()[:20]
            ):
                raise ValueError("Automatic after-triage Resolver request is invalid")
            for item in items:
                if not isinstance(item, dict) or not _actions.ISSUE_KEY_RE.fullmatch(str(item.get("ticket") or "")):
                    raise ValueError("Automatic after-triage batch contains an invalid ticket")
                if item.get("status") not in {"done", "timed_out"}:
                    raise ValueError("Automatic after-triage batch is not complete")
                if item.get("status") == "done" and not (
                    item.get("has_completion_label") is True and item.get("has_fullsend_comment") is True
                ):
                    raise ValueError("Fullsend completion needs both its configured label and a post-queue comment")
                try:
                    queued_at = datetime.fromisoformat(str(item.get("queued_at") or "").replace("Z", "+00:00"))
                except ValueError as error:
                    raise ValueError("Automatic after-triage queue timestamp is invalid") from error
                if queued_at.tzinfo is None:
                    raise ValueError("Automatic after-triage queue timestamp needs a timezone")
                if item.get("status") == "timed_out" and (
                    item.get("timed_out") is not True
                    or now - queued_at.astimezone(timezone.utc) < timedelta(hours=timeout_hours)
                ):
                    raise ValueError("Automatic after-triage timeout has not elapsed")
                snapshot = next((
                    item_snapshot for item_snapshot in context.get("ticket_snapshots", [])
                    if isinstance(item_snapshot, dict) and item_snapshot.get("key") == item["ticket"]
                ), None)
                if item.get("status") == "done" and (
                    not isinstance(snapshot, dict) or completion_label not in snapshot.get("labels", [])
                ):
                    raise ValueError("Fullsend completion label is missing from the live ticket snapshot")
                source = next((item_source for item_source in raw_sources
                               if isinstance(item_source, dict) and item_source.get("key") == item["ticket"]
                               and item_source.get("role") == "child"), None)
                queue_comment_id = str(item.get("queue_comment_id") or "")
                queue_comment = next((comment for comment in (source or {}).get("comments", [])
                                      if isinstance(comment, dict)
                                      and str(comment.get("id") or "") == queue_comment_id), None)
                if (
                    not queue_comment or not queue_comment_id.isdigit()
                    or not _actions.comment_body(queue_comment).startswith(
                        f"Coordinator triage request: {control_key}#{batch_id} "
                    )
                ):
                    raise ValueError("Automatic after-triage queue source is missing or mismatched")
                if item.get("status") == "done":
                    try:
                        queued_time = datetime.fromisoformat(str(item["queued_at"]).replace("Z", "+00:00"))
                    except ValueError as error:
                        raise ValueError("Fullsend queue timestamp is invalid") from error
                    hints = [value.casefold() for value in author_hints if value]
                    has_fullsend = any(
                        isinstance(comment, dict)
                        and datetime.fromisoformat(str(comment.get("created") or "").replace("Z", "+00:00")) >= queued_time
                        and any(hint in _actions.resolver_comment_author_identity(comment) for hint in hints)
                        for comment in (source or {}).get("comments", [])
                    )
                    if not has_fullsend:
                        raise ValueError("Fullsend completion comment is missing after the verified queue time")
        if automatic_unblock:
            if not re.fullmatch(r"auto-unblock-[0-9a-f]{20}", request_id):
                raise ValueError("Automatic unblock Resolver request is invalid")
            parked = context.get("parked_tickets") if isinstance(context.get("parked_tickets"), list) else []
            parked_blockers = {
                str(reason.get("blocker_key"))
                for item in parked if isinstance(item, dict)
                for reason in item.get("reasons", []) if isinstance(reason, dict)
                and reason.get("type") == "external_dependency"
            }
            completed = {
                str(item.get("key"))
                for item in context.get("ticket_snapshots", []) if isinstance(item, dict)
                and str(item.get("status") or "").casefold() in _actions.COMPLETE_STATUSES
            }
            if not parked_blockers.intersection(completed):
                raise ValueError("Automatic unblock Resolver request has no completed parked-ticket blocker")
        target_ticket = None
    else:
        if trigger_kind is not None:
            raise ValueError("Resolver context contains an unsupported automatic trigger")
        command = next((item for item in control_comments if str(item.get("id") or "") == request_id), None)
        if command is None or _actions.is_own_comment(command) or not _actions.is_coordination_feedback(command):
            raise ValueError("Resolve request is not present in the recent control comments")
        command_text = _actions.coordinator_request_line(_actions.comment_body(command))
        matched = _actions.RESOLVE_COMMAND_RE.fullmatch(command_text)
        if matched is None:
            raise ValueError("Resolve request comment is not a supported /coord resolve command")
        target_ticket = matched[1].upper() if matched[1] else None
        if target_ticket != context.get("target_ticket"):
            raise ValueError("Resolver target ticket differs from the request comment")
    if _actions.pending_reset_request(control_comments):
        raise ValueError("Complete the pending /coord reset before resolving comments")

    watermark, boundary_ids = _actions.parse_resolve_watermark(
        control_comments, is_bot_authored=_actions.is_bot_authored, comment_body=_actions.comment_body,
    )
    fallback_reason = None
    plan = context.get("plan") if isinstance(context.get("plan"), dict) else {}
    if watermark is None:
        published_id = str(context.get("published_comment_id") or "")
        publication = next((
            item for item in control_comments
            if published_id and str(item.get("id") or "") == published_id and _actions.planner_receipt(item)
        ), None)
        publication_created = context.get("published_comment_created")
        if publication is not None:
            watermark = _actions.resolve_comment_time(publication)
        elif isinstance(publication_created, str):
            watermark = _actions.resolve_comment_time({"created": publication_created})
        elif automatic_unblock or automatic_comments or automatic_after_triage:
            watermark = now
        else:
            watermark = _actions.resolve_comment_time(command)
        if watermark is None:
            raise ValueError("Cannot establish the initial Resolver watermark")
        fallback_reason = (
            "plan publication" if publication or isinstance(publication_created, str)
            else "automatic trigger; plan publication is unavailable"
            if automatic_unblock or automatic_comments or automatic_after_triage
            else "resolve command; plan publication is unavailable"
        )

    catalog = _actions.bot_registry()
    saved, _ = _actions.effective_step_settings(
        control, _actions.step_options(catalog), comment_history=control_comments,
    )
    if automatic_unblock and saved.get("resolve-on-unblock", "true") != "true":
        raise ValueError("Automatic unblock Resolver scans are disabled in Coordinator settings")
    if automatic_comments and saved.get("resolve-on-comments", "false") != "true":
        raise ValueError("Automatic comment Resolver scans are disabled in Coordinator settings")
    if automatic_after_triage and saved.get("resolve-after-triage", "false") != "true":
        raise ValueError("Automatic after-triage Resolver scans are disabled in Coordinator settings")
    limit_parts = str(saved.get("resolve-comment-limit") or "30 20 10 5 100").split()
    if len(limit_parts) != 5 or any(not item.isdigit() for item in limit_parts):
        raise ValueError("Saved Coordinator Resolver comment limits are invalid")
    limits = dict(zip(("control", "epic", "child", "external", "total"), map(int, limit_parts)))
    intake = _actions.collect_manifest_comments(
        sources,
        watermark=watermark,
        boundary_ids=boundary_ids,
        run_started=now,
        is_own_comment=_actions.is_own_comment,
        comment_body=_actions.comment_body,
        catalog=catalog,
        limits=limits,
        unlimited_ticket=target_ticket,
    )
    # R-F6: the preflight passes at most the 50 newest comments per ticket. When
    # a ticket's full 50-comment window is entirely newer than the watermark,
    # older new comments may have been dropped upstream, so the exact skipped
    # count is unknowable and the report says "more than 50 new" instead.
    cap = _actions.RESOLVE_COMMENT_LIMIT
    for source in sources:
        stats = intake["ticket_stats"].get(source["ticket"])
        if stats is not None:
            stats["saturated"] = window_saturated(
                source["comments"], watermark=watermark, boundary_ids=boundary_ids, now=now, cap=cap,
            )
    external_context = _actions._resolver_external_context(context, control_key, parent, plan)
    manifest = {
        "control_key": control_key,
        "parent_key": parent,
        "request_comment_id": request_id,
        "target_ticket": target_ticket,
        **({"trigger_kind": trigger_kind} if trigger_kind else {}),
        "plan": plan,
        "plan_application_already_applied": context.get("plan_application_already_applied") is True,
        "open_questions": context.get("open_questions", []),
        "parked_tickets": context.get("parked_tickets", []),
        "ticket_snapshots": context.get("ticket_snapshots", []),
        **external_context,
        "triage_verdicts": builtin_triage_verdicts,
        **({"triage_completion": triage_completion} if automatic_after_triage and triage_completion else {}),
        "comments": intake["comments"],
        "ticket_stats": intake["ticket_stats"],
        "total_selected": intake["total_selected"],
        "total_skipped": intake["total_skipped"],
        "total_cap_hit": intake["total_cap_hit"],
        "watermark": intake["watermark"],
        "run_started": intake["run_started"],
        "boundary_ids": intake["boundary_ids"],
        "selected_ids": intake["selected_ids"],
        "limits": {**limits, "per_issue_read_cap": _actions.RESOLVE_COMMENT_LIMIT},
        "resolve_settings": saved,
        "read_errors": context.get("read_errors", []),
        "initial_watermark_source": fallback_reason,
    }
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    manifest["manifest_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return {"status": "ready", "manifest": manifest}




def _resolver_external_context(context: dict, control_key: str, parent_key_value: str, plan: dict) -> dict:
    """Load read-only repository/docs evidence and open PRs for Resolver citations."""
    snapshots = [item for item in context.get("ticket_snapshots", []) if isinstance(item, dict)]
    snapshot_by_key = {str(item.get("key")): item for item in snapshots if item.get("key")}
    repository_names = {
        label[5:]
        for issue in snapshots
        for label in issue.get("labels", [])
        if isinstance(label, str) and _actions.is_plan_repo_label(label)
    }
    for ticket in plan.get("tickets", []) if isinstance(plan.get("tickets"), list) else []:
        route = ticket.get("routing") if isinstance(ticket, dict) else None
        repository = route.get("repository") if isinstance(route, dict) else None
        if isinstance(repository, str) and repository.strip():
            repository_names.add(repository.strip())

    raw_catalog = context.get("repository_catalog")
    catalog = {}
    if isinstance(raw_catalog, dict):
        for name, entry in raw_catalog.items():
            upstream = (entry.get("upstream") or entry.get("url")) if isinstance(entry, dict) else None
            if isinstance(name, str) and name in repository_names and isinstance(upstream, str) and upstream.strip():
                catalog[name] = {"upstream": upstream.strip()}
                if isinstance(entry.get("url"), str):
                    catalog[name]["url"] = entry["url"]
                if isinstance(entry.get("host"), str):
                    catalog[name]["host"] = entry["host"]
    # Existing deployments may not yet send every selected route through
    # Rehor. Keep the compatibility fallback bounded to the plan repositories.
    configured = _actions.load_project_repos()
    for name in sorted(repository_names - catalog.keys()):
        if name in configured:
            catalog[name] = configured[name]

    repo_labels = sorted(f"repo:{name}" for name in repository_names)
    control_snapshot = snapshot_by_key.get(control_key, {})
    parent_snapshot = snapshot_by_key.get(parent_key_value, {})
    implementation_tickets = []
    for ticket in plan.get("tickets", []) if isinstance(plan.get("tickets"), list) else []:
        if not isinstance(ticket, dict):
            continue
        key = str(ticket.get("id") or "")
        current = snapshot_by_key.get(key, {})
        implementation_tickets.append({
            **current,
            "key": key,
            "summary": current.get("summary") or ticket.get("summary", ""),
            "description": current.get("description") or ticket.get("description", ""),
            "repo_labels": sorted({
                *(label for label in current.get("labels", []) if isinstance(label, str) and _actions.is_plan_repo_label(label)),
                *([f"repo:{ticket['routing']['repository']}"]
                  if isinstance(ticket.get("routing"), dict)
                  and isinstance(ticket["routing"].get("repository"), str)
                  and ticket["routing"]["repository"] else []),
            }),
        })

    source_context_warnings = []
    repository_snapshots = []
    project_documents = []
    review_documents = []
    try:
        planner_workflow = str(Path(__file__).resolve().parents[1] / "project-planner")
        if planner_workflow not in sys.path:
            sys.path.insert(0, planner_workflow)
        from build_planner_context import read_project_docs, review_sources
        from planner import plain_text

        context_root = Path(tempfile.gettempdir()) / "coordinator-resolver-context"
        context_root.mkdir(parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix=f"{control_key}-", dir=context_root)).resolve()
        allowed_doc_repositories = {
            url.strip() for url in os.getenv("BOT_PLANNER_DOCS_ALLOWED_REPOSITORIES", "").split(",")
            if url.strip()
        }
        allowed_doc_repositories.update(
            str(entry.get("upstream") or entry.get("url"))
            for entry in catalog.values()
            if isinstance(entry, dict) and (entry.get("upstream") or entry.get("url"))
        )
        planner_request = {
            "control_key": control_key,
            "control": {
                "key": control_key,
                "description": control_snapshot.get("description", ""),
                "repo_labels": sorted(label for label in control_snapshot.get("labels", [])
                                       if isinstance(label, str) and _actions.is_plan_repo_label(label)),
            },
            "parent": {
                "key": parent_key_value,
                "description": parent_snapshot.get("description", ""),
                "repo_labels": sorted(label for label in parent_snapshot.get("labels", [])
                                       if isinstance(label, str) and _actions.is_plan_repo_label(label)),
            },
            "implementation_tickets": implementation_tickets,
            "docs_base": os.getenv("FABRIC_PLANNER_DOCS_BASE_URL", "").strip()
                or os.getenv("BOT_PLANNER_DOCS_BASE_URL", "").strip(),
            "docs_glob": os.getenv("BOT_PLANNER_DOCS_GLOB", "").strip() or "*.md",
            "docs_allowed_repositories": sorted(allowed_doc_repositories),
            "warnings": [],
            "split_recommendations": {},
        }

        def load_jira_document(issue_key: str) -> dict:
            issue = _actions.get_resolver_issue(issue_key, fields="summary,description")
            url = issue.get("self")
            return {
                "key": issue_key,
                "summary": plain_text(_actions.value(issue, "summary")),
                "description": plain_text(_actions.value(issue, "description")),
                **({"url": url} if isinstance(url, str) else {}),
            }

        project_documents, document_warnings = read_project_docs(
            planner_request, workspace, load_jira_document,
        )
        repository_snapshots, review_documents, source_warnings = review_sources(
            repo_labels, workspace, project_repos=catalog,
        )
        for snapshot in repository_snapshots:
            slug = str(snapshot.get("repo") or "") if isinstance(snapshot, dict) else ""
            names = []
            for name, entry in catalog.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    if _actions.github_repo(entry) == slug:
                        names.append(name)
                except ValueError:
                    continue
            if names:
                snapshot["repository_names"] = sorted(names)
        source_context_warnings.extend(document_warnings)
        source_context_warnings.extend(source_warnings)
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        source_context_warnings.append(f"Could not load repository or documentation evidence: {error}")

    planned_ticket_keys = sorted({
        str(item.get("id")) for item in plan.get("tickets", [])
        if isinstance(item, dict) and _actions.ISSUE_KEY_RE.fullmatch(str(item.get("id") or ""))
    })
    pull_requests, pull_request_errors = _actions.list_review_pull_requests(
        planned_ticket_keys, sorted(repository_names), project_repos=catalog,
    )
    source_context_warnings.extend(
        f"Could not read open PRs for {name}: {message}"
        for name, message in sorted(pull_request_errors.items())
    )
    return {
        "repository_catalog": catalog,
        "repository_snapshots": repository_snapshots,
        "project_documents": project_documents,
        "review_documents": review_documents,
        "jira_documents": sorted({
            str(item["jira_key"]) for item in project_documents
            if isinstance(item, dict) and isinstance(item.get("jira_key"), str)
        }),
        "pull_requests": pull_requests,
        "source_context_warnings": source_context_warnings,
    }




def resolve_collect(request: dict, config: tuple[str, str, str]) -> dict:
    """Collect bounded comments and pinned planning context for one resolve run."""
    control = _actions.checked_resolver_control(request["control_key"], config)
    return _actions._resolver_manifest_from_preflight(request, control, config)
