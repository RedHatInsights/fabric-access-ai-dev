#!/usr/bin/env python3
"""Validated Jira writes for the project coordinator.

Usage: python3 actions.py --request-file /tmp/coordinator-request.json
Each operation re-reads Jira. The preflight snapshot is advisory, never write
authorization. Outputs one JSON object; failures exit nonzero.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path.cwd() / ".claude" / "skills"))
sys.path.insert(0, str(Path.cwd() / "presets" / "shared" / "preflight"))

from jira_mcp import jira_call, jira_cleanup  # noqa: E402
from coordinator_helpers import (  # noqa: E402
    AGENT_READY_LABEL,
    applied_plan_hashes,
    COORDINATOR_ROLE_PREFIX,
    coordinator_request_line,
    COORD_STATES,
    HUMAN_ONLY_LABEL,
    IncompleteJiraHistory,
    HUMAN_READY_LABEL,
    JQL_VALUE_RE,
    JIRA_REFERENCE_RE,
    OWN_COMMENT_PREFIX,
    NEEDS_INFO_LABEL,
    PHASE_RE,
    RESET_HEADING,
    RESET_RECEIPT,
    REVIEW_STATUSES,
    START_STATUSES,
    comments,
    comment_body,
    completed_reset_id,
    delegated_implementation,
    delegated_implementations,
    evaluate,
    bot_team_config,
    load_bot_catalog,
    get_issue,
    implementation_children,
    linked_issues,
    is_coordination_feedback,
    is_control_ticket,
    is_bot_authored,
    is_own_comment,
    jira_author_id,
    is_assigned,
    is_plan_repo_label,
    key_of,
    labels,
    load_project_repos,
    parent_key,
    pending_reset_request,
    current_planner_plan,
    planner_focus,
    planner_receipt,
    planner_receipt_input,
    plan_application_marker,
    planner_ticket_snapshot,
    search_all,
    is_complete,
    is_planning_ticket,
    refinement_search_text,
    requires_placement,
    status_name,
    team_id,
    ticket_plan_digest,
    ticket_plan_snapshot,
    value,
)
from coordinator_agent_routes import (  # noqa: E402
    APPLYING_HEADING,
    DEFAULT_AGENTS,
    STEP_SETTINGS_MARKER,
    agent_selection_marker,
    approval_choices,
    comment_route,
    effective_step_settings,
    parse_step_changes,
    stage_agents,
    step_options,
    stored_agent_choices,
)
from coordinator_tables import (  # noqa: E402
    bounded_table, catalog_team_step_rows, project_status_table, render_agent_catalog, table_cell, ticket_table,
)
from coordinator_updates import append_coordinator_updates, strip_coordinator_updates  # noqa: E402
from resolver import (  # noqa: E402
    DEFAULT_LIMITS as RESOLVE_DEFAULT_LIMITS,
    MAX_COMMENTS_PER_ISSUE as RESOLVE_COMMENT_LIMIT,
    RESOLVE_COMMAND_RE,
    ACCEPT_COMMAND_RE,
    REJECT_COMMAND_RE,
    WATERMARK_RE as RESOLVE_WATERMARK_RE,
    collect_manifest_comments,
    comment_author_identity as resolver_comment_author_identity,
    comment_time as resolve_comment_time,
    issue_comments as resolve_issue_comments,
    parse_watermark as parse_resolve_watermark,
    valid_request_id as is_resolver_request_id,
    validate_classifications as validate_resolver_classifications,
    watermark_line as resolver_watermark_line,
)

import placement  # noqa: E402
import parking as parking_state  # noqa: E402
import resolver_state  # noqa: E402
from planner_memory_tools import (  # noqa: E402
    InactiveCoordinatorTask,
    read_coordinator_task,
    require_active_task,
    resolve_memory_tools,
)

STATES = COORD_STATES
UNCLARIFIED_LABEL = "dev-bot-unclarified"
IMPLEMENTATION_HANDOFF_STATE = Path("data/coordinator-handoffs")
IMPLEMENTATION_LIMIT_PER_AGENT_REPO = 4
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
LABEL_RE = re.compile(r"^[A-Za-z0-9:_-]+$")
SETUP_PROPOSAL_RE = re.compile(r"```(?:[A-Za-z0-9_-]+)?\s*(.*?)\s*```", re.DOTALL)
APPROVAL_RE = re.compile(
    r"(?:(?:/coord[ \t]+plan[ \t]+(?=approve[ \t]+\S))?approve(?:[ \t]+(all|D[1-9][0-9]*(?:[ \t]*,[ \t]*D[1-9][0-9]*)*))?|approved)",
    re.IGNORECASE,
)
LEGACY_SETUP_APPROVAL_RE = re.compile(r"I(?:[ \t]+have)?[ \t]+approv(?:e|ed)\b[^?]*", re.IGNORECASE)
CREATE_SELECTOR_RE = re.compile(
    r"/coord[ \t]+create[ \t]+(plan|phase:\d{2}|P-\d+(?:,P-\d+)*)",
    re.IGNORECASE,
)
TRIAGE_SELECTOR_RE = re.compile(
    r"/coord[ \t]+triage[ \t]+(all|[A-Z][A-Z0-9]+-\d+(?:[ \t]*,[ \t]*[A-Z][A-Z0-9]+-\d+)*)"
    r"(?:[ \t]+using[ \t]+([a-z0-9][a-z0-9-]*))?",
    re.IGNORECASE,
)
STEPS_RE = re.compile(r"/coord[ \t]+steps(?:[ \t]+(.+))?", re.IGNORECASE)
STEP_TEAM_RE = re.compile(r"team[ \t]+([A-Za-z0-9_][A-Za-z0-9_.-]*)[ \t]+(.+)", re.IGNORECASE)
STATUS_RE = re.compile(r"/coord[ \t]+status", re.IGNORECASE)
CONTINUE_PLAN_RE = re.compile(r"/coord[ \t]+plan[ \t]+continue", re.IGNORECASE)
ASK_RE = re.compile(r"/coord[ \t]+ask[ \t]+.+", re.IGNORECASE)
LIST_RE = re.compile(r"/coord[ \t]+(tickets|agents)", re.IGNORECASE)
RESOLVE_KEYWORD_RE = re.compile(r"/coord[ \t]+resolve(?:[ \t]+[A-Z][A-Z0-9_]*-[1-9][0-9]*[ \t]+all)?", re.IGNORECASE)
COMPLETE_RE = re.compile(r"/coord[ \t]+complete(?:[ \t]+project)?", re.IGNORECASE)
COMMAND_HELP_FOOTER = """---
**Commands**

**Jira · Planning and placement**

- /coord plan — verify Team and repository placement, then draft or refresh the technical plan. Add an optional focus after the command.
- /coord placement approve — apply the Coordinator's current child-ticket placement proposal and resume the original plan request.
- /coord placement status — verify the child tickets' Teams and repo labels, show the shared agent catalog, and resume planning once every child is valid.
- answer Q-1: <answer> — answer multiple Planner questions in one comment, one labeled answer per line. Then run /coord plan.
- /coord plan approve all or /coord plan approve D1,D2 — approve all proposed changes or select them by ID. Approvals accumulate against the current plan.
- /coord create plan, /coord create phase:01, or /coord create P-1,P-2 — create tickets from an applicable Coordinator proposal.

**Jira · Status and triage**

- /coord status — request fresh project status. You can also ask about progress, blockers, or next steps in plain language.
- /coord resolve — review new comments on the control, Epic, work tickets, and relevant blockers.
- /coord resolve RHCLOUD-123 all — include all new comments from one ticket, ignoring its per-ticket comment cap.
- /coord accept R-1,R-3 or /coord accept all — apply accepted resolution actions.
- /coord reject R-2 <reason> — reject a proposed resolution action.
- /coord park RHCLOUD-123 [reason] or /coord unpark RHCLOUD-123 — park or unpark a ticket with an audit record.
- /coord reopen RHCLOUD-123 — reopen a ticket only when its description has a Coordinator closure record.
- /coord plan continue — check project status and start eligible tickets from the approved plan when their agents have capacity.
- /coord reset — clear saved Coordinator state for this control ticket so the next plan starts fresh.
- /coord tickets — list direct Epic work tickets with a short description and acceptance criteria.
- /coord ask <question> — ask about this Epic, its tickets, plan, blockers, or next steps.
- /coord triage all or /coord triage RHCLOUD-123,RHCLOUD-456 — check existing Epic child tickets for unclear scope, acceptance criteria, ownership, or dependencies before approval.
- /coord triage all using fullsend-triage — use Fullsend for eligible tickets when it is available in the shared catalog.
- /coord complete — after verification, move the parent and control ticket to Release Pending.

**Jira · Agent settings**

- /coord steps — show this control ticket's Triage, Review, and Verify settings and the Team-specific update commands.
- /coord steps team <team-key> resolve answers auto-factual|confirm-all — choose whether verified factual answers are recorded automatically or wait for approval.
- /coord steps team <team-key> resolve on-comments true|false, resolve on-unblock true|false, resolve after-triage true|false — configure automatic resolution scans.
- /coord steps team <team-key> resolve comment-limit <control> <epic> <child> <external> <total> — set caps (up to 50 per issue and 100 total).
- /coord agents — list the agents, their owning Teams, triggers, and repositories from the shared catalog.

**GitHub · Review bot**

- /review-bot verify — recheck existing findings on the PR.
- /review-bot re-review — request a full review for approval.
- /review-bot <question or request> — ask about the PR or its review."""


def require_config() -> tuple[str, str, str]:
    control_label = coordinator_trigger_label()
    team = bot_team_config("rbac-project-coordinator")
    team_field_id = team["jira_team_field_id"]
    implementation_label = implementation_bot()["trigger"]["jira"]["labels"][0]
    if not re.fullmatch(r"customfield_\d+", team_field_id):
        raise ValueError("Bot catalog Jira Team field must be a customfield_ number")
    if not all(JQL_VALUE_RE.fullmatch(item) for item in (control_label, implementation_label)):
        raise ValueError("Invalid label configuration")
    return control_label, team_field_id, implementation_label


def checked_control(
    control_key: str,
    config: tuple[str, str, str],
    *,
    require_parent: bool = True,
    require_team: bool = True,
    allow_pending_reset: bool = False,
) -> dict:
    if not ISSUE_KEY_RE.fullmatch(control_key):
        raise ValueError("Invalid control issue key")
    control = get_issue(control_key)
    control_label, team_field_id, _ = config
    if control_label not in labels(control):
        raise ValueError("Control marker is missing")
    actual_team = team_id(control, team_field_id)
    if require_team and not placement.enabled() and not actual_team:
        raise ValueError("Control ticket has no Jira Team ID")
    if require_team and not placement.enabled() and actual_team != bot_team_config("rbac-project-coordinator")["jira_team_id"]:
        raise ValueError("Control ticket Team ID differs from the bot catalog")
    if control_key.split("-", 1)[0] != bot_team_config("rbac-project-coordinator")["jira-project"]:
        raise ValueError("Control ticket project differs from the bot catalog")
    if require_parent and not parent_key(control):
        raise ValueError("Control ticket has no parent")
    if not allow_pending_reset and pending_reset_request(comments(control)):
        raise ValueError("Complete the pending /coord reset before processing other commands")
    return control


def checked_child(control: dict, ticket_key: str, control_label: str, *, team_field: str | None = None) -> dict:
    if not ISSUE_KEY_RE.fullmatch(ticket_key):
        raise ValueError("Invalid child issue key")
    if team_field:
        check_control_scope(control, team_field, control_label)
    child = get_issue(ticket_key)
    if parent_key(child) != parent_key(control):
        raise ValueError("Ticket is not a direct child of the control ticket's parent")
    if ticket_key == key_of(control) or is_control_ticket(child, control_label):
        raise ValueError("Control ticket cannot be an implementation ticket")
    if team_field and (selected := team_id(control, team_field)) and team_id(child, team_field) != selected:
        raise ValueError("Ticket is outside the control ticket's Jira Team")
    return child


def check_control_scope(control: dict, team_field: str, control_label: str) -> None:
    current = get_issue(key_of(control))
    if (control_label not in labels(current) or parent_key(current) != parent_key(control)
            or team_id(current, team_field) != team_id(control, team_field)):
        raise ValueError("Control ticket Team or parent changed; refresh the request")


def has_active_team_control(
    siblings: list[dict], control: dict, team_field_id: str, control_label: str,
) -> bool:
    control_team_id = team_id(control, team_field_id)
    return any(
        key_of(issue) != key_of(control)
        and parent_key(issue) == parent_key(control)
        and control_label in labels(issue)
        and (not control_team_id or team_id(issue, team_field_id) in {"", control_team_id})
        and not is_complete(issue)
        for issue in siblings
    )


def call_write(tool: str, arguments: dict) -> dict:
    result = jira_call(tool, arguments)
    if not isinstance(result, dict) or result.get("isError") or result.get("success") is False:
        raise RuntimeError(f"{tool} failed: {result}")
    return result


def get_resolver_issue(issue_key: str, *, fields: str, comment_limit: int | None = None) -> dict:
    """Read only issue fields with an optional capped recent-comment window."""
    if not ISSUE_KEY_RE.fullmatch(issue_key):
        raise ValueError("Invalid Jira key for comment resolution")
    reads_comments = "comment" in {item.strip().casefold() for item in fields.split(",")}
    if comment_limit is None:
        comment_limit = RESOLVE_COMMENT_LIMIT if reads_comments else 0
    if (
        type(comment_limit) is not int
        or comment_limit < (1 if reads_comments else 0)
        or comment_limit > RESOLVE_COMMENT_LIMIT
    ):
        raise ValueError("Resolver Jira comment reads are limited to the latest 50 comments")
    issue = jira_call("jira_get_issue", {
        "issue_key": issue_key, "fields": fields, "comment_limit": comment_limit,
    })
    if not isinstance(issue, dict) or issue.get("isError") or issue.get("success") is False:
        raise RuntimeError(f"Jira issue unavailable for resolver intake: {issue_key}")
    if key_of(issue) != issue_key:
        raise RuntimeError(f"Jira returned a different issue for resolver intake: {issue_key}")
    return issue


def verified_resolver_receipt(issue: dict, comment_id: str, watermark_marker: str, run_marker: str) -> bool:
    """Confirm Jira returned the exact Coordinator receipt before watermark advance."""
    comment = next((item for item in resolve_issue_comments(issue)
                    if str(item.get("id") or "") == comment_id), None)
    body = comment_body(comment) if comment else ""
    return bool(
        comment and is_bot_authored(comment)
        and watermark_marker in body and run_marker in body
        and body.lstrip().startswith("RESOLVER:")
    )


def verified_human_control_comment(
    control_key: str, request_id: str, author_id: str, author_type: str,
) -> tuple[dict, dict]:
    """Re-read and authenticate a human command before applying it."""
    supplied_type = author_type.strip().casefold()
    if supplied_type not in {"atlassian", "customer"}:
        raise ValueError("Coordinator commands require a human Jira account")
    issue = get_resolver_issue(control_key, fields="comment", comment_limit=RESOLVE_COMMENT_LIMIT)
    comments = resolve_issue_comments(issue)
    comment = next((item for item in comments if str(item.get("id") or "") == request_id), None)
    author = comment.get("author") if isinstance(comment, dict) else None
    actual_type = str(
        (author.get("accountType") or author.get("account_type") or "")
        if isinstance(author, dict) else ""
    ).strip().casefold()
    if (
        not comment or jira_author_id(comment) != author_id
        or actual_type not in {"atlassian", "customer"} or actual_type != supplied_type
        or is_own_comment(comment) or not is_coordination_feedback(comment)
    ):
        raise ValueError("Coordinator command must match a recent human-authored Jira comment")
    return issue, comment


def checked_resolver_control(control_key: str, config: tuple[str, str, str]) -> dict:
    """Validate the live control ticket without requiring its full comment history."""
    control_label, team_field_id, _ = config
    control = get_resolver_issue(
        control_key,
        fields=f"summary,parent,status,labels,{team_field_id}",
    )
    if control_label not in labels(control):
        raise ValueError("Control marker is missing")
    if not parent_key(control):
        raise ValueError("Control ticket has no parent")
    if control_key.split("-", 1)[0] != bot_team_config("rbac-project-coordinator")["jira-project"]:
        raise ValueError("Control ticket project differs from the bot catalog")
    if not placement.enabled():
        if not team_id(control, team_field_id):
            raise ValueError("Control ticket has no Jira Team ID")
        if team_id(control, team_field_id) != bot_team_config("rbac-project-coordinator")["jira_team_id"]:
            raise ValueError("Control ticket Team ID differs from the bot catalog")
    return control


def _resolver_manifest_from_preflight(request: dict, control: dict, config: tuple[str, str, str]) -> dict:
    """Build the Resolver manifest from Rehor's paged latest-comment snapshot."""
    context = request.get("resolver_context")
    if not isinstance(context, dict):
        raise ValueError("A Rehor latest-comment resolver_context is required")
    control_key = key_of(control)
    parent = parent_key(control)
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
    control_comments = None
    for source in raw_sources:
        if (
            not isinstance(source, dict) or not isinstance(source.get("key"), str)
            or source.get("role") not in {"control", "epic", "child", "external"}
            or not isinstance(source.get("comments"), list)
            or len(source["comments"]) > RESOLVE_COMMENT_LIMIT
        ):
            raise ValueError("Resolver context has an invalid or oversized comment source")
        ticket_key = source["key"]
        if not ISSUE_KEY_RE.fullmatch(ticket_key):
            raise ValueError("Resolver context contains an invalid Jira key")
        if ticket_key == control_key:
            control_comments = source["comments"]
        sources.append({
            "ticket": ticket_key, "role": source["role"],
            "priority": source.get("priority", 99), "comments": source["comments"],
        })
    if control_comments is None:
        raise ValueError("Resolver context is missing control-ticket comments")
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
        body = " ".join(comment_body(source_comment).split()) if source_comment else ""
        if (
            not source_comment or not is_bot_authored(source_comment) or not quote or quote not in body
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
                or not LABEL_RE.fullmatch(completion_label)
                or type(timeout_hours) is not int or not 1 <= timeout_hours <= 168
                or not isinstance(author_hints, list)
                or any(not isinstance(item, str) or not item.strip() for item in author_hints)
                or request_id != "auto-triage-" + hashlib.sha256(batch_id.encode()).hexdigest()[:20]
            ):
                raise ValueError("Automatic after-triage Resolver request is invalid")
            for item in items:
                if not isinstance(item, dict) or not ISSUE_KEY_RE.fullmatch(str(item.get("ticket") or "")):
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
                    or not comment_body(queue_comment).startswith(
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
                        and any(hint in resolver_comment_author_identity(comment) for hint in hints)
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
                and str(item.get("status") or "").casefold() in COMPLETE_STATUSES
            }
            if not parked_blockers.intersection(completed):
                raise ValueError("Automatic unblock Resolver request has no completed parked-ticket blocker")
        target_ticket = None
    else:
        if trigger_kind is not None:
            raise ValueError("Resolver context contains an unsupported automatic trigger")
        command = next((item for item in control_comments if str(item.get("id") or "") == request_id), None)
        if command is None or is_own_comment(command) or not is_coordination_feedback(command):
            raise ValueError("Resolve request is not present in the recent control comments")
        command_text = coordinator_request_line(comment_body(command))
        matched = RESOLVE_COMMAND_RE.fullmatch(command_text)
        if matched is None:
            raise ValueError("Resolve request comment is not a supported /coord resolve command")
        target_ticket = matched[1].upper() if matched[1] else None
        if target_ticket != context.get("target_ticket"):
            raise ValueError("Resolver target ticket differs from the request comment")
    if pending_reset_request(control_comments):
        raise ValueError("Complete the pending /coord reset before resolving comments")

    watermark, boundary_ids = parse_resolve_watermark(
        control_comments, is_bot_authored=is_bot_authored, comment_body=comment_body,
    )
    fallback_reason = None
    plan = context.get("plan") if isinstance(context.get("plan"), dict) else {}
    if watermark is None:
        published_id = str(context.get("published_comment_id") or "")
        publication = next((
            item for item in control_comments
            if published_id and str(item.get("id") or "") == published_id and planner_receipt(item)
        ), None)
        publication_created = context.get("published_comment_created")
        if publication is not None:
            watermark = resolve_comment_time(publication)
        elif isinstance(publication_created, str):
            watermark = resolve_comment_time({"created": publication_created})
        elif automatic_unblock or automatic_comments or automatic_after_triage:
            watermark = now
        else:
            watermark = resolve_comment_time(command)
        if watermark is None:
            raise ValueError("Cannot establish the initial Resolver watermark")
        fallback_reason = (
            "plan publication" if publication or isinstance(publication_created, str)
            else "automatic trigger; plan publication is unavailable"
            if automatic_unblock or automatic_comments or automatic_after_triage
            else "resolve command; plan publication is unavailable"
        )

    catalog = bot_registry()
    saved, _ = effective_step_settings(
        control, step_options(catalog), comment_history=control_comments,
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
    intake = collect_manifest_comments(
        sources,
        watermark=watermark,
        boundary_ids=boundary_ids,
        run_started=now,
        is_own_comment=is_own_comment,
        comment_body=comment_body,
        catalog=catalog,
        limits=limits,
        unlimited_ticket=target_ticket,
    )
    external_context = _resolver_external_context(context, control_key, parent, plan)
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
        "limits": {**limits, "per_issue_read_cap": RESOLVE_COMMENT_LIMIT},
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
        if isinstance(label, str) and is_plan_repo_label(label)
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
    configured = load_project_repos()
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
                *(label for label in current.get("labels", []) if isinstance(label, str) and is_plan_repo_label(label)),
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
                                       if isinstance(label, str) and is_plan_repo_label(label)),
            },
            "parent": {
                "key": parent_key_value,
                "description": parent_snapshot.get("description", ""),
                "repo_labels": sorted(label for label in parent_snapshot.get("labels", [])
                                       if isinstance(label, str) and is_plan_repo_label(label)),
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
            issue = get_resolver_issue(issue_key, fields="summary,description")
            url = issue.get("self")
            return {
                "key": issue_key,
                "summary": plain_text(value(issue, "summary")),
                "description": plain_text(value(issue, "description")),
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
                    if github_repo(entry) == slug:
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
        if isinstance(item, dict) and ISSUE_KEY_RE.fullmatch(str(item.get("id") or ""))
    })
    pull_requests, pull_request_errors = list_review_pull_requests(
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


def _resolver_citation_is_verified(citation: dict, manifest: dict) -> bool:
    """Verify a model citation against the bounded Resolver evidence package."""
    kind = citation.get("type")
    if kind == "jira":
        key = str(citation.get("key") or "")
        keys = {
            str(item.get("key")) for item in manifest.get("ticket_snapshots", [])
            if isinstance(item, dict) and item.get("key")
        }
        keys.update(str(item) for item in manifest.get("jira_documents", []) if isinstance(item, str))
        return key in keys
    if kind == "pr":
        repository = str(citation.get("repository") or "")
        number = str(citation.get("number") or "")
        return any(
            isinstance(item, dict)
            and number == str(item.get("number"))
            and repository in {
                str(item.get("repository") or ""),
                str(item.get("upstream") or ""),
                str(item.get("url") or "").removeprefix("https://github.com/").split("/pull/", 1)[0],
            }
            for item in manifest.get("pull_requests", [])
        )
    if kind == "doc":
        reference = str(citation.get("ref") or "")
        documents = [
            item for field_name in ("project_documents", "review_documents")
            for item in manifest.get(field_name, []) if isinstance(item, dict)
        ]
        return any(reference in {
            str(item.get("url") or ""), str(item.get("path") or ""),
            str(item.get("jira_key") or ""), str(item.get("id") or ""),
        } for item in documents)
    if kind == "path":
        repository = str(citation.get("repository") or "")
        relative = str(citation.get("path") or "")
        if not repository or not relative or relative.startswith("/") or "\\" in relative:
            return False
        if any(part in {"", ".", ".."} for part in relative.split("/")):
            return False
        for snapshot in manifest.get("repository_snapshots", []):
            if not isinstance(snapshot, dict):
                continue
            slug = str(snapshot.get("repo") or "")
            root_value = snapshot.get("path")
            aliases = {slug, slug.rsplit("/", 1)[-1]}
            aliases.update(
                str(item) for item in snapshot.get("repository_names", []) if isinstance(item, str)
            )
            if repository not in aliases and repository not in {
                str(item) for item in snapshot.get("relationships", [])
            }:
                continue
            if not isinstance(root_value, str):
                continue
            try:
                root = Path(root_value).resolve(strict=True)
                target = (root / relative).resolve(strict=True)
                target.relative_to(root)
            except (OSError, RuntimeError, ValueError):
                continue
            if target.is_file():
                return True
        return False
    return False


def bot_registry() -> dict:
    """Load the shared agent catalog used for coordinator routing."""
    data = load_bot_catalog()
    if not isinstance(data, dict) or not isinstance(data.get("agents"), dict):
        raise ValueError("Bot catalog must contain an agents mapping")
    return data


def coordinator_trigger_label() -> str:
    """Read the control-ticket Jira label from the coordinator's catalog entry."""
    agent = bot_registry()["agents"].get("rbac-project-coordinator")
    trigger = agent.get("trigger") if isinstance(agent, dict) else None
    jira = trigger.get("jira") if isinstance(trigger, dict) else None
    values = jira.get("labels") if isinstance(jira, dict) else None
    if (not isinstance(values, list) or len(values) != 1
            or not isinstance(values[0], str) or not LABEL_RE.fullmatch(values[0])):
        raise ValueError("Coordinator must define exactly one valid Jira trigger label")
    return values[0]


def coordinator_repositories() -> set[str]:
    """Read the coordinator team's repository scope from the catalog."""
    catalog = bot_registry()
    coordinator = catalog["agents"].get("rbac-project-coordinator")
    refs = coordinator.get("teams") if isinstance(coordinator, dict) else None
    teams = catalog.get("teams")
    if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], str):
        raise ValueError("Coordinator must reference exactly one team")
    team = teams.get(refs[0]) if isinstance(teams, dict) else None
    repositories = team.get("repositories") if isinstance(team, dict) else None
    if not isinstance(repositories, list):
        raise ValueError("Coordinator team must define its repositories")
    names = [repo.get("name") if isinstance(repo, dict) else None for repo in repositories]
    if any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9-]+", name) for name in names):
        raise ValueError("Coordinator team has an invalid repository")
    if len(names) != len(set(names)):
        raise ValueError("Coordinator team has duplicate repositories")
    return set(names)


def implementation_bot() -> dict:
    """Resolve and validate the default label-triggered implementation bot."""
    agents = bot_registry()["agents"]
    coordinator = agents.get("rbac-project-coordinator")
    team_refs = coordinator.get("teams") if isinstance(coordinator, dict) else None
    if not isinstance(team_refs, list) or len(team_refs) != 1:
        raise ValueError("Coordinator must reference exactly one team")
    matches = {
        name: bot for name, bot in agents.items()
        if isinstance(bot, dict)
        and bot.get("role") == "implementation"
        and isinstance(bot.get("teams"), list)
        and team_refs[0] in bot["teams"]
        and isinstance(bot.get("trigger"), dict)
        and isinstance(bot["trigger"].get("jira"), dict)
        and "comment" not in bot["trigger"]["jira"]
    }
    default = matches.get(DEFAULT_AGENTS["implementation"])
    if default is not None:
        return validate_label_implementation(default)
    if len(matches) != 1:
        raise ValueError("Bot catalog has no unambiguous default label-triggered Jira implementation bot")
    return validate_label_implementation(next(iter(matches.values())))


def validate_label_implementation(bot: dict) -> dict:
    trigger = bot.get("trigger")
    jira = trigger.get("jira") if isinstance(trigger, dict) else None
    if not isinstance(jira, dict) or "comment" in jira:
        raise ValueError("Implementation bot must use a Jira label trigger")
    repositories = bot.get("repositories")
    trigger_labels = jira.get("labels")
    if (not isinstance(trigger_labels, list) or len(trigger_labels) != 1
            or not isinstance(trigger_labels[0], str) or not LABEL_RE.fullmatch(trigger_labels[0])):
        raise ValueError("Implementation bot must define exactly one valid Jira trigger label")
    if (
        not isinstance(trigger, dict)
        or not isinstance(trigger.get("use_repository_label"), bool)
    ):
        raise ValueError("Implementation bot trigger must define use_repository_label")
    if (
        not isinstance(repositories, list)
        or not repositories
    ):
        raise ValueError("Implementation bot must define valid target repositories")
    names: set[str] = set()
    for repository in repositories:
        if not isinstance(repository, dict):
            raise ValueError("Implementation bot repositories must be mappings")
        name = repository.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9-]+", name) or name in names:
            raise ValueError("Implementation bot repository names must be valid and unique")
        names.add(name)
        jira = repository.get("jira", [])
        if not isinstance(jira, list):
            raise ValueError(f"Jira config for {name} must be a list")
        repo_labels: list[str] = []
        for jira_config in jira:
            labels = jira_config.get("labels") if isinstance(jira_config, dict) else None
            if (
                not isinstance(labels, list)
                or not labels
                or any(not isinstance(label, str) or not LABEL_RE.fullmatch(label) for label in labels)
            ):
                raise ValueError(f"Jira config for {name} must define valid labels")
            repo_labels.extend(labels)
        if trigger["use_repository_label"] and f"repo:{name}" not in repo_labels:
            raise ValueError(f"Jira labels for {name} must include repo:{name}")
    return bot


def delegated_handoff_labels(repository: str, route: dict, catalog: dict) -> list[str]:
    """Verify that the approved delegation still matches the live catalog."""
    agent = catalog["agents"].get(route["agent"])
    if not isinstance(agent, dict) or agent.get("role") != "implementation":
        raise ValueError(f"Missing implementation agent {route['agent']} for {repository}")
    validate_label_implementation(agent)
    teams = catalog.get("teams") or {}
    owns_repository = any(
        team.get("jira_team_id") == route["team_id"]
        and any(repo.get("name") == repository for repo in team.get("repositories", []))
        for ref in agent.get("teams") or []
        if isinstance(team := teams.get(ref), dict)
    )
    trigger = agent["trigger"]
    target = next((repo for repo in agent["repositories"] if repo["name"] == repository), None)
    if (
        not owns_repository or not target or not trigger["use_repository_label"]
        or trigger["jira"]["labels"] != [route["label"]]
    ):
        raise ValueError(f"Delegated implementation for {repository} does not match the live catalog")
    return sorted({route["label"], *(label for item in target["jira"] for label in item["labels"])})


def approved_delegation(
    child: dict, assignment: dict, team_field_id: str, routes: dict[str, dict],
) -> dict:
    repository = assignment.get("repository")
    agent = assignment.get("agent")
    route = routes.get(repository, {})
    if assignment.get("lane") != "agent" or (not route and not agent):
        return {}
    if not route or agent != route["agent"] or team_id(child, team_field_id) != route["team_id"]:
        raise ValueError(f"Approved implementation for {repository} does not match the ticket's Jira Team and configured agent")
    return route


def repository_handoff_labels(repo_names: list[str], implementation_label: str) -> list[str]:
    """Return Jira labels from the implementation bot catalog for selected repos."""
    bot = implementation_bot()
    if implementation_label != bot["trigger"]["jira"]["labels"][0]:
        raise ValueError("Implementation trigger label differs from the bot catalog")
    repositories = {item["name"]: item for item in bot["repositories"]}
    team_repositories = coordinator_repositories()
    configured: list[str] = []
    for repo_name in repo_names:
        repository = repositories.get(repo_name)
        if repository is None:
            raise ValueError(f"Implementation bot does not handle repository {repo_name}")
        if repo_name not in team_repositories:
            raise ValueError(f"Coordinator team does not handle repository {repo_name}")
        if bot["trigger"]["use_repository_label"]:
            for jira_config in repository["jira"]:
                configured.extend(jira_config["labels"])
    configured.append(implementation_label)
    return sorted(set(configured))


def review_label_for(repo_name: str) -> str:
    """Resolve the review agent and GitHub trigger for the repository and team."""
    agents = bot_registry()["agents"]
    coordinator = agents.get("rbac-project-coordinator")
    team_refs = coordinator.get("teams") if isinstance(coordinator, dict) else None
    if not isinstance(team_refs, list) or len(team_refs) != 1:
        raise ValueError("Coordinator must reference exactly one team")
    matches = [
        agent for agent in agents.values()
        if isinstance(agent, dict) and agent.get("role") == "reviewer"
        and "labels" in github_trigger(agent)
        and isinstance(agent.get("teams"), list) and team_refs[0] in agent["teams"]
        and isinstance(agent.get("repositories"), list)
        and any(isinstance(repo, dict) and repo.get("name") == repo_name for repo in agent["repositories"])
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one review agent for repository {repo_name}")
    return github_trigger_label(matches[0], "Review agent")


def github_trigger(agent: dict) -> dict:
    trigger = agent.get("trigger")
    github = trigger.get("github") if isinstance(trigger, dict) else None
    return github if isinstance(github, dict) else {}


def github_trigger_label(agent: dict, name: str) -> str:
    values = github_trigger(agent).get("labels")
    if (not isinstance(values, list) or len(values) != 1
            or not isinstance(values[0], str) or not LABEL_RE.fullmatch(values[0])):
        raise ValueError(f"{name} must define exactly one valid GitHub trigger label")
    return values[0]


def pr_followup_label_for(repo_name: str) -> str | None:
    agent = bot_registry()["agents"].get("rbac-config-pr-label")
    repos = agent.get("repositories") if isinstance(agent, dict) else None
    if not isinstance(repos, list):
        raise ValueError("PR-label agent must define its repositories")
    if any(isinstance(repo, dict) and repo.get("name") == repo_name for repo in repos):
        return github_trigger_label(agent, "PR-label agent")
    return None


def github_repo(repo_config: dict) -> str:
    """Resolve the upstream GitHub repository from project-repos.json."""
    url = repo_config.get("upstream") or repo_config.get("url")
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?", str(url or ""))
    if not match:
        raise ValueError("Selected repository does not have a valid upstream GitHub URL")
    return f"{match.group(1)}/{match.group(2)}"


def run_gh(arguments: list[str]) -> str:
    result = subprocess.run(["gh", *arguments], capture_output=True, text=True, timeout=30, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[:500] or f"gh {' '.join(arguments)} failed")
    return result.stdout


def list_review_pull_requests(
    ticket_key: str | list[str], repo_names: list[str], *, project_repos: dict | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """Read open PRs mentioning a ticket without changing GitHub state."""
    repos = project_repos if isinstance(project_repos, dict) else load_project_repos()
    ticket_keys = [ticket_key] if isinstance(ticket_key, str) else sorted(set(ticket_key))
    markers = {
        key: re.compile(rf"(?<![A-Za-z0-9])\[{re.escape(key)}\](?![A-Za-z0-9])", re.IGNORECASE)
        for key in ticket_keys if ISSUE_KEY_RE.fullmatch(key)
    }
    if not markers:
        return [], {}
    matches = []
    errors = {}
    for repo_name in sorted(set(repo_names)):
        config = repos.get(repo_name)
        if not isinstance(config, dict):
            errors[repo_name] = f"Repository {repo_name} is missing from the repository catalog"
            continue
        if config.get("host") == "gitlab":
            continue
        try:
            upstream = github_repo(config)
            prs = json.loads(run_gh([
                "pr", "list", "--repo", upstream, "--state", "open", "--limit", "1000",
                "--json", "number,title,labels,author",
            ]))
            if not isinstance(prs, list):
                raise RuntimeError(f"gh pr list returned an invalid list for {upstream}")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            errors[repo_name] = str(error)
            continue
        for pr in prs:
            if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
                continue
            title = str(pr.get("title") or "")
            matched_tickets = sorted(key for key, marker in markers.items() if marker.search(title))
            if not matched_tickets:
                continue
            author = pr.get("author") if isinstance(pr.get("author"), dict) else {}
            raw_login = author.get("login")
            names = sorted({
                item.get("name") for item in pr.get("labels", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            })
            matches.append({
                "repository": repo_name,
                "upstream": upstream,
                "tickets": matched_tickets,
                "number": pr["number"],
                "title": title,
                "url": f"https://github.com/{upstream}/pull/{pr['number']}",
                "author": raw_login.strip() if isinstance(raw_login, str) else "unknown",
                "author_is_bot": author.get("is_bot") is True,
                "labels": names,
            })
    matches.sort(key=lambda item: (item["repository"], item["number"]))
    return matches, errors


def set_labels(issue_key: str, new_labels: list[str]) -> None:
    call_write("jira_update_issue", {"issue_key": issue_key, "fields": json.dumps({"labels": sorted(set(new_labels))})})
    actual = set(labels(get_issue(issue_key)))
    if actual != set(new_labels):
        raise RuntimeError(f"Label update not verified for {issue_key}")


def _comment_author_name(comment: dict) -> str:
    author = comment.get("author") if isinstance(comment, dict) else None
    if not isinstance(author, dict):
        return "unknown"
    return str(author.get("displayName") or author.get("display_name")
               or author.get("accountId") or author.get("account_id") or "unknown").strip()


def _parking_reason_text(reasons: list[dict]) -> str:
    rendered = []
    for reason in reasons:
        kind = reason.get("type")
        if kind == "question":
            rendered.append("open questions " + ", ".join(reason.get("question_ids", [])))
        elif kind == "external_dependency":
            rendered.append(f"blocked by {reason.get('blocker_key')} ({reason.get('status')})")
        elif kind == "no_implementation_agent":
            rendered.append(f"no implementation route for {reason.get('repository')} on Team {reason.get('team')}")
        elif kind == "dependent_of":
            rendered.append("depends on parked " + ", ".join(reason.get("ticket_ids", [])))
        elif kind == "manual":
            rendered.append(str(reason.get("text") or "manual parking"))
    return "; ".join(rendered) or "requires clarification"


def _parking_machine_line(reasons: list[dict]) -> str:
    by_type: dict[str, list[str]] = {}
    for reason in reasons:
        kind = reason.get("type")
        if kind == "question":
            by_type.setdefault(kind, []).extend(reason.get("question_ids", []))
        elif kind == "external_dependency":
            in_epic = "epic" if reason.get("in_epic") else "outside"
            by_type.setdefault(kind, []).append(
                f"{reason.get('blocker_key')}({reason.get('status')}|{in_epic})"
            )
        elif kind == "dependent_of":
            by_type.setdefault(kind, []).extend(reason.get("ticket_ids", []))
        elif kind == "no_implementation_agent":
            by_type.setdefault(kind, []).append(f"{reason.get('repository')}|{reason.get('team')}")
        elif kind == "manual":
            author = quote(str(reason.get("author") or "unknown")[:200], safe="")
            text = quote(str(reason.get("text") or "Manual parking request")[:500], safe="")
            by_type.setdefault(kind, []).append(
                f"comment:{reason.get('source_comment_id')} by {author} reason:{text}"
            )
    order = ("question", "external_dependency", "no_implementation_agent", "dependent_of", "manual")
    payload = "; ".join(
        f"{kind}={','.join(sorted(set(by_type[kind])))}" for kind in order if by_type.get(kind)
    )
    return "[park-reasons] " + payload


def park_approved_tickets(control: dict, children: list[dict], planner_plan: dict,
                          approval_comment: dict, config: tuple[str, str, str],
                          coordinator_entries_by_ticket: dict[str, list[dict]] | None = None) -> list[str]:
    """Write parked labels and combined description evidence, then verify Bot Memory."""
    parking_entries = planner_plan.get("parking", [])
    if not parking_entries:
        return []
    plan_version = int(planner_plan.get("plan_version") or 1)
    control_key = key_of(control)
    children_by_key = {key_of(child): child for child in children}
    existing_data = parking_state.read(control_key)
    records = dict(existing_data.get("records") or {})
    author = _comment_author_name(approval_comment)
    approval_id = str(approval_comment.get("id") or "")
    parked = []
    for entry in parking_entries:
        ticket_key = str(entry.get("ticket_id") or "")
        if not ISSUE_KEY_RE.fullmatch(ticket_key):
            # Parked P-N proposals remain in the plan and are not created.
            continue
        child = children_by_key.get(ticket_key)
        if child is None:
            raise ValueError(f"Parked ticket {ticket_key} is no longer in the approved Epic scope")
        child = get_resolver_issue(
            ticket_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if (
            parent_key(child) != parent_key(control) or ticket_key == key_of(control)
            or is_control_ticket(child, config[0])
            or team_id(control, config[1]) != team_id(child, config[1])
        ):
            raise ValueError(f"Parked ticket {ticket_key} changed its parent, Team, or control scope")
        reasons = entry.get("reasons")
        if not isinstance(reasons, list) or not reasons:
            raise ValueError(f"Parked ticket {ticket_key} has no validated reason")
        record = parking_state.record(
            ticket_key, reasons=reasons, plan_version=plan_version, author=author,
            source_comment_id=approval_id, existing=records.get(ticket_key),
        )
        description = str(value(child, "description") or "")
        marker = f"plan-v{plan_version}/park-{ticket_key}"
        update_entry = {
            "plan_version": plan_version, "type": "parked", "subject": ticket_key,
            "comment_id": approval_id, "author": author,
            "decision": "Parked: " + _parking_reason_text(reasons),
            "impact": "Excluded from implementation readiness and handoff until every reason is resolved.",
            "machine": _parking_machine_line(reasons), "ref": marker,
        }
        ticket_entries = coordinator_entries_by_ticket.setdefault(ticket_key, []) \
            if coordinator_entries_by_ticket is not None else []
        if not any(item.get("ref") == marker for item in ticket_entries if isinstance(item, dict)):
            ticket_entries.append(update_entry)
        combined_entries = ticket_entries or [update_entry]
        updated_description = append_coordinator_updates(
            description, combined_entries, plan_version=plan_version,
        )
        old_labels = set(labels(child))
        updated_labels = sorted(old_labels | {UNCLARIFIED_LABEL})
        fields = {}
        if set(updated_labels) != old_labels:
            fields["labels"] = updated_labels
        if updated_description != description:
            fields["description"] = updated_description
        if fields:
            call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,{config[1]}",
        )
        if UNCLARIFIED_LABEL not in labels(verified):
            raise RuntimeError(f"Parked label was not verified for {ticket_key}")
        verified_description = str(value(verified, "description") or "")
        if any(str(item.get("ref") or "") not in verified_description for item in combined_entries):
            raise RuntimeError(f"Coordinator approval entries were not verified for {ticket_key}")
        if marker not in verified_description or _parking_machine_line(reasons) not in verified_description:
            raise RuntimeError(f"Coordinator parking evidence was not verified for {ticket_key}")
        records[ticket_key] = record
        parked.append(ticket_key)
    if parked:
        parking_state.write(
            control_key, parent_key(control), str(value(control, "summary") or control_key), records,
        )
    return sorted(parked)


def approved_coordinator_entries(
    planner_plan: dict, approval_comment: dict, approved_diff_ids: set[str],
) -> dict[str, list[dict]]:
    """Build ticket-local footer entries from approved decisions and plan diffs."""
    version = int(planner_plan.get("plan_version") or 1)
    approval_id = str(approval_comment.get("id") or "0")
    approval_author = _comment_author_name(approval_comment)
    entries: dict[str, list[dict]] = {}

    def add(ticket_key: str, entry: dict) -> None:
        if ISSUE_KEY_RE.fullmatch(ticket_key) or re.fullmatch(r"P-[1-9][0-9]*", ticket_key):
            entries.setdefault(ticket_key, []).append(entry)

    for resolution in planner_plan.get("question_resolutions", []):
        if not isinstance(resolution, dict):
            continue
        question_id = str(resolution.get("question_id") or "")
        answer_comment_id = str(resolution.get("answer_comment_id") or approval_id)
        if not re.fullmatch(r"Q-[1-9][0-9]*", question_id):
            continue
        entry = {
            "plan_version": version, "type": "decision", "subject": question_id,
            "comment_id": answer_comment_id,
            "author": str(resolution.get("source_author") or approval_author),
            "decision": str(resolution.get("summary") or "Approved Planner question resolution."),
            "impact": f"Applied the approved {question_id} decision to this ticket.",
            "ref": f"plan-v{version}/{question_id}",
        }
        for ticket_key in resolution.get("ticket_ids", []) if isinstance(resolution.get("ticket_ids"), list) else []:
            if isinstance(ticket_key, str):
                add(ticket_key, entry)

    planned = {
        str(item.get("id")): item for item in planner_plan.get("tickets", [])
        if isinstance(item, dict) and item.get("id")
    }
    for diff in planner_plan.get("diff", []):
        if not isinstance(diff, dict) or str(diff.get("id") or "") not in approved_diff_ids:
            continue
        diff_id = str(diff.get("id"))
        ticket_key = str(diff.get("ticket_id") or "")
        operation = str(diff.get("operation") or "")
        summary = str(diff.get("summary") or "Approved plan change.").strip()
        if operation in {"create", "close"}:
            continue
        if operation == "remove_from_epic":
            kind = "scope_moved"
            impact = "Moved this ticket out of the approved Epic scope."
        elif operation == "split":
            kind = "split"
            impact = "Split this work into the approved parent and child tickets."
        elif operation == "link":
            kind = "new_dependency"
            impact = "Added the approved dependency to the ticket plan."
        elif operation == "refine" and re.search(r"\b(?:definition of done|DoD)\b", summary, re.IGNORECASE):
            kind = "dod_changed"
            impact = "Updated the ticket's definition of done in the approved plan."
        else:
            kind = "refine"
            impact = "Updated the ticket scope or routing in the approved plan."
        base = {
            "plan_version": version, "type": kind, "subject": ticket_key,
            "comment_id": approval_id, "author": approval_author,
            "decision": summary, "impact": impact,
        }
        add(ticket_key, {**base, "ref": f"plan-v{version}/{kind}-{diff_id}"})
        if operation == "split":
            for child_key, ticket in planned.items():
                if ticket.get("parent_id") == ticket_key:
                    add(child_key, {
                        **base, "subject": f"{ticket_key} → {child_key}",
                        "impact": f"Created as an approved child of split ticket {ticket_key}.",
                        "ref": f"plan-v{version}/split-{diff_id}-{child_key}",
                    })
    return entries


def write_approved_coordinator_entries(
    control: dict, ticket_key: str, entries: list[dict], config: tuple[str, str, str],
) -> None:
    """Write and re-read one combined Coordinator footer update for a ticket."""
    if not entries:
        return
    check_control_scope(control, config[1], config[0])
    live = get_resolver_issue(
        ticket_key, fields=f"parent,labels,description,{config[1]}",
    )
    if (
        parent_key(live) != parent_key(control) or ticket_key == key_of(control)
        or is_control_ticket(live, config[0])
    ):
        raise ValueError(f"{ticket_key} is no longer a child ticket in this Coordinator scope")
    description = str(value(live, "description") or "")
    version = max(int(item.get("plan_version") or 1) for item in entries)
    updated = append_coordinator_updates(description, entries, plan_version=version)
    if updated != description:
        call_write("jira_update_issue", {
            "issue_key": ticket_key, "fields": json.dumps({"description": updated}),
        })
    verified = get_resolver_issue(ticket_key, fields="description")
    verified_description = str(value(verified, "description") or "")
    if any(str(item.get("ref") or "") not in verified_description for item in entries):
        raise RuntimeError(f"Coordinator update block was not verified on {ticket_key}")


def dispatch_jira_comment(
    ticket_key: str, command: str, required_labels: list[str], *, triage_request: str | None = None,
) -> bool:
    issue = get_issue(ticket_key)
    intent_prefix = "Coordinator triage request: "
    intent = f"{intent_prefix}{triage_request} {command}" if triage_request else None
    last_intent = None
    for item in comments(issue):
        body = comment_body(item).strip()
        if intent and body.startswith(intent_prefix) and is_bot_authored(item):
            last_intent = body
        elif body == command and (intent is None or last_intent == intent) and is_bot_authored(item):
            return False
    existing = labels(issue)
    if set(required_labels) - set(existing):
        set_labels(ticket_key, existing + required_labels)
    if intent is not None and last_intent != intent:
        # Persist a request anchor while keeping the external slash command exact.
        call_write("jira_add_comment", {"issue_key": ticket_key, "comment": intent})
    call_write("jira_add_comment", {"issue_key": ticket_key, "comment": command})
    return True


def ensure_block_link(blocked_key: str, blocker_key: str) -> bool:
    """Create and verify a Blocks link from the prerequisite to its dependent."""
    current = get_resolver_issue(blocked_key, fields="issuelinks")
    blockers, _ = linked_issues(current)
    if blocker_key in blockers:
        return False
    call_write("jira_create_issue_link", {
        "link_type": "Blocks",
        "inward_issue_key": blocker_key,
        "outward_issue_key": blocked_key,
    })
    updated_blockers, _ = linked_issues(get_resolver_issue(blocked_key, fields="issuelinks"))
    if blocker_key not in updated_blockers:
        raise RuntimeError(f"Jira dependency link {blocker_key} blocks {blocked_key} was not verified")
    return True


def remove_block_link(blocked_key: str, blocker_key: str) -> bool:
    """Remove and verify one Jira Blocks link by its live link ID."""
    issue = get_resolver_issue(blocked_key, fields="issuelinks")
    target = next((
        link for link in value(issue, "issuelinks") or []
        if isinstance(link, dict)
        and "block" in str((link.get("type") or {}).get("name") or "").casefold()
        and key_of(link.get("inwardIssue") or link.get("inward_issue")) == blocker_key
    ), None)
    if target is None:
        return False
    link_id = str(target.get("id") or "")
    if not link_id.isdigit():
        raise ValueError(f"Jira Blocks link from {blocker_key} to {blocked_key} has no valid ID")
    call_write("jira_delete_issue_link", {"link_id": link_id})
    blockers, _related = linked_issues(get_resolver_issue(blocked_key, fields="issuelinks"))
    if blocker_key in blockers:
        raise RuntimeError(f"Jira dependency link {blocker_key} blocks {blocked_key} was not removed")
    return True


def write_definition_of_done(issue_key: str, plan_version: object, ticket: dict, *, plan_ref: str = "") -> bool:
    """Persist approved completion and verification criteria on the Jira ticket."""
    done = ticket.get("definition_of_done") or []
    verification = ticket.get("verification") or []
    if not done or not verification:
        raise ValueError(f"{issue_key} is missing approved Definition of Done or verification steps")
    marker = f"Coordinator plan v{plan_version}: Definition of Done"
    if plan_ref:
        marker += f" ({plan_ref})"
    issue = get_issue(issue_key)
    if any(marker in comment_body(comment) for comment in comments(issue)):
        return False
    body = marker + "\n\n" + "\n".join(f"- {item}" for item in done)
    body += "\n\nVerification\n" + "\n".join(f"- {item}" for item in verification)
    call_write("jira_add_comment", {"issue_key": issue_key, "comment": body})
    return True


def require_open_for_plan_edit(issue: dict, action: str) -> None:
    if is_complete(issue):
        raise ValueError(f"{key_of(issue)} is completed. Cannot apply {action}. Run /coord plan again.")
    if not is_planning_ticket(issue):
        raise ValueError(f"{key_of(issue)} is already under implementation or review. Run /coord plan again.")


def refinement_search_description(issue: dict) -> str:
    """Read the same description format the Planner saved, for the same Jira revision."""
    key = key_of(issue)
    rows = search_all(f'key = "{key}"', "summary,description,updated")
    if len(rows) != 1 or key_of(rows[0]) != key:
        raise RuntimeError(f"Could not verify the planner snapshot for {key}")
    projected = rows[0]
    updated = value(issue, "updated")
    if (not updated or value(projected, "updated") != updated
            or value(projected, "summary") != value(issue, "summary")):
        raise RuntimeError(f"Jira search and issue details disagree for {key}; retry the approved refinement")
    return strip_coordinator_updates(str(value(projected, "description") or "").strip())


def matches_planned_description(issue: dict, planned: str) -> bool:
    actual = strip_coordinator_updates(str(value(issue, "description") or "").strip())
    planned = strip_coordinator_updates(planned)
    if actual == planned:
        return True
    # Jira can turn a bare issue key in approved text into a Markdown link
    # when reading the issue back. Only unwrap links to the same Jira site's issue.
    browse_url = str(issue.get("browse_url") or "")
    base, _, key = browse_url.rpartition("/browse/")
    if key == key_of(issue) and base.startswith(("http://", "https://")):
        for reference in set(JIRA_REFERENCE_RE.findall(planned)):
            actual = actual.replace(f"[{reference}]({base}/browse/{reference})", reference)
    return actual == planned


def update_planned_ticket(control: dict, ticket_key: str, ticket: dict, source: dict,
                          control_label: str, team_field_id: str,
                          *, coordinator_entries: list[dict] | None = None, plan_version: int = 1) -> bool:
    """Apply an approved refinement to an existing ticket's title and scope."""
    issue = checked_child(control, ticket_key, control_label, team_field=team_field_id)
    require_open_for_plan_edit(issue, ticket["action"])
    summary = str(ticket.get("summary") or "").strip()
    description = str(ticket.get("description") or "").strip()
    if not summary or not description:
        raise ValueError(f"{ticket_key} refinement needs a summary and description")
    current_summary = str(value(issue, "summary") or "").strip()
    raw_current_description = str(value(issue, "description") or "").strip()
    current_description = strip_coordinator_updates(raw_current_description)
    already_refined = current_summary == summary and matches_planned_description(issue, description)
    footer_verified = all(
        isinstance(entry.get("ref"), str) and entry["ref"] in raw_current_description
        for entry in coordinator_entries or []
    )
    if coordinator_entries or "coordinator-updates:" in raw_current_description:
        target_description = append_coordinator_updates(
            description,
            coordinator_entries or [],
            plan_version=plan_version,
            existing_description=raw_current_description,
        )
    else:
        target_description = description
    if already_refined and footer_verified:
        return False
    original_summary = str(source.get("summary") or "").strip()
    original_description = strip_coordinator_updates(str(source.get("description") or "").strip())
    if not already_refined:
        if current_summary != original_summary:
            raise ValueError(f"{ticket_key} changed while applying the approved refinement")
        if current_description != original_description and refinement_search_description(issue) != original_description:
            raise ValueError(f"{ticket_key} changed while applying the approved refinement")
    call_write("jira_update_issue", {
        "issue_key": ticket_key,
        "fields": json.dumps({"summary": summary, "description": target_description}),
    })
    refreshed = get_issue(ticket_key)
    if str(value(refreshed, "summary") or "").strip() != summary:
        raise RuntimeError(f"Updated summary was not verified for {ticket_key}")
    if (not matches_planned_description(refreshed, description)
            and refinement_search_description(refreshed) != refinement_search_text(description)):
        raise RuntimeError(f"Updated description was not verified for {ticket_key}")
    return True


def remove_ticket_from_epic(ticket_key: str, expected_parent: str) -> bool:
    """Remove an approved out-of-scope issue from the Epic without deleting it."""
    issue = get_issue(ticket_key)
    if parent_key(issue) != expected_parent:
        return False
    parent = get_issue(expected_parent)
    parent_type = value(parent, "issuetype") or value(parent, "issue_type") or {}
    parent_name = str(parent_type.get("name") or "").casefold() if isinstance(parent_type, dict) else str(parent_type).casefold()
    field = "epicKey" if parent_name == "epic" else "parent"
    call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps({field: None})})
    if parent_key(get_issue(ticket_key)) == expected_parent:
        raise RuntimeError(f"Ticket {ticket_key} is still linked to Epic {expected_parent}")
    return True


def is_plan_feedback(comment: dict) -> bool:
    """Keep informational questions from superseding a pending Jira write."""
    if not is_coordination_feedback(comment):
        return False
    body = comment_body(comment)
    first = coordinator_request_line(body)
    if any(pattern.fullmatch(first) for pattern in (TRIAGE_SELECTOR_RE, LIST_RE, ASK_RE, STATUS_RE, CONTINUE_PLAN_RE, STEPS_RE)):
        return False
    return body.lstrip().casefold().startswith(COORDINATOR_ROLE_PREFIX.casefold()) or any(
        pattern.fullmatch(first) for pattern in (APPROVAL_RE, CREATE_SELECTOR_RE, COMPLETE_RE)
    )


def approved_diff_selection(control: dict, approval_comment_id: str, planner_plan: dict) -> tuple[set[str], set[str]]:
    """Accumulate line approvals made after the current planner package."""
    items = comments(control)
    plan_positions = [
        index for index, item in enumerate(items)
        if str(item.get("id") or "") == str(planner_plan.get("comment_id") or "")
    ]
    approval_positions = [
        index for index, item in enumerate(items)
        if str(item.get("id") or "") == approval_comment_id
    ]
    if len(plan_positions) != 1 or len(approval_positions) != 1 or plan_positions[0] >= approval_positions[0]:
        raise ValueError("Approval must follow the latest planner package")
    parked_ids = {
        str(item.get("ticket_id")) for item in planner_plan.get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    all_diff_ids = {
        str(item.get("id")) for item in planner_plan.get("diff", [])
        if isinstance(item, dict) and re.fullmatch(r"D[1-9][0-9]*", str(item.get("id") or ""))
    }
    diff_ids = {
        str(item.get("id")) for item in planner_plan.get("diff", [])
        if isinstance(item, dict) and item.get("ticket_id") not in parked_ids
        and str(item.get("id")) in all_diff_ids
    }
    approvals = set()
    for item in items[plan_positions[0] + 1:approval_positions[0] + 1]:
        if not is_coordination_feedback(item):
            continue
        match = APPROVAL_RE.fullmatch(coordinator_request_line(comment_body(item)))
        if not match:
            continue
        selection = match[1]
        if not selection or selection.casefold() == "all":
            approvals.update(diff_ids)
        else:
            chosen = {value.strip().upper() for value in selection.split(",")}
            unknown = chosen - all_diff_ids
            if unknown:
                raise ValueError("Approval references unknown change IDs: " + ", ".join(sorted(unknown)))
            approvals.update(chosen & diff_ids)
    return approvals, diff_ids - approvals


def set_state(
    request: dict,
    config: tuple[str, str, str],
    *,
    approved_plan: bool = False,
) -> dict:
    state = request.get("state")
    if state not in STATES:
        raise ValueError("Unknown coordinator state")
    _, team_field_id, _ = config
    strict = state in {
        "dev-bot-coordinator:active",
        "dev-bot-coordinator:complete",
    }
    control = checked_control(request["control_key"], config, require_parent=strict, require_team=strict)
    if (
        "dev-bot-coordinator:needs-plan" in labels(control)
        and state != "dev-bot-coordinator:needs-plan"
        and not approved_plan
    ):
        raise ValueError("A needs-plan project requires a fresh user-approved plan before changing state")
    if state == "dev-bot-coordinator:active":
        if not approved_plan and state not in labels(control):
            raise ValueError("Activation requires an approved planner package")
        _, assessment = fresh_assessment(control, config)
        if assessment["gaps"]:
            raise ValueError("Plan gate failed: " + "; ".join(assessment["gaps"]))
        planner_plan = assessment["planner_plan"]
        if not planner_plan["current"]:
            raise ValueError("A current PLANNER plan is required before activating coordination")
    if state == "dev-bot-coordinator:complete":
        comment_id = str(request.get("request_comment_id") or "")
        if not comment_id:
            raise ValueError("Completion requires an explicit control comment ID")
        request_comment(control, comment_id, COMPLETE_RE, single_line=True)
        children, assessment = fresh_assessment(control, config)
        excluded = set(assessment["excluded_ticket_keys"])
        if assessment["gaps"] or any(
            not is_complete(child) for child in children if key_of(child) not in excluded
        ) or assessment.get("parked"):
            raise ValueError("In-scope implementation tickets are not all complete")
        transition_to_release_pending(parent_key(control))
        transition_to_release_pending(key_of(control))
    current = labels(control)
    updated = [label for label in current if label not in STATES]
    updated.append(state)
    if set(updated) != set(current):
        set_labels(key_of(control), updated)
    return {"control_key": key_of(control), "state": state}


def transition_to_release_pending(issue_key: str) -> bool:
    """Transition a verified parent/control issue into Release Pending."""
    issue = get_issue(issue_key)
    current = value(issue, "status") or {}
    current_name = str(current.get("name") or "") if isinstance(current, dict) else str(current)
    if current_name.casefold() == "release pending":
        return False
    result = jira_call("jira_get_transitions", {"issue_key": issue_key})
    if not isinstance(result, dict) or result.get("isError") or result.get("success") is False:
        raise RuntimeError(f"Could not read transitions for {issue_key}")
    transitions = result.get("transitions")
    if not isinstance(transitions, list):
        nested = result.get("data")
        transitions = nested.get("transitions") if isinstance(nested, dict) else None
    if not isinstance(transitions, list):
        raise RuntimeError(f"Jira returned no transitions for {issue_key}")
    target = next((
        item for item in transitions
        if isinstance(item, dict)
        and str((item.get("to") or {}).get("name") or "").casefold() == "release pending"
    ), None)
    if target is None:
        raise ValueError(f"{issue_key} has no transition to Release Pending")
    transition_id = str(target.get("id") or "")
    if not transition_id:
        raise ValueError(f"Release Pending transition has no id for {issue_key}")
    call_write("jira_transition_issue", {"issue_key": issue_key, "transition_id": transition_id})
    refreshed = get_issue(issue_key)
    status = value(refreshed, "status") or {}
    name = str(status.get("name") or "") if isinstance(status, dict) else str(status)
    if name.casefold() != "release pending":
        raise RuntimeError(f"Release Pending transition was not verified for {issue_key}")
    return True


def fresh_assessment(control: dict, config: tuple[str, str, str]) -> tuple[list[dict], dict]:
    control_label, team_field_id, implementation_label = config
    control_team_id = team_id(control, team_field_id)
    configured_team_id = bot_team_config("rbac-project-coordinator")["jira_team_id"]
    if not placement.enabled() and control_team_id != configured_team_id:
        raise ValueError("Control ticket Team ID differs from the bot catalog")
    parent = parent_key(control)
    siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
    children = implementation_children(siblings, control, team_field_id, control_label)
    repositories = set(load_project_repos())
    planner_plan = current_planner_plan(control, children, team_field_id, repositories)
    excluded = set(planner_plan.get("excluded_ticket_keys", [])) if (
        planner_plan.get("current") and planner_plan.get("application_started")
        and not open_epic_questions(planner_plan)
    ) else set()
    work = [child for child in children if key_of(child) not in excluded]
    assessment = evaluate(
        control,
        work,
        repositories,
        implementation_label,
        team_field_id,
        delegated_implementations(),
        placement_team_id=configured_team_id if placement.enabled() else None,
        allow_empty_work=bool(excluded),
        deferred_placement_keys=frozenset(planner_plan.get("deferred_placement_keys", [])),
        parked_ticket_keys=frozenset(plan_parked_ticket_ids(planner_plan)),
        prerequisite_children=tuple(implementation_children(
            siblings, control, team_field_id, control_label, team_scoped=False,
        )) if control_team_id else (),
    )
    if has_active_team_control(siblings, control, team_field_id, control_label):
        assessment["gaps"].append("Parent has multiple same-Team control tickets")
        assessment["ready"] = []
    assessment["planner_plan"] = planner_plan
    assessment["excluded_ticket_keys"] = sorted(excluded)
    return children, assessment


def sync_needs_info(request: dict, config: tuple[str, str, str]) -> dict:
    """Mirror the latest planner's unanswered ticket questions into Jira labels."""
    control = checked_control(request["control_key"], config)
    children, assessment = fresh_assessment(control, config)
    planner_plan = assessment["planner_plan"]
    review = None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from planner_task_document_state import read_state

    stored = read_state(key_of(control), parent_key(control))
    if stored is not None:
        state = stored["data"]
        candidate = state.get("pending_repository_review")
        if isinstance(candidate, dict):
            current_hash = ticket_plan_digest(planner_ticket_snapshot(children, config[1]))
            marker = f"Repository review request: {candidate['request_comment_id']}"
            receipts = [
                item for item in comments(control)
                if is_bot_authored(item)
                and str(item.get("id") or "") == candidate.get("comment_id")
                and marker in comment_body(item).splitlines()
            ]
            if (
                candidate.get("ticket_snapshot_hash") == current_hash
                and candidate.get("comment_id")
                and len(receipts) == 1
            ):
                review = candidate
    if review is not None:
        planner_plan = {"questions": [{"ticket_ids": review["needs_info"]}], "tickets": []}
    elif not planner_plan["current"]:
        raise ValueError("A current planner plan or repository review is required before syncing clarification labels")
    # Only existing direct Epic children can carry this Jira label. P-N
    # proposals remain in the question package until clarification is resolved.
    retained = set(planner_plan.get("excluded_ticket_keys", []))
    retained.update(planner_plan.get("deferred_placement_keys", []))
    open_children = [child for child in children if key_of(child) not in retained and not is_complete(child)]
    needs_info = plan_question_ticket_keys(planner_plan) & {key_of(child) for child in open_children}
    updated = []
    for child in open_children:
        ticket_key = key_of(child)
        child = checked_child(control, ticket_key, config[0], team_field=config[1])
        existing = set(labels(child))
        next_labels = set(existing)
        if ticket_key in needs_info:
            next_labels.add(NEEDS_INFO_LABEL)
        else:
            next_labels.discard(NEEDS_INFO_LABEL)
        if next_labels != existing:
            set_labels(ticket_key, sorted(next_labels))
            updated.append(ticket_key)
    return {
        "control_key": key_of(control),
        "label": NEEDS_INFO_LABEL,
        "tickets_needing_info": sorted(needs_info),
        "updated_tickets": updated,
    }


def plan_question_ticket_keys(plan: dict) -> set[str]:
    questions = [question for question in plan.get("questions", []) if isinstance(question, dict)]
    keys = {
        ticket_id for question in questions for ticket_id in question.get("ticket_ids", [])
        if isinstance(ticket_id, str)
    }
    criteria = {question["criterion_id"] for question in questions if question.get("criterion_id")}
    keys.update(
        str(ticket.get("id")) for ticket in plan.get("tickets", [])
        if isinstance(ticket, dict) and criteria.intersection(ticket.get("criterion_ids") or [])
    )
    return keys


def open_epic_questions(plan: dict) -> list[dict]:
    return [
        question for question in plan.get("questions", [])
        if isinstance(question, dict) and question.get("scope", "epic") != "tickets"
    ]


def plan_parked_ticket_ids(plan: dict) -> set[str]:
    return {
        str(item.get("ticket_id")) for item in plan.get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }


def unpark_handoff_candidates(
    previously_parked: set[str], currently_parked: set[str], run: dict,
    actions: list[dict] | None = None,
) -> set[str]:
    """Recover same-cycle handoffs across a retry after the plan write succeeded."""
    raw_published_parked = run.get("parked_ticket_ids_at_publish")
    published_parked = {
        item for item in raw_published_parked if isinstance(item, str)
        and ISSUE_KEY_RE.fullmatch(item)
    } if isinstance(raw_published_parked, list) else set()
    action_items = actions if isinstance(actions, list) else list((run.get("actions") or {}).values())
    retryable_unparks = {
        str(action.get("ticket")) for action in action_items
        if isinstance(action, dict) and action.get("status") == "accepted"
        and action.get("application_track") == "direct" and action.get("type") == "unpark"
        and action.get("application_status") != "applied"
        and isinstance(action.get("ticket"), str)
    }
    return ((previously_parked | published_parked) - currently_parked) | (retryable_unparks - currently_parked)


def _unparked_ticket_labels(
    issue: dict, ticket_key: str, plan: dict, team_field_id: str,
) -> list[str]:
    """Restore the approved execution labels when direct resolution unparks a ticket."""
    from plan_contract import compatibility_assignments

    tickets = {
        str(item.get("id")): item for item in plan.get("tickets", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    assignments = compatibility_assignments(plan, set(tickets))
    assignment = assignments.get(ticket_key)
    if not isinstance(assignment, dict):
        raise ValueError(f"{ticket_key} has no active approved assignment after unpark")
    lane = assignment.get("lane")
    repository = assignment.get("repository")
    phase = assignment.get("phase")
    if lane not in {"agent", "human"} or not isinstance(phase, str) or not PHASE_RE.fullmatch(phase):
        raise ValueError(f"{ticket_key} has invalid approved phase or lane after unpark")
    if lane == "agent" and is_assigned(value(issue, "assignee")):
        raise ValueError(f"{ticket_key} is assigned to a person and cannot be handed to an agent")
    repo_labels = {label[5:] for label in labels(issue) if is_plan_repo_label(label)}
    if placement.enabled():
        if requires_placement(issue) and repo_labels != {repository}:
            raise ValueError(f"{ticket_key} no longer matches its approved repository placement")
    elif repository:
        if repo_labels and repo_labels != {repository}:
            raise ValueError(f"{ticket_key} has a repository label that differs from the approved plan")
        repo_labels.add(str(repository))

    updated = {
        label for label in labels(issue)
        if not PHASE_RE.fullmatch(label)
        and label not in {AGENT_READY_LABEL, HUMAN_READY_LABEL, UNCLARIFIED_LABEL}
        and not (not placement.enabled() and is_plan_repo_label(label))
    }
    updated.add(phase)
    updated.add(AGENT_READY_LABEL if lane == "agent" else HUMAN_READY_LABEL)
    updated.update(f"repo:{repository_name}" for repository_name in repo_labels)
    if tickets[ticket_key].get("action") == "split":
        updated.add(HUMAN_ONLY_LABEL)
    return sorted(updated)


def _direct_approved_snapshot_hash(control: dict, config: tuple[str, str, str], state: dict) -> str:
    """Hash the live Coordinator snapshot used by handoff approval markers."""
    control_key = key_of(control)
    fresh_control = get_resolver_issue(control_key, fields=f"parent,labels,status,{config[1]}")
    if parent_key(fresh_control) != parent_key(control):
        raise ValueError("The control ticket parent changed during the direct plan update")
    siblings = search_all(f'parent = "{parent_key(fresh_control)}" ORDER BY key ASC')
    children = implementation_children(siblings, fresh_control, config[1], config[0])
    validation_manifest = state.get("validation_manifest")
    deferred = validation_manifest.get("deferred_placement_keys", []) if isinstance(validation_manifest, dict) else []
    snapshot = ticket_plan_snapshot(
        children, config[1], config[2], planner_plan={"deferred_placement_keys": deferred},
    )
    return ticket_plan_digest(snapshot)


def _read_coordinator_plan_state(control: dict) -> dict | None:
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from planner_task_document_state import read_state

    saved = read_state(key_of(control), parent_key(control))
    return saved.get("data") if isinstance(saved, dict) and isinstance(saved.get("data"), dict) else None


def _handoff_newly_unparked(
    control: dict, config: tuple[str, str, str], ticket_keys: set[str], *,
    excluded_ticket_keys: set[str] | None = None,
) -> dict:
    """Hand off newly active tickets in this cycle when the approved plan is still ready."""
    candidates = set(ticket_keys) - set(excluded_ticket_keys or ())
    if not candidates:
        return {"handed_off": [], "failures": [], "skipped": []}
    if "dev-bot-coordinator:active" not in labels(control):
        return {"handed_off": [], "failures": [], "skipped": sorted(candidates)}
    children, assessment = fresh_assessment(control, config)
    plan = assessment["planner_plan"]
    if not plan.get("current") or assessment.get("gaps"):
        return {
            "handed_off": [], "failures": [], "skipped": sorted(candidates),
            "reason": "; ".join(assessment.get("gaps", [])) or "The approved plan is not current.",
        }
    snapshot_hash = ticket_plan_digest(
        ticket_plan_snapshot(children, config[1], config[2], planner_plan=plan),
    )
    ready = {item["key"] for item in assessment.get("ready", []) if isinstance(item, dict) and item.get("key")}
    by_key = {key_of(child): child for child in children}
    handed_off = []
    failures = []
    skipped = []
    for ticket_key in sorted(candidates):
        if ticket_key not in ready:
            skipped.append(ticket_key)
            continue
        assignment = plan.get("assignments", {}).get(ticket_key)
        if not isinstance(assignment, dict) or assignment.get("lane") != "agent":
            skipped.append(ticket_key)
            continue
        repo_labels = {
            label[5:] for label in labels(by_key[ticket_key]) if is_plan_repo_label(label)
        }
        repositories = sorted(repo_labels) or [assignment.get("repository")]
        try:
            result = handoff({
                "control_key": key_of(control), "ticket_key": ticket_key,
                "repos": repositories, "approved_plan_snapshot_hash": snapshot_hash,
            }, config, continuing_plan=True)
        except (OSError, RuntimeError, ValueError) as error:
            failures.append({"ticket_key": ticket_key, "error": str(error)})
        else:
            if result.get("triggered"):
                handed_off.append(ticket_key)
    return {"handed_off": handed_off, "failures": failures, "skipped": skipped}


def active_implementation_keys(project, repository, handoff_labels, trigger_label, command, recent_keys):
    """Find the selected agent's implementation handoffs that still occupy a slot."""
    required = set(handoff_labels)
    repo_labels = {f"repo:{repository}", *(label for label in required if label.startswith("repo:"))}
    labels_jql = ", ".join(map(json.dumps, sorted(repo_labels)))
    issues = {
        key_of(issue): issue for issue in search_all(
            f'project = "{project}" AND labels IN ({labels_jql}) AND statusCategory != Done', "labels,status",
        )
    }
    # Direct reads include handoffs that have not propagated to Jira search yet.
    issues.update({key: get_issue(key) for key in recent_keys if key.startswith(f"{project}-")})
    active = set()
    for key, issue in issues.items():
        if not key or is_complete(issue) or status_name(issue).strip().casefold() in REVIEW_STATUSES:
            continue
        issue_labels = set(labels(issue))
        if issue_labels & {HUMAN_ONLY_LABEL, HUMAN_READY_LABEL} or not (issue_labels & repo_labels):
            continue
        if trigger_label and trigger_label in issue_labels:
            active.add(key)
        elif command and required <= issue_labels:
            if any(comment_body(item).strip() == command for item in comments(get_issue(key))):
                active.add(key)
    return active


def handoff(
    request: dict,
    config: tuple[str, str, str],
    *,
    approved_plan: bool = False,
    continuing_plan: bool = False,
) -> dict:
    control = checked_control(request["control_key"], config)
    _, team_field_id, implementation_label = config
    control_comments = comments(control)
    latest_request = next((
        str(item.get("id") or "") for item in reversed(control_comments) if planner_focus(item) is not None
    ), None)
    receipts = [item for item in control_comments if latest_request and planner_receipt(item) == latest_request]
    if latest_request and not receipts:
        raise ValueError("A planner request is still pending; wait for the current plan before handoff")
    control_states = set(labels(control)) & STATES
    if "dev-bot-coordinator:needs-plan" in control_states and not approved_plan:
        raise ValueError("Plan changes are waiting for a new user approval before handoff")
    ticket_key = request["ticket_key"]
    checked_child(control, ticket_key, config[0], team_field=team_field_id)
    children, assessment = fresh_assessment(control, config)
    if assessment["gaps"]:
        raise ValueError("Plan gate failed: " + "; ".join(assessment["gaps"]))
    planner_plan = assessment["planner_plan"]
    if latest_request and not any(
        planner_receipt_input(item) is None or str(item.get("id") or "") == planner_plan["comment_id"]
        for item in receipts
    ):
        raise ValueError("A planner request is still pending; wait for its verified publication before handoff")
    if not planner_plan["current"]:
        raise ValueError("A current PLANNER plan is required before implementation handoff")
    if open_epic_questions(planner_plan):
        raise ValueError("Blocking planner questions must be resolved before implementation handoff")
    if UNCLARIFIED_LABEL in labels(checked_child(control, ticket_key, config[0], team_field=team_field_id)):
        raise ValueError(f"{ticket_key} is parked with dev-bot-unclarified and cannot be handed off")
    if not approved_plan:
        if "dev-bot-coordinator:active" not in control_states or not planner_plan.get("application_started"):
            raise ValueError("Handoff requires an active project with an approved planner package")
        expected_snapshot_hash = request.get("approved_plan_snapshot_hash")
        actual_snapshot_hash = ticket_plan_digest(
            ticket_plan_snapshot(children, team_field_id, implementation_label, planner_plan=planner_plan)
        )
        if expected_snapshot_hash != actual_snapshot_hash:
            raise ValueError("Plan inputs changed after approval; refresh the PLANNER plan and request approval")
        applied_hashes = applied_plan_hashes(control_comments, planner_plan["plan_digest"])
        if actual_snapshot_hash not in applied_hashes and not (
            continuing_plan and applied_hashes and any(is_complete(child) for child in children)
        ):
            raise ValueError("The current ticket snapshot has no verified coordinator approval")
    ready = {item["key"]: item for item in assessment["ready"]}
    if ticket_key not in ready:
        ticket = next(
            (item for item in assessment["tickets"] if item["key"] == ticket_key),
            None,
        )
        blocked = next(
            (item for item in assessment["blocked_tickets"] if item["key"] == ticket_key),
            None,
        )
        if blocked:
            raise ValueError(f"{ticket_key} is blocked: {'; '.join(blocked['reasons'])}")
        if ticket_key in assessment["waiting"]:
            dependencies = assessment.get("waiting_reasons", {}).get(ticket_key, [])
            detail = ", ".join(dependencies) or "an incomplete or external dependency"
            raise ValueError(f"{ticket_key} is waiting on unresolved transitive prerequisites: {detail}")
        if ticket and ticket["implementation_labeled"]:
            raise ValueError(f"{ticket_key} is already released to the implementation bot")
        raise ValueError(f"{ticket_key} is not a runnable implementation ticket")
    child = checked_child(
        control, ticket_key, config[0], team_field=team_field_id,
    )
    planned_assignment = planner_plan["assignments"].get(ticket_key)
    if not planned_assignment:
        raise ValueError(f"{ticket_key} is missing from the current PLANNER assignment map")
    if planned_assignment.get("lane") != "agent":
        raise ValueError(f"{ticket_key} is assigned to the human lane")
    if planned_assignment["phase"] not in labels(child):
        raise ValueError("Implementation ticket phase label differs from the current PLANNER plan")
    selected_repos = request.get("repos") or []
    if isinstance(selected_repos, str):
        selected_repos = [selected_repos]
    allowed = set(assessment["allowed_repos"])
    if not selected_repos or set(selected_repos) - allowed or set(selected_repos) - set(load_project_repos()):
        raise ValueError("Selected repos must be configured and in project scope")
    if set(selected_repos) != {planned_assignment["repository"]}:
        raise ValueError("Selected repositories differ from the current PLANNER assignment")
    existing_repos = {label[5:] for label in labels(child) if is_plan_repo_label(label)}
    if existing_repos and existing_repos != set(selected_repos):
        raise ValueError("Existing ticket repo labels differ from selected repos")
    if not approved_plan and expected_snapshot_hash is not None:
        current_children, current_assessment = fresh_assessment(control, config)
        current_snapshot_hash = ticket_plan_digest(
            ticket_plan_snapshot(
                current_children, team_field_id, implementation_label,
                planner_plan=current_assessment["planner_plan"],
            )
        )
        if current_snapshot_hash != expected_snapshot_hash:
            raise ValueError("Plan inputs changed during handoff validation; refresh the PLANNER plan and request approval")
        child = next(item for item in current_children if key_of(item) == ticket_key)
    choices = stored_agent_choices(control, planner_plan["plan_digest"]) or {}
    repository = planned_assignment["repository"]
    routes = delegated_implementations()
    delegation = approved_delegation(child, planned_assignment, team_field_id, routes)
    agent = delegation.get("agent") or choices.get("implementation", DEFAULT_AGENTS["implementation"])
    catalog = bot_registry()
    command = None
    trigger_label = None
    if delegation:
        handoff_labels = delegated_handoff_labels(repository, delegation, catalog)
        trigger_label = delegation["label"]
    elif agent == DEFAULT_AGENTS["implementation"]:
        handoff_labels = repository_handoff_labels(selected_repos, implementation_label)
        trigger_label = implementation_label
    else:
        command, handoff_labels = comment_route(catalog, "implementation", agent, repository)

    IMPLEMENTATION_HANDOFF_STATE.mkdir(parents=True, exist_ok=True)
    state_file = IMPLEMENTATION_HANDOFF_STATE / hashlib.sha256(repository.encode()).hexdigest()
    with state_file.open("a+", encoding="utf-8") as state:
        fcntl.flock(state, fcntl.LOCK_EX)
        state.seek(0)
        recent_keys = set(state.read().splitlines())
        active = active_implementation_keys(
            key_of(control).split("-", 1)[0], repository, handoff_labels, trigger_label, command, recent_keys,
        )
        if ticket_key not in active and len(active) >= IMPLEMENTATION_LIMIT_PER_AGENT_REPO:
            raise ValueError(
                f"{agent} has {len(active)} implementation tickets for {repository}. "
                f"The limit is {IMPLEMENTATION_LIMIT_PER_AGENT_REPO} per agent per repository."
            )
        if ticket_key not in recent_keys:
            print(ticket_key, file=state, flush=True)
        checked_child(control, ticket_key, config[0], team_field=team_field_id)
        if command:
            triggered = dispatch_jira_comment(ticket_key, command, handoff_labels)
        else:
            latest_labels = labels(get_issue(ticket_key))
            triggered = not set(handoff_labels).issubset(latest_labels)
            if triggered:
                set_labels(ticket_key, latest_labels + handoff_labels)
    refreshed_control = get_issue(key_of(control))
    refreshed_children, refreshed_assessment = fresh_assessment(refreshed_control, config)
    refreshed_snapshot = ticket_plan_snapshot(
        refreshed_children, team_field_id, implementation_label,
        planner_plan=refreshed_assessment["planner_plan"],
    )
    return {
        "ticket_key": ticket_key,
        "released_repos": sorted(set(selected_repos)),
        "released_labels": handoff_labels,
        "agent": agent,
        "triggered": triggered,
        "plan_snapshot": refreshed_snapshot,
        "approved_plan_snapshot_hash": ticket_plan_digest(refreshed_snapshot),
    }


def label_review_prs(request: dict, config: tuple[str, str, str]) -> dict:
    """Route open GitHub PRs whose title contains the direct child's Jira key."""
    control = checked_control(request["control_key"], config)
    control_label, team_field_id, implementation_label = config
    ticket_key = request.get("ticket_key")
    child = checked_child(control, ticket_key, control_label, team_field=team_field_id)
    child_labels = labels(child)
    code_review = status_name(child).strip().casefold() == "code review"
    delegations = delegated_implementations()
    route = delegated_implementation(child, team_field_id, delegations)
    released = implementation_label in child_labels or route.get("label") in child_labels
    allowed_repos = {label[5:] for label in labels(control) if is_plan_repo_label(label)}
    selected_repos = {label[5:] for label in child_labels if is_plan_repo_label(label)}
    if not code_review and (not released or not selected_repos):
        return {"ticket_key": ticket_key, "labeled": [], "already_labeled": []}
    _, assessment = fresh_assessment(control, config)
    if ticket_key in assessment["excluded_ticket_keys"]:
        return {"ticket_key": ticket_key, "labeled": [], "already_labeled": []}
    if placement.enabled():
        if len(selected_repos) != 1:
            raise ValueError("Place this ticket in one repository before PR follow-up")
        allowed_repos = selected_repos
    elif selected_repos - allowed_repos:
        raise ValueError("Ticket repo labels must be present on the control ticket allowlist")

    catalog = bot_registry()
    options = step_options(catalog)
    settings, explicit = effective_step_settings(control, options)
    default_reviewer = DEFAULT_AGENTS["review"]
    reviewers = options["review"].get(settings["review"], ())
    comment_reviewers = [agent for agent in reviewers if agent != default_reviewer]
    project_repos = load_project_repos()
    labeled: list[dict] = []
    already_labeled: list[dict] = []
    label_failures: list[dict] = []
    reviews_requested: list[dict] = []
    review_failures: list[dict] = []
    repository_errors: dict[str, str] = {}
    bot_login = os.environ.get("GH_USER_NAME", "").strip().casefold()
    followup_bot_logins = {"platex-rehor-bot", bot_login}
    review_repos = []
    for repo_name in sorted(selected_repos or allowed_repos):
        delegated_route = delegations.get(repo_name)
        if not delegated_route or delegated_route["team_id"] != team_id(child, team_field_id):
            review_repos.append(repo_name)
    open_prs, repository_errors = list_review_pull_requests(
        ticket_key, review_repos, project_repos=project_repos,
    )
    for pr_match in open_prs:
        repo_name = pr_match["repository"]
        upstream = pr_match["upstream"]
        pr = {
            "number": pr_match["number"],
            "title": pr_match["title"],
            "labels": [{"name": name} for name in pr_match["labels"]],
            "author": {"login": pr_match["author"]},
        }
        followup_label = pr_followup_label_for(repo_name) if code_review else None
        number = pr["number"]
        entry = {"repo": upstream, "number": number, "url": pr_match["url"]}
        login = pr_match["author"].strip().casefold()
        is_bot = login in followup_bot_logins or login.endswith("[bot]") or pr_match["author_is_bot"]
        desired = {followup_label} if followup_label and login and not is_bot else set()
        if default_reviewer in reviewers:
            if released or (code_review and "review" in explicit):
                desired.add(review_label_for(repo_name))
            elif code_review and login:
                try:
                    if not bot_login:
                        bot_login = run_gh(["api", "user", "--jq", ".login"]).strip().casefold()
                        if not bot_login:
                            raise RuntimeError("Could not identify the GitHub bot account")
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    review_failures.append({**entry, "agent": default_reviewer, "error": str(error)})
                else:
                    if login != bot_login:
                        desired.add(review_label_for(repo_name))
        if code_review:
            for agent in comment_reviewers:
                try:
                    review_command, _ = comment_route(catalog, "review", agent, repo_name)
                    if dispatch_github_comment(upstream, number, review_command):
                        reviews_requested.append({**entry, "agent": agent, "command": review_command})
                except (OSError, RuntimeError, ValueError) as error:
                    review_failures.append({**entry, "agent": agent, "error": str(error)})
        if not desired:
            continue
        current_names = set(pr_match["labels"])
        missing = sorted(desired - current_names)
        if not missing:
            already_labeled.append(entry)
            continue
        try:
            run_gh([
                "pr", "edit", str(number), "--repo", upstream,
                "--add-label", ",".join(missing),
            ])
            verified = json.loads(run_gh([
                "pr", "view", str(number), "--repo", upstream, "--json", "labels",
            ]))
            verified_names = {
                item.get("name") for item in verified.get("labels", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            } if isinstance(verified, dict) else set()
            if not set(missing) <= verified_names:
                raise RuntimeError(f"PR label update was not verified for {upstream}#{number}")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            label_failures.append({**entry, "labels": missing, "error": str(error)})
            continue
        labeled.append({**entry, "added_labels": missing})
    return {
        "ticket_key": ticket_key,
        "labeled": labeled,
        "already_labeled": already_labeled,
        "label_failures": label_failures,
        "reviews_requested": reviews_requested,
        "review_failures": review_failures,
        "repository_errors": repository_errors,
    }


def dispatch_github_comment(upstream: str, number: int, command: str) -> bool:
    pages = json.loads(run_gh([
        "api", "--paginate", "--slurp", f"repos/{upstream}/issues/{number}/comments?per_page=100",
    ]))
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise RuntimeError(f"Could not verify existing review requests for {upstream}#{number}")
    if any(isinstance(comment, dict) and str(comment.get("body") or "").strip() == command
           for page in pages for comment in page):
        return False
    run_gh(["pr", "comment", str(number), "--repo", upstream, "--body", command])
    return True


def request_comment(
    control: dict,
    comment_id: str,
    command_pattern: re.Pattern,
    *,
    requirement: str = "the required authorization",
    legacy_approval: bool = False,
    single_line: bool = False,
) -> dict:
    matches = [item for item in comments(control) if str(item.get("id") or "") == comment_id]
    if len(matches) != 1:
        raise ValueError("Request comment not found or ambiguous")
    item = matches[0]
    body = comment_body(item)
    if is_own_comment(item):
        raise ValueError("Coordinator-authored comments cannot authorize actions")
    if not is_coordination_feedback(item):
        raise ValueError("Coordinator actions require a comment from a Jira user")
    first = coordinator_request_line(body)
    matches_legacy_approval = (
        legacy_approval
        and body.lstrip().casefold().startswith(COORDINATOR_ROLE_PREFIX.casefold())
        and LEGACY_SETUP_APPROVAL_RE.fullmatch(first)
    )
    if (single_line and len(body.strip().splitlines()) != 1) or (
        not command_pattern.fullmatch(first) and not matches_legacy_approval
    ):
        raise ValueError(f"User comment does not contain {requirement}")
    return item


def reset_control(request: dict, config: tuple[str, str, str], *, has_task: bool) -> dict:
    """Reset this control's coordination state and acknowledge the human request."""
    from planner_task_document_state import DOC_NAME, _memory_task

    key = request["control_key"]
    control = checked_control(key, config, require_parent=False, require_team=False, allow_pending_reset=True)
    comment_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9][0-9]*", comment_id):
        raise ValueError("A valid reset request comment ID is required")
    cutoff = completed_reset_id(comments(control, include_before_reset=True))
    if int(comment_id) <= cutoff:
        return {"status": "already_reset", "control_key": key}
    if pending_reset_request(comments(control)) != int(comment_id):
        raise ValueError("Reset requires the latest explicit /coord reset comment by a Jira user")

    if has_task:
        memory_call, cleanup = resolve_memory_tools()
        try:
            task, documents = _memory_task(memory_call, key)
            if task.get("status") in {"paused", "archived"} or task.get("paused_reason"):
                return {"status": "skipped", "control_key": key, "reason": "inactive_task"}
            identity = {"external_key": key, "source_type": "jira"}
            for document in documents:
                if document.get("name") not in {DOC_NAME, placement.NAME}:
                    continue
                if not document.get("id") or type(document.get("revision")) is not int:
                    raise RuntimeError("Bot Memory did not return a guarded document revision for reset")
                deleted = memory_call("task_document_delete", {
                    **identity, "name": document["name"],
                    "expected_id": document["id"], "expected_revision": document["revision"],
                })
                if not isinstance(deleted, dict) or not deleted.get("deleted"):
                    raise RuntimeError(f"Bot Memory did not confirm deletion of {document['name']}")

            metadata = dict.fromkeys(task.get("metadata") or {})
            metadata.update(
                parent_key=parent_key(control) or None, last_step="reset", next_step="await_plan",
                processed_comment_ids=[], prs=[], related_items=[],
            )
            saved = memory_call("task_update", {
                **identity, "status": "in_progress",
                "summary": "Coordinator reset. Waiting for /coord plan.",
                "metadata": metadata,
            })
            if not isinstance(saved, dict) or saved.get("external_key") != key:
                raise RuntimeError("Bot Memory did not confirm the Coordinator metadata reset")
        finally:
            cleanup()

    current_labels = labels(control)
    reset_labels = [label for label in current_labels if label not in STATES]
    if reset_labels != current_labels:
        set_labels(key, reset_labels)

    call_write("jira_add_comment", {
        "issue_key": key,
        "comment": (
            f"{RESET_HEADING}\n\nSaved Coordinator state cleared. Post /coord plan to start a fresh plan.\n\n"
            f"{RESET_RECEIPT} {comment_id}"
        ),
    })
    return {"status": "reset", "control_key": key, "request_comment_id": comment_id}


def step_settings(request: dict, config: tuple[str, str, str]) -> dict:
    """List or update the agents selected for this Jira control ticket."""
    control = checked_control(request["control_key"], config, require_parent=False)
    comment_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9]\d*", comment_id):
        raise ValueError("A valid request_comment_id is required")
    command = request_comment(
        control, comment_id, STEPS_RE, requirement="an explicit /coord steps request", single_line=True,
    )
    selection = STEPS_RE.fullmatch(coordinator_request_line(comment_body(command)))[1]
    catalog = bot_registry()
    options = step_options(catalog)
    team_ref = catalog["agents"]["rbac-project-coordinator"]["teams"][0]
    team = table_cell(catalog["teams"][team_ref]["name"])
    command_prefix = f"/coord steps team {team_ref}"
    changes = {}
    issue = None
    if selection:
        target = STEP_TEAM_RE.fullmatch(selection)
        if target is None:
            issue = f"Specify the Team key {team_ref} and a value for each step you want to change."
        elif target[1].casefold() != team_ref.casefold():
            issue = f"This control ticket stores settings for {team} ({team_ref})."
        else:
            try:
                changes = parse_step_changes(target[2], options)
            except ValueError as error:
                issue = str(error)
    settings, _ = effective_step_settings(control, options, changes=changes, request_id=int(comment_id))
    rows = ["| Step | Team | Current setting | Available settings | Trigger |",
            "| --- | --- | --- | --- | --- |"]
    for stage, available in options.items():
        value = settings[stage]
        agents = available.get(value, ())
        if stage.startswith("resolve-"):
            current = str(value or "")
            if stage == "resolve-comment-limit":
                available_text = "control epic child external total (1–50 per issue; 1–100 total)"
            else:
                available_text = ", ".join(available)
        else:
            current = value if stage == "triage-mode" else (
            f"{value} ({', '.join(agents)})" if agents else "Unavailable"
            )
            available_text = ", ".join(available) or "—"
        triggers = []
        if stage == "triage-mode" and value != "false":
            triggers.append("After a plan is published")
        for agent in agents:
            if stage == "verify":
                triggers.append("/review-bot verify on the PR")
            elif agent == DEFAULT_AGENTS["triage"]:
                triggers.append("/coord triage")
            elif agent == DEFAULT_AGENTS["review"]:
                triggers.extend(catalog["agents"][agent]["trigger"]["github"]["labels"])
            else:
                triggers.append(comment_route(catalog, stage, agent)[0])
        step_name = {
            "triage-mode": "Triage", "triage": "Triage agent",
            "resolve-answers": "Resolve answers",
            "resolve-after-triage": "Resolve after triage",
            "resolve-on-unblock": "Resolve on unblock",
            "resolve-on-comments": "Resolve on comments",
            "resolve-comment-limit": "Resolve comment limits",
        }.get(stage, stage.capitalize())
        rows.append(
            f"| {step_name} | {team} | {table_cell(current)} | "
            f"{table_cell(available_text)} | {table_cell(', '.join(triggers)) or '—'} |"
        )
    rows.extend(catalog_team_step_rows(catalog, team_ref))
    triage = "fullsend" if "fullsend" in options["triage"] else "built-in"
    next_steps = [
        "/coord steps",
        f"{command_prefix} triage only-unclear, triage-agent {triage}",
        f"{command_prefix} triage false",
    ]
    if options["review"]:
        review = "fullsend" if "fullsend" in options["review"] else next(iter(options["review"]))
        next_steps.append(f"{command_prefix} review {review}")
    if settings["verify"]:
        next_steps.append("Post /review-bot verify on the pull request to recheck existing findings.")
    body = (
        f"Settings are saved on {key_of(control)} for {team} ({team_ref}). "
        "The other Teams' rows show their available catalog agents and triggers.\n\n"
        + bounded_table(rows, "step settings")
    )
    if issue:
        body = f"{issue}\n\n{body}"
    result = comment_control({
        "control_key": key_of(control), "action_id": f"reply-{comment_id}", "comment_type": "Step settings",
        "body": body, "next_steps": next_steps,
    }, config, step_changes=changes)
    return {**result, "settings": settings, "available_settings": {key: list(values) for key, values in options.items()}}


def plan_was_applied(plan: dict, history: list[dict]) -> bool:
    if not plan.get("application_started"):
        return False
    return bool(applied_plan_hashes(history, plan["plan_digest"]))


def project_status(request: dict, config: tuple[str, str, str], *, continue_plan: bool = False) -> dict:
    """Post the current Jira placement, planning, and execution steps."""
    control = checked_control(request["control_key"], config)
    control_key = key_of(control)
    comment_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9]\d*", comment_id):
        raise ValueError("A valid request_comment_id is required")
    request_comment(
        control, comment_id, CONTINUE_PLAN_RE if continue_plan else STATUS_RE,
        requirement="an explicit /coord plan continue request" if continue_plan else "an explicit /coord status request",
        single_line=True,
    )
    action_id = f"reply-{comment_id}"
    history = comments(control)
    if any(is_own_comment(item) and f"Coordinator action: {action_id}" in comment_body(item).splitlines()
           for item in history):
        return {"control_key": control_key, "commented": False, "action_id": action_id}

    children, assessment = fresh_assessment(control, config)
    planned = assessment["planner_plan"]
    excluded = set(assessment["excluded_ticket_keys"])
    work = [child for child in children if key_of(child) not in excluded]
    placement_needed = []
    placement_enabled = placement.enabled()
    live_placement = {}
    if placement_enabled:
        pairs = placement.catalog_pairs(bot_registry(), load_project_repos(), config[1], control_key.split("-", 1)[0])
        live_placement = placement.assignments(work, config[1])
        split_keys = planned.get("split_recommendations", {}) if planned["current"] else {}
        placement_needed = sorted(placement.gaps(live_placement, pairs).keys() - split_keys.keys())

    deferred = set(planned.get("deferred_placement_keys", []))
    newly_placed = (deferred & live_placement.keys()) - set(placement_needed)
    by_key = {key_of(child): child for child in work if not is_complete(child) and key_of(child) not in deferred}
    questions = planned.get("questions", []) if planned["current"] else []
    epic_questions = open_epic_questions(planned) if planned["current"] else []
    needs_info = {key for key, child in by_key.items() if NEEDS_INFO_LABEL in labels(child)}
    needs_info.update(
        ticket_id for question in questions for ticket_id in question.get("ticket_ids", [])
        if ticket_id in by_key
    )
    latest_request = next((str(item["id"]) for item in reversed(history)
                           if item.get("id") and planner_focus(item) is not None), None)
    drafting = latest_request is not None and not any(planner_receipt(item) == latest_request for item in history)
    applied = plan_was_applied(planned, history)
    draft_done = planned["current"] and not drafting
    plan_pending = not draft_done or not applied
    triage_pending = bool(needs_info or questions)
    progress = []
    if continue_plan:
        if plan_pending or epic_questions or is_complete(control) or "dev-bot-coordinator:active" not in labels(control):
            progress.append("Implementation requires an active, approved plan with confirmed placement and resolved questions.")
        elif assessment["gaps"]:
            progress.extend(assessment["gaps"])
        else:
            snapshot = ticket_plan_digest(ticket_plan_snapshot(children, config[1], config[2], planner_plan=planned))
            started = []
            for ticket in assessment["ready"]:
                key = ticket["key"]
                repository = planned["assignments"][key]["repository"]
                try:
                    result = handoff({
                        "control_key": control_key,
                        "ticket_key": key,
                        "repos": [repository],
                        "approved_plan_snapshot_hash": snapshot,
                    }, config, continuing_plan=True)
                except (OSError, RuntimeError, ValueError) as error:
                    progress.append(f"{key} · {error}")
                else:
                    if result["triggered"]:
                        started.append(key)
            if started:
                progress.insert(0, "Sent to implementation · " + ", ".join(started))
                _, assessment = fresh_assessment(checked_control(control_key, config), config)
            elif not progress:
                progress.append("No additional implementation tickets are ready to start.")
            if assessment["waiting"]:
                progress.append("Waiting for prerequisites · " + ", ".join(sorted(assessment["waiting"])))
            for ticket in assessment["blocked_tickets"]:
                progress.append(f"{ticket['key']} · " + ", ".join(ticket["reasons"]))
    has_parked = bool(assessment.get("parked"))
    release_pending = is_complete(control) or (
        not has_parked
        and
        not plan_pending and bool(children) and all(is_complete(child) for child in work)
    )
    release_done = is_complete(control) and status_name(control).strip().casefold() != "release pending"
    if placement_needed and not (drafting or planned["current"]):
        next_step = "Confirm the missing Jira assignments, then post /coord placement status."
    elif has_parked:
        next_step = "Review the parked ticket reasons and use /coord resolve when their blockers or questions change."
    elif needs_info or epic_questions:
        next_step = "Review the open Planner questions, then post /coord plan after providing the needed details."
    elif drafting:
        next_step = "Wait for the Planner to publish the technical plan."
    elif plan_pending:
        next_step = (
            "Post /coord plan approve all to apply the current plan."
            if planned["current"] else "Post /coord plan to request a current technical plan."
        )
    elif release_pending and not is_complete(control):
        next_step = "Post /coord complete after verifying the Epic acceptance criteria."
    elif continue_plan:
        next_step = "Use /coord plan continue when a blocker clears or an implementation slot opens."
    else:
        next_step = "Use /coord status to refresh the project progress."
    body = project_status_table(
        assessment, placement_needed, plan_pending, sorted(needs_info), release_pending,
        placement_enabled=placement_enabled, draft_done=draft_done,
        triage_pending=triage_pending, release_done=release_done,
    )
    if planned.get("current"):
        body += f"\n\n**Plan revision:** v{planned.get('plan_version')}.{planned.get('minor_revision', 0)}"
    current_settings, _ = effective_step_settings(control, step_options(bot_registry()))
    body += (
        "\n\n**Coordinator settings**\n\n"
        f"Resolve answers: {current_settings['resolve-answers']}; "
        f"after triage: {current_settings['resolve-after-triage']}; "
        f"on unblock: {current_settings['resolve-on-unblock']}; "
        f"on comments: {current_settings['resolve-on-comments']}; "
        f"comment limits (control/Epic/child/external/total): {current_settings['resolve-comment-limit']}."
    )
    parking_entries = planned.get("parking", []) if planned["current"] else []
    if parking_entries:
        parked_rows = ["| Ticket | Parking reason | External blocker status |", "| --- | --- | --- |"]
        for entry in parking_entries:
            if not isinstance(entry, dict):
                continue
            ticket_key = str(entry.get("ticket_id") or "")
            reasons = entry.get("reasons") if isinstance(entry.get("reasons"), list) else []
            rendered = []
            blocker_statuses = []
            for reason in reasons:
                if not isinstance(reason, dict):
                    continue
                kind = reason.get("type")
                if kind == "external_dependency":
                    blocker_key = str(reason.get("blocker_key") or "")
                    current_status = "unknown"
                    if ISSUE_KEY_RE.fullmatch(blocker_key):
                        live = jira_call("jira_get_issue", {
                            "issue_key": blocker_key, "fields": "status", "comment_limit": 0,
                        })
                        if isinstance(live, dict) and not live.get("isError") and live.get("success") is not False:
                            current_status = status_name(live) or "unknown"
                    blocker_statuses.append(f"{blocker_key}: {current_status}")
                    rendered.append(f"blocked by {blocker_key}")
                else:
                    rendered.append(_parking_reason_text([reason]))
            parked_rows.append(
                f"| {table_cell(ticket_key)} | {table_cell('; '.join(rendered) or 'requires clarification')} | "
                f"{table_cell('; '.join(blocker_statuses) or '—')} |"
            )
        body += "\n\n**Parked tickets and reasons**\n\n" + bounded_table(parked_rows, "parked tickets")
    if progress:
        body += "\n\n**Implementation continuation**\n\n" + "\n".join(f"- {line}" for line in progress)
    return comment_control({
        "control_key": control_key,
        "action_id": action_id,
        "comment_type": "Project status",
        "body": body,
        "next_steps": [next_step] + (
            ["Use /coord plan to include the newly placed tickets."]
            if newly_placed else ["Assign the remaining tickets in Jira, then use /coord plan to include them."]
            if placement_needed and (drafting or planned["current"]) else []
        ),
    }, config)


def list_control(request: dict, config: tuple[str, str, str]) -> dict:
    """Post a fresh ticket or agent table for a human request."""
    control = checked_control(request["control_key"], config, require_parent=False)
    comment_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9]\d*", comment_id):
        raise ValueError("A valid request_comment_id is required")
    command = request_comment(
        control, comment_id, LIST_RE, requirement="an explicit /coord tickets or /coord agents request",
        single_line=True,
    )
    selected = LIST_RE.fullmatch(coordinator_request_line(comment_body(command)))[1].lower()
    if selected == "agents":
        content = {"include_agent_catalog": True}
        next_step = "Use the agent options in the published plan to see which agents can work on this Epic."
    else:
        parent = parent_key(control)
        if not ISSUE_KEY_RE.fullmatch(parent):
            raise ValueError("Control ticket needs a valid parent issue to list tickets")
        siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
        children = implementation_children(siblings, control, config[1], config[0])
        content = {"body": ticket_table(children)}
        next_step = "Use /coord triage all to check the tickets for missing details and unclear acceptance criteria."
    return comment_control({
        "control_key": key_of(control),
        "action_id": f"list-{selected}-{comment_id}",
        "comment_type": "Epic tickets" if selected == "tickets" else "Agent catalog",
        **content,
        "next_steps": [next_step],
    }, config)


def resolve_collect(request: dict, config: tuple[str, str, str]) -> dict:
    """Collect bounded comments and pinned planning context for one resolve run."""
    control = checked_resolver_control(request["control_key"], config)
    return _resolver_manifest_from_preflight(request, control, config)


RESOLVE_ACTION_TYPES = {
    "answer", "unpark", "park", "close", "create", "refine", "add_dependency",
    "remove_dependency", "reroute", "escalate",
}


def _resolver_action_validation(manifest: dict, resolution: dict) -> tuple[list[dict], list[str]]:
    errors = validate_resolver_classifications(manifest, resolution)
    if any(error.startswith("unknown comment IDs:") for error in errors):
        return [], errors
    if any("was classified more than once" in error or "invalid classification" in error for error in errors):
        return [], errors
    actions = resolution.get("actions") if isinstance(resolution, dict) else None
    if not isinstance(actions, list):
        return [], errors + ["actions must be a list"]
    manifest_comments = {
        (str(item.get("ticket")), str(item.get("comment_id"))): item
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    known_ids = {str(item.get("comment_id")) for item in manifest.get("comments", []) if isinstance(item, dict)}
    references = {
        str(action_id)
        for item in resolution.get("comments", []) if isinstance(item, dict)
        for action_id in item.get("actions", []) if isinstance(action_id, str)
    }
    valid = []
    action_ids = set()
    for action in actions:
        if not isinstance(action, dict):
            errors.append("each action must be a mapping")
            continue
        action_id = str(action.get("id") or "")
        if not re.fullmatch(r"A-[1-9][0-9]*", action_id) or action_id in action_ids:
            errors.append(f"action ID is invalid or duplicated: {action_id or '(empty)'}")
            continue
        action_ids.add(action_id)
        if action.get("type") not in RESOLVE_ACTION_TYPES:
            errors.append(f"{action_id} has an unsupported action type")
            continue
        if action_id not in references:
            errors.append(f"{action_id} is not referenced by a classified comment")
            continue
        citations = action.get("citations")
        if not isinstance(citations, list) or not citations:
            errors.append(f"{action_id} has no verified comment citation and needs human review")
            continue
        verified_citations = []
        for citation in citations:
            if not isinstance(citation, dict):
                continue
            if citation.get("type") == "comment":
                source = manifest_comments.get((str(citation.get("ticket")), str(citation.get("comment_id"))))
                quote = " ".join(str(citation.get("quote") or "").split())
                body = " ".join(str(source.get("body") or "").split()) if source else ""
                if (
                    source and str(citation.get("comment_id")) in known_ids and quote
                    and len(quote) <= 200 and quote in body
                    and str(citation.get("author") or source.get("author")) == str(source.get("author"))
                ):
                    verified_citations.append(citation)
            elif citation.get("type") == "jira":
                if _resolver_citation_is_verified(citation, manifest):
                    verified_citations.append(citation)
            elif citation.get("type") in {"path", "pr", "doc"}:
                if _resolver_citation_is_verified(citation, manifest):
                    verified_citations.append(citation)
            else:
                continue
        if not verified_citations:
            errors.append(f"{action_id} has no valid citation; it will be held for human review")
            continue
        if action.get("kind") not in {None, "factual", "decision"}:
            errors.append(f"{action_id} has an invalid action kind")
            continue
        if action.get("type") in {"add_dependency", "remove_dependency"}:
            ticket_key = str(action.get("ticket") or "")
            blocker_key = str(action.get("blocker") or "")
            snapshot_keys = {
                str(item.get("key")) for item in manifest.get("ticket_snapshots", [])
                if isinstance(item, dict) and item.get("key")
            }
            if (
                not ISSUE_KEY_RE.fullmatch(ticket_key) or not ISSUE_KEY_RE.fullmatch(blocker_key)
                or ticket_key == blocker_key or ticket_key not in snapshot_keys or blocker_key not in snapshot_keys
            ):
                errors.append(f"{action_id} dependency edits must name two distinct planned Jira tickets")
                continue
        if action.get("type") == "close":
            close_reason = action.get("close_reason")
            if close_reason not in {"already_done", "duplicate", "obsolete"}:
                errors.append(f"{action_id} has an invalid close reason")
                continue
            if (close_reason == "already_done" and action.get("resolution", "Done") != "Done") or (
                close_reason == "duplicate" and action.get("resolution", "Duplicate") != "Duplicate"
            ) or (close_reason == "obsolete" and action.get("resolution", "Done") != "Done"):
                errors.append(f"{action_id} close reason and resolution do not match")
                continue
            if close_reason == "duplicate":
                duplicate_key = str(action.get("duplicate_of") or "")
                snapshot_keys = {
                    str(item.get("key")) for item in manifest.get("ticket_snapshots", [])
                    if isinstance(item, dict) and item.get("key")
                }
                if not ISSUE_KEY_RE.fullmatch(duplicate_key) or duplicate_key not in snapshot_keys:
                    errors.append(f"{action_id} duplicate closure must identify another ticket in the plan")
                    continue
        if action.get("type") == "answer":
            open_questions = {
                str(item.get("id")): item for item in manifest.get("open_questions", [])
                if isinstance(item, dict) and item.get("id")
            }
            if action.get("question") not in open_questions:
                errors.append(f"{action_id} must answer a currently open question")
                continue
            if not str(action.get("summary") or action.get("decision") or action.get("proposal") or "").strip():
                errors.append(f"{action_id} needs a concise answer summary")
                continue
        if action.get("type") == "answer" and action.get("kind") == "factual" and (
            action.get("confidence") != "high" or not any(item.get("type") == "comment" for item in verified_citations)
        ):
            action = {**action, "kind": "decision"}
        action_type = action.get("type")
        direct_close = action_type == "close" and action.get("close_reason") in {"already_done", "duplicate"}
        answer_question = next((
            item for item in manifest.get("open_questions", [])
            if isinstance(item, dict) and item.get("id") == action.get("question")
        ), {}) if action_type == "answer" else {}
        track = "direct" if (
            action_type == "answer" and answer_question.get("scope", "epic") == "tickets"
        ) or action_type in {"park", "unpark", "add_dependency", "remove_dependency"} or direct_close else "planner"
        valid.append({**action, "application_track": track, "citations": verified_citations})
    return valid, errors


def _resolver_comment_audit(
    manifest: dict, resolution: dict, public_action_ids: dict[str, str] | None = None,
) -> list[dict]:
    """Persist the exact classification and source identity for every intake comment."""
    comments = {
        str(item.get("comment_id")): item
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    classified = {
        str(item.get("comment_id")): item
        for item in resolution.get("comments", []) if isinstance(item, dict)
    }
    if set(comments) != set(classified):
        raise ValueError("Resolver classifications must cover every collected comment exactly once")
    audit = []
    for comment_id, source in comments.items():
        result = classified[comment_id]
        if str(result.get("ticket") or "") != str(source.get("ticket") or ""):
            raise ValueError(f"Resolver classification for comment {comment_id} names the wrong ticket")
        action_ids = result.get("actions") if isinstance(result.get("actions"), list) else []
        audit.append({
            "ticket": str(source.get("ticket") or ""),
            "comment_id": comment_id,
            "author": str(source.get("author") or "unknown")[:200],
            "author_id": str(source.get("author_id") or "")[:200],
            "author_class": str(source.get("author_class") or "other_bot"),
            "created": str(source.get("created") or ""),
            "classification": str(result.get("classification") or ""),
            "note": str(result.get("note") or "")[:500],
            "action_ids": sorted({str(item) for item in action_ids if isinstance(item, str)}),
            "recommendation_ids": sorted({
                public_action_ids[item] for item in action_ids
                if isinstance(item, str) and item in (public_action_ids or {})
            }),
            "question_ids": sorted({str(item) for item in source.get("question_ids", []) if isinstance(item, str)}),
            "jira_keys": sorted({str(item) for item in source.get("jira_keys", []) if isinstance(item, str)}),
        })
    return audit


def validate_resolver_triage_verdicts(manifest: dict, resolution: dict) -> tuple[list[dict], list[str]]:
    """Keep built-in receipts intact and accept only quoted Fullsend verdicts."""
    errors: list[str] = []
    result = [
        item for item in manifest.get("triage_verdicts", [])
        if isinstance(item, dict) and item.get("source") == "builtin"
    ]
    comments = {
        (str(item.get("ticket")), str(item.get("comment_id"))): item
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    known_keys = {
        str(item.get("id")) for item in (manifest.get("plan") or {}).get("tickets", [])
        if isinstance(item, dict) and item.get("id")
    } if isinstance(manifest.get("plan"), dict) else set()
    raw = resolution.get("triage_verdicts", []) if isinstance(resolution, dict) else []
    if not isinstance(raw, list):
        return result, ["triage_verdicts must be a list"]
    seen = {(str(item.get("key")), item.get("source")) for item in result}
    for item in raw:
        if not isinstance(item, dict):
            errors.append("a triage verdict is not a mapping")
            continue
        key = str(item.get("key") or item.get("ticket") or "")
        verdict = item.get("verdict")
        source_kind = item.get("source")
        reason = str(item.get("reason") or "").strip()
        evidence = str(item.get("evidence") or "").strip()
        citation = item.get("citation")
        if key not in known_keys or verdict not in {"ready", "clarify", "split", "close"} or not reason:
            errors.append(f"triage verdict for {key or '(unknown)'} has invalid ticket, outcome, or reason")
            continue
        if verdict == "close" and reason not in {"already_done", "duplicate", "obsolete"}:
            errors.append(f"close triage verdict for {key} needs an allowed close reason")
            continue
        if source_kind == "builtin":
            if any(
                prior.get("key") == key and prior.get("verdict") == verdict
                and prior.get("reason") == reason for prior in result
            ):
                continue
            errors.append(f"built-in triage verdict for {key} does not match its recorded receipt")
            continue
        if source_kind != "fullsend" or item.get("extracted") is not True or not isinstance(citation, dict):
            errors.append(f"triage verdict for {key} has an unsupported source or extraction marker")
            continue
        cited_ticket = str(citation.get("ticket") or key)
        comment_id = str(citation.get("comment_id") or "")
        source = comments.get((cited_ticket, comment_id))
        quote = " ".join(str(citation.get("quote") or "").split())
        body = " ".join(str(source.get("body") or "").split()) if source else ""
        if (
            cited_ticket != key or not source or source.get("author_class") != "triage"
            or not comment_id.isdigit() or not quote or len(quote) > 200 or quote not in body
        ):
            errors.append(f"Fullsend triage verdict for {key} has no verified quoted Fullsend comment")
            continue
        if (key, source_kind) in seen:
            errors.append(f"duplicate Fullsend triage verdict for {key}")
            continue
        result.append({
            "key": key, "verdict": verdict, "reason": reason[:300],
            "evidence": evidence[:500], "source": "fullsend", "extracted": True,
            "citation": {"ticket": cited_ticket, "comment_id": comment_id, "quote": quote},
        })
        seen.add((key, source_kind))
    return result, errors


def resolve_publish(request: dict, config: tuple[str, str, str]) -> dict:
    """Validate and publish one Resolver result, advancing its comment watermark."""
    control = checked_resolver_control(request["control_key"], config)
    control_key = key_of(control)
    manifest = request.get("manifest")
    resolution = request.get("resolution")
    if not isinstance(manifest, dict) or not isinstance(resolution, dict):
        raise ValueError("resolve-publish requires the collected manifest and resolution mapping")
    expected_control = manifest.get("control_key")
    if expected_control != control_key or manifest.get("request_comment_id") != str(request.get("request_comment_id") or ""):
        raise ValueError("Resolver manifest does not match this control ticket and request")
    supplied_hash = str(manifest.get("manifest_sha256") or "")
    unhashed = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    actual_hash = hashlib.sha256(json.dumps(
        unhashed, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{64}", supplied_hash) or supplied_hash != actual_hash:
        raise ValueError("Resolver manifest hash is invalid; recollect comments")

    class_errors = validate_resolver_classifications(manifest, resolution)
    allow_unclassified = request.get("allow_unclassified") is True
    if class_errors and not allow_unclassified:
        return {"status": "retry_required", "errors": class_errors[:30], "manifest_sha256": supplied_hash}
    if any(
        error.startswith("unknown comment IDs:") or "classified more than once" in error
        or "names the wrong ticket" in error or "unknown actions" in error
        for error in class_errors
    ):
        return {"status": "needs_human_review", "errors": class_errors[:30], "manifest_sha256": supplied_hash}
    if allow_unclassified:
        classified_ids = {
            str(item.get("comment_id")) for item in resolution.get("comments", []) if isinstance(item, dict)
        }
        resolution = dict(resolution)
        resolution["comments"] = list(resolution.get("comments", [])) + [
            {"comment_id": str(item.get("comment_id")), "ticket": item.get("ticket"),
             "classification": "informational", "actions": [],
             "note": "Unclassified after one validation retry; needs human review."}
            for item in manifest.get("comments", [])
            if str(item.get("comment_id")) not in classified_ids
        ]
    actions, action_errors = _resolver_action_validation(manifest, resolution)
    triage_verdicts, triage_errors = validate_resolver_triage_verdicts(manifest, resolution)
    action_errors.extend(triage_errors)
    if any("duplicated" in error or "invalid classification" in error for error in action_errors):
        return {"status": "needs_human_review", "errors": action_errors[:30], "manifest_sha256": supplied_hash}
    comments_in = manifest.get("comments", [])
    if not isinstance(comments_in, list):
        raise ValueError("Resolver manifest comments must be a list")
    manifest_comments = {
        (str(item.get("ticket")), str(item.get("comment_id"))): item
        for item in comments_in if isinstance(item, dict)
    }
    start = datetime.fromisoformat(str(manifest["run_started"]).replace("Z", "+00:00"))
    source_lines = []
    stats = manifest.get("ticket_stats") if isinstance(manifest.get("ticket_stats"), dict) else {}
    source_lines.append(
        f"Scanned {manifest.get('total_selected', 0)} new comments; "
        f"{manifest.get('total_skipped', 0)} were skipped by limits."
    )
    author_counts = {}
    ticket_author_counts = {}
    for item in manifest.get("comments", []):
        if isinstance(item, dict):
            author_class_name = str(item.get("author_class") or "other_bot")
            author_counts[author_class_name] = author_counts.get(author_class_name, 0) + 1
            ticket_counts = ticket_author_counts.setdefault(str(item.get("ticket") or ""), {})
            ticket_counts[author_class_name] = ticket_counts.get(author_class_name, 0) + 1
    source_lines.append(
        "By author: " + ", ".join(
            f"{name} {count}" for name, count in sorted(author_counts.items())
        ) if author_counts else "By author: none"
    )
    for ticket_key, counts in sorted(stats.items()):
        if not isinstance(counts, dict):
            continue
        author_summary = ticket_author_counts.get(ticket_key, {})
        authors = ", ".join(f"{name} {count}" for name, count in sorted(author_summary.items())) or "none"
        source_lines.append(
            f"- {ticket_key}: {counts.get('new', 0)} new, latest {counts.get('selected', 0)} processed, "
            f"{counts.get('skipped', 0)} skipped; authors: {authors}."
        )
    not_processed = [
        ticket_key for ticket_key, counts in sorted(stats.items())
        if isinstance(counts, dict) and counts.get("new", 0) and not counts.get("selected", 0)
    ]
    if not_processed:
        source_lines.append("Tickets not processed: " + ", ".join(not_processed) + ".")
    auto_factual = manifest.get("resolve_settings", {}).get("resolve-answers", "auto-factual") == "auto-factual"
    public_actions = {}
    for index, action in enumerate(actions, start=1):
        recorded_automatically = (
            auto_factual and action.get("type") == "answer"
            and action.get("kind") == "factual" and action.get("confidence") == "high"
            and action.get("application_track") == "direct"
        )
        public_actions[f"R-{index}"] = {
            **action,
            "model_action_id": action["id"],
            "status": "accepted" if recorded_automatically else "proposed",
            **({"answer_record": {
                "question_id": action.get("question"),
                "scope": next((
                    item.get("scope", "epic") for item in manifest.get("open_questions", [])
                    if isinstance(item, dict) and item.get("id") == action.get("question")
                ), "epic"),
                "ticket_ids": next((
                    item.get("ticket_ids", []) for item in manifest.get("open_questions", [])
                    if isinstance(item, dict) and item.get("id") == action.get("question")
                ), []),
                "answer": str(action.get("summary") or action.get("decision") or action.get("proposal") or "").strip()[:500],
                "comment_id": str(next((
                    citation.get("comment_id") for citation in action.get("citations", [])
                    if citation.get("type") == "comment"
                ), "")),
                "ticket": next((
                    citation.get("ticket") for citation in action.get("citations", [])
                    if citation.get("type") == "comment"
                ), None),
                "source_author": next((
                    manifest_comments.get((str(citation.get("ticket")), str(citation.get("comment_id"))), {}).get("author")
                    for citation in action.get("citations", []) if citation.get("type") == "comment"
                ), "unknown"),
                "source": "human_comment" if next((
                    manifest_comments.get((str(citation.get("ticket")), str(citation.get("comment_id"))), {}).get("author_class")
                    for citation in action.get("citations", []) if citation.get("type") == "comment"
                ), None) == "human" else "bot",
            }} if action.get("type") == "answer" else {}),
            **({
                "accepted_by": "Coordinator (auto-factual)",
                "accepted_at": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
            } if recorded_automatically else {}),
        }
    public_id_by_model_id = {
        action["model_action_id"]: public_id for public_id, action in public_actions.items()
    }
    comment_audit = _resolver_comment_audit(manifest, resolution, public_id_by_model_id)
    by_comment_action = {
        str(item.get("comment_id")): item.get("actions", [])
        for item in resolution.get("comments", []) if isinstance(item, dict)
    }
    resolver_state = __import__("resolver_state")
    state_data = resolver_state.read(control_key)
    plan_before_publish = _read_coordinator_plan_state(control)
    previously_parked = (
        plan_parked_ticket_ids(plan_before_publish.get("plan", {}))
        if isinstance(plan_before_publish, dict) else set()
    )
    runs = dict(state_data.get("runs") or {})
    run = runs.get(supplied_hash, {})
    if run.get("status") == "prepared":
        watermark_range = run.get("watermark_range")
        request_comment_id = str(run.get("request_comment_id") or "")
        if isinstance(watermark_range, dict) and is_resolver_request_id(request_comment_id):
            try:
                boundary = datetime.fromisoformat(str(watermark_range.get("to") or "").replace("Z", "+00:00"))
                boundary_ids = [
                    str(item) for item in watermark_range.get("boundary_comment_ids", [])
                    if isinstance(item, str) and item.isdigit()
                ]
                watermark_marker = resolver_watermark_line(boundary, boundary_ids)
            except (TypeError, ValueError):
                watermark_marker = ""
            marker = f"Resolver run: {request_comment_id} {supplied_hash}"
            if watermark_marker:
                recent_control = get_resolver_issue(
                    control_key, fields="comment", comment_limit=RESOLVE_COMMENT_LIMIT,
                )
                recovered = next((
                    item for item in reversed(resolve_issue_comments(recent_control))
                    if marker in comment_body(item).splitlines()
                    and verified_resolver_receipt(recent_control, str(item.get("id") or ""), watermark_marker, marker)
                ), None)
            else:
                recovered = None
        else:
            recovered = None
        if recovered is None:
            return {
                "status": "publication_needs_review", "control_key": control_key,
                "manifest_sha256": supplied_hash,
                "reason": "A prior write has no verified Jira comment receipt; inspect the recent Resolver comment before retrying.",
            }
        run = {**run, "status": "published", "published_comment_id": str(recovered.get("id"))}
        runs[supplied_hash] = run
        resolver_state.write(
            control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
            {"control_key": control_key, "runs": runs},
        )
    if run.get("status") == "published":
        pending_direct_ids = [
            action_id for action_id, action in (run.get("actions") or {}).items()
            if isinstance(action, dict) and action.get("status") == "accepted"
            and action.get("application_track") == "direct"
            and action.get("type") in {
                "answer", "park", "unpark", "add_dependency", "remove_dependency", "close",
            }
            and action.get("application_status") != "applied"
        ]
        application_warning = None
        if pending_direct_ids:
            retried_actions = dict(run.get("actions") or {})
            warnings = []
            for apply_action, prefix_args in (
                (apply_direct_resolver_answers, (supplied_hash, run)),
                (apply_direct_resolver_parking, (run,)),
                (apply_direct_resolver_dependencies, (run,)),
                (apply_direct_resolver_closures, (run,)),
            ):
                retried_actions, warning = apply_action(
                    control, *prefix_args, retried_actions, pending_direct_ids, config,
                )
                if warning:
                    warnings.append(warning)
            application_warning = "; ".join(dict.fromkeys(warnings)) or None
            if retried_actions != run.get("actions"):
                runs[supplied_hash] = {**run, "actions": retried_actions}
                resolver_state.write(
                    control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
                    {"control_key": control_key, "runs": runs},
                )
        after_plan_state = _read_coordinator_plan_state(control)
        currently_parked = (
            plan_parked_ticket_ids(after_plan_state.get("plan", {}))
            if isinstance(after_plan_state, dict) else previously_parked
        )
        handoff_result = (
            _handoff_newly_unparked(
                control, config,
                unpark_handoff_candidates(previously_parked, currently_parked, run),
            )
            if run.get("plan_applied") else {"handed_off": [], "failures": [], "skipped": []}
        )
        return {
            "status": "already_published", "control_key": control_key,
            "comment_id": run.get("published_comment_id"), "manifest_sha256": supplied_hash,
            "application_warning": application_warning, "handoff_result": handoff_result,
        }
    selected_comments = comments_in
    if manifest.get("total_cap_hit") and selected_comments:
        latest_selected = max(
            selected_comments,
            key=lambda item: (str(item.get("created") or ""), int(str(item.get("comment_id") or "0"))),
        )
        boundary = datetime.fromisoformat(str(latest_selected["created"]).replace("Z", "+00:00"))
        boundary_ids = [
            str(item["comment_id"]) for item in selected_comments
            if item.get("created") == latest_selected.get("created")
        ]
    else:
        boundary = start
        boundary_ids = []
    watermark_marker = resolver_watermark_line(boundary, boundary_ids)
    stored_run = {
        **run,
        "status": "prepared",
        "request_comment_id": str(manifest["request_comment_id"]),
        "plan_version": (manifest.get("plan") or {}).get("plan_version"),
        "plan_applied": manifest.get("plan_application_already_applied") is True,
        "parked_ticket_ids_at_publish": sorted(previously_parked),
        "actions": public_actions,
        "comment_audit": comment_audit,
        "triage_verdicts": triage_verdicts,
        "unanswered_questions": list(resolution.get("unanswered_questions") or []),
        "created_at": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "watermark_range": {
            "from": str(manifest.get("watermark") or ""),
            "to": boundary.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "boundary_comment_ids": sorted(boundary_ids, key=int),
        },
    }
    runs[supplied_hash] = stored_run
    runs = dict(sorted(runs.items(), key=lambda item: str(item[1].get("created_at", ""))))
    resolver_state.write(
        control_key, str(manifest["parent_key"]),
        str(value(control, "summary") or control_key),
        {"control_key": control_key, "runs": runs},
    )
    lines = ["RESOLVER: Coordinator update - Comment resolution", "", "**Comment intake**", *source_lines]
    triage_batch = manifest.get("triage_completion")
    if isinstance(triage_batch, dict) and isinstance(triage_batch.get("items"), list):
        items = [item for item in triage_batch["items"] if isinstance(item, dict)]
        done_count = sum(item.get("status") == "done" for item in items)
        timed_out_count = sum(item.get("status") == "timed_out" for item in items)
        lines.extend([
            "", "**Fullsend triage completion**",
            f"Batch {triage_batch.get('batch_id')}: {done_count} done, {timed_out_count} timed out.",
        ])
        no_result = [item for item in items if item.get("status") == "timed_out"]
        if no_result:
            lines.append("No Fullsend triage result: " + ", ".join(str(item.get("ticket")) for item in no_result))
    if triage_verdicts:
        lines.extend(["", "**Triage verdicts**"])
        for verdict in triage_verdicts:
            citation = verdict.get("citation") if isinstance(verdict.get("citation"), dict) else {}
            source_text = (
                f"Fullsend comment {citation.get('comment_id')}"
                if verdict.get("source") == "fullsend"
                else f"Coordinator receipt comment {citation.get('comment_id')}"
            )
            lines.append(
                f"- {verdict.get('key')}: {verdict.get('verdict')} · {verdict.get('reason')} · "
                f"{verdict.get('evidence') or citation.get('quote') or 'No additional evidence'} ({source_text})"
            )
    source_read_errors = manifest.get("read_errors") if isinstance(manifest.get("read_errors"), list) else []
    evidence_warnings = (
        manifest.get("source_context_warnings")
        if isinstance(manifest.get("source_context_warnings"), list) else []
    )
    if source_read_errors or evidence_warnings:
        lines.extend(["", "**Sources that could not be read**"])
        lines.extend(
            f"- {item['ticket']}: {item['error']}" for item in source_read_errors
            if isinstance(item, dict) and item.get("ticket") and item.get("error")
        )
        lines.extend(f"- {str(item)[:300]}" for item in evidence_warnings if isinstance(item, str))
    automatic_actions = [
        (public_id, action) for public_id, action in public_actions.items()
        if action.get("status") == "accepted"
    ]
    lines.extend(["", "**Recorded automatically**"])
    if automatic_actions:
        for public_id, action in automatic_actions:
            citation = next((item for item in action.get("citations", []) if item.get("type") == "comment"), {})
            lines.append(
                f"- {public_id} · {action['type']} · {action.get('ticket', 'unspecified ticket')} · "
                f"source {citation.get('ticket', '?')} comment {citation.get('comment_id', '?')}: "
                f"{str(action.get('summary') or action.get('decision') or action.get('proposal') or 'Verified factual answer').replace(chr(10), ' ')[:300]}"
            )
    else:
        lines.append("None.")
    pending_actions = [
        (public_id, action) for public_id, action in public_actions.items()
        if action.get("status") == "proposed"
    ]
    for heading, track in (("**Direct changes**", "direct"), ("**For the Planner**", "planner")):
        track_actions = [item for item in pending_actions if item[1].get("application_track") == track]
        lines.extend(["", heading])
        if track_actions:
            for public_id, action in track_actions:
                citation = next((item for item in action.get("citations", []) if item.get("type") == "comment"), {})
                lines.append(
                    f"- {public_id} · {action['type']} · {action.get('ticket', 'unspecified ticket')} · "
                    f"source {citation.get('ticket', '?')} comment {citation.get('comment_id', '?')}: "
                    f"{str(action.get('proposal') or action.get('summary') or 'Review proposed action').replace(chr(10), ' ')[:300]}"
                )
        else:
            lines.append("None.")

    escalations = [
        (public_id, action) for public_id, action in public_actions.items()
        if action.get("type") == "escalate"
    ]
    lines.extend(["", "**New questions (proposed escalations)**"])
    if escalations:
        for public_id, action in escalations:
            citation = next((item for item in action.get("citations", []) if item.get("type") == "comment"), {})
            lines.append(
                f"- {public_id} · {action.get('ticket', 'project scope')} · "
                f"source {citation.get('ticket', '?')} comment {citation.get('comment_id', '?')}: "
                f"{str(action.get('proposal') or action.get('summary') or 'Blocking question needs human review').replace(chr(10), ' ')[:300]}"
            )
    else:
        lines.append("None.")

    open_questions = [
        item for item in manifest.get("open_questions", []) if isinstance(item, dict)
    ]
    unanswered_ids = {
        str(item) for item in resolution.get("unanswered_questions", [])
        if isinstance(item, str)
    }
    if unanswered_ids:
        lines.extend(["", "**Questions still unanswered**"])
        for question in open_questions:
            question_id = str(question.get("id") or "")
            if question_id in unanswered_ids:
                ticket_scope = ", ".join(question.get("ticket_ids", [])) if isinstance(question.get("ticket_ids"), list) else ""
                lines.append(
                    f"- {question_id} · {question.get('scope', 'epic')}"
                    f"{f' · {ticket_scope}' if ticket_scope else ''}: "
                    f"{str(question.get('question') or '')[:300]}"
                )

    parked_assessments = {
        str(item.get("key") or item.get("ticket_id") or ""): item
        for item in resolution.get("parked", []) if isinstance(item, dict)
    } if isinstance(resolution.get("parked", []), list) else {}
    current_parked = [
        item for item in manifest.get("parked_tickets", []) if isinstance(item, dict)
    ]
    lines.extend(["", "**Parked tickets**"])
    if current_parked:
        for item in current_parked:
            ticket_key = str(item.get("ticket_id") or item.get("key") or "")
            reasons = item.get("reasons") if isinstance(item.get("reasons"), list) else []
            assessment = parked_assessments.get(ticket_key, {})
            resolved = assessment.get("reasons_resolved", []) if isinstance(assessment, dict) else []
            remaining = assessment.get("reasons_remaining", []) if isinstance(assessment, dict) else []
            if not isinstance(resolved, list):
                resolved = []
            if not isinstance(remaining, list):
                remaining = reasons
            lines.append(
                f"- {ticket_key}: Resolver assessment — resolved: {_parking_reason_text(resolved) if resolved else 'none'}; "
                f"remaining: {_parking_reason_text(remaining) if remaining else 'none'}; "
                f"proposal: {assessment.get('proposal', 'keep') if isinstance(assessment, dict) else 'keep'}."
            )
    else:
        lines.append("None.")
    lines.extend(["", "**Comments needing human review**"])
    classified = {str(item.get("comment_id")): item for item in resolution.get("comments", []) if isinstance(item, dict)}
    informational = [
        (item, classified.get(str(item.get("comment_id")), {}))
        for item in comments_in
        if classified.get(str(item.get("comment_id")), {}).get("classification") in {"informational", "noise"}
    ]
    lines.extend([
        "",
        f"**Informational and noise comments** ({len(informational)})",
    ])
    if informational:
        for source, result in informational[:30]:
            lines.append(
                f"- {source['ticket']} comment {source['comment_id']} ({result.get('classification')}): "
                f"{str(result.get('note') or 'No action proposed').replace(chr(10), ' ')[:180]}"
            )
        if len(informational) > 30:
            lines.append(f"- {len(informational) - 30} more omitted.")
    else:
        lines.append("None.")
    needs_review = []
    for item in comments_in:
        result = classified.get(str(item.get("comment_id")), {})
        if result.get("note", "").startswith("Unclassified") or result.get("classification") == "actionable" and not by_comment_action.get(str(item.get("comment_id"))):
            needs_review.append(item)
    if needs_review:
        lines.extend(f"- {item['ticket']} comment {item['comment_id']} by {item['author']}: needs human review" for item in needs_review)
    else:
        lines.append("None.")
    if action_errors:
        lines.extend(["", "**Dropped or downgraded proposals**"])
        lines.extend(f"- {error}" for error in action_errors[:20])

    if public_actions:
        lines.extend(["", "Reply `/coord accept all` or `/coord accept R-1,R-2` to apply selected proposals."])
    lines.append("Reply `/coord reject R-1 <reason>` to reject a proposal.")
    marker = f"Resolver run: {manifest['request_comment_id']} {supplied_hash}"
    body = "\n".join(lines) + f"\n\n{watermark_marker}\n{marker}"
    result = call_write("jira_add_comment", {"issue_key": control_key, "comment": body})
    comment_id = str(result.get("id") or "")
    if not comment_id.isdigit():
        raise RuntimeError("Jira did not confirm the Resolver publication comment ID")
    verified_control = get_resolver_issue(
        control_key, fields="comment", comment_limit=RESOLVE_COMMENT_LIMIT,
    )
    if not verified_resolver_receipt(verified_control, comment_id, watermark_marker, marker):
        raise RuntimeError("Resolver publication comment was not verified from Jira; watermark was not advanced")
    stored_run.update({"status": "published", "published_comment_id": comment_id})
    runs[supplied_hash] = stored_run
    resolver_state.write(
        control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
        {"control_key": control_key, "runs": runs},
    )
    direct_answer_ids = [
        action_id for action_id, action in public_actions.items()
        if action.get("status") == "accepted" and action.get("application_track") == "direct"
        and action.get("type") == "answer"
    ]
    application_warning = None
    handoff_result = {"handed_off": [], "failures": [], "skipped": []}
    if direct_answer_ids:
        applied_actions, application_warning = apply_direct_resolver_answers(
            control, supplied_hash, stored_run, dict(public_actions), direct_answer_ids, config,
        )
        if applied_actions != public_actions:
            stored_run = {**stored_run, "actions": applied_actions}
            runs[supplied_hash] = stored_run
            resolver_state.write(
                control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
                {"control_key": control_key, "runs": runs},
            )
        after_plan_state = _read_coordinator_plan_state(control)
        currently_parked = (
            plan_parked_ticket_ids(after_plan_state.get("plan", {}))
            if isinstance(after_plan_state, dict) else previously_parked
        )
        if stored_run.get("plan_applied"):
            handoff_result = _handoff_newly_unparked(
                control, config, previously_parked - currently_parked,
            )
    return {
        "status": "published", "control_key": control_key, "comment_id": comment_id,
        "manifest_sha256": supplied_hash, "action_ids": sorted(public_actions),
        "action_errors": action_errors[:30], "watermark": watermark_marker,
        "direct_answer_ids": direct_answer_ids, "application_warning": application_warning,
        "handoff_result": handoff_result,
    }


def stored_coordinator_plan_digest(state: dict) -> str:
    """Rebuild the applied-plan digest from a validated planner task document."""
    from plan_contract import compatibility_assignments, parked_ticket_ids

    plan = state["plan"]
    tickets = plan.get("tickets", [])
    plan_ids = {str(item.get("id") or "") for item in tickets if isinstance(item, dict)}
    assignments = compatibility_assignments(plan, plan_ids - parked_ticket_ids(plan))
    by_id = {str(item.get("id") or ""): item for item in tickets if isinstance(item, dict)}
    for plan_id, assignment in assignments.items():
        ticket = by_id.get(plan_id, {})
        assignment.update({
            "dependencies": ticket.get("dependencies", []),
            "criterion_ids": ticket.get("criterion_ids", []),
            "definition_of_done": ticket.get("definition_of_done", []),
            "touched_modules": ticket.get("touched_modules", []),
        })
    return ticket_plan_digest({
        "input_snapshot_hash": state["input_snapshot_hash"],
        "input_ticket_snapshot": state["ticket_snapshot"],
        "ticket_assignments": assignments,
        "plan_version": state["plan_version"],
        "diff": plan.get("diff", []),
        "questions": plan.get("questions", []),
        "parking": plan.get("parking", []),
        "question_resolutions": plan.get("question_resolutions", []),
        "assumptions": plan.get("assumptions", []),
        "tickets": tickets,
    })


def apply_direct_resolver_answers(
    control: dict, run_hash: str, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Apply accepted ticket-scoped answers as a validated minor plan revision."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") == "answer"
    ]
    if not selected:
        return actions, None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import expected_parking, validate_plan
    from planner_task_document_state import read_state, store_state

    control_key = key_of(control)
    saved = read_state(control_key, parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        return actions, "The current published Planner state is unavailable; accepted answers remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; accepted answers remain pending for review."
    previous_plan_digest = stored_coordinator_plan_digest(state)

    updated = json.loads(json.dumps(state))
    plan = updated["plan"]
    manifest = updated["validation_manifest"]
    old_parked_ids = {
        str(item.get("ticket_id")) for item in plan.get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    applied = []
    already_applied = []
    ticket_entries = []
    for action_id, action in selected:
        answer = action.get("answer_record")
        if not isinstance(answer, dict) or answer.get("scope") != "tickets":
            continue
        question_id = str(answer.get("question_id") or "")
        comment_id = str(answer.get("comment_id") or "")
        answer_text = str(answer.get("answer") or "").strip()
        ticket_ids = sorted({
            item for item in answer.get("ticket_ids", [])
            if isinstance(item, str) and (
                ISSUE_KEY_RE.fullmatch(item) or re.fullmatch(r"P-[1-9][0-9]*", item)
            )
        }) if isinstance(answer.get("ticket_ids"), list) else []
        if (
            not re.fullmatch(r"Q-[1-9][0-9]*", question_id)
            or not re.fullmatch(r"[1-9][0-9]*", comment_id)
            or not answer_text or not ticket_ids
        ):
            continue
        question = next((item for item in plan.get("questions", []) if item.get("id") == question_id), None)
        existing_resolution = next((
            item for item in plan.get("question_resolutions", [])
            if item.get("question_id") == question_id and str(item.get("answer_comment_id")) == comment_id
        ), None)
        if question is None and existing_resolution is not None:
            already_applied.append(action_id)
            continue
        if question is None or question.get("scope", "epic") != "tickets":
            continue
        if sorted(question.get("ticket_ids") or []) != ticket_ids:
            continue
        prior = next((
            item for item in manifest.get("prior_questions", [])
            if isinstance(item, dict) and item.get("id") == question_id
        ), None)
        criterion_id = question.get("criterion_id")
        if prior is None:
            continue
        answer_record = {
            "question_id": question_id,
            "answer": answer_text,
            "comment_id": comment_id,
            "source": answer.get("source"),
            "source_ticket": answer.get("ticket"),
        }
        answers = [
            item for item in manifest.get("answers", [])
            if not (isinstance(item, dict) and item.get("question_id") == question_id)
        ]
        answers.append(answer_record)
        manifest["answers"] = answers
        resolution = {
            "question_id": question_id,
            "answer_comment_id": comment_id,
            "summary": answer_text,
            "decision": "confirmed" if action.get("kind") == "factual" else "clarified",
            "ticket_ids": ticket_ids,
            "source_author": answer.get("source_author"),
        }
        if criterion_id:
            resolution["criterion_id"] = criterion_id
        plan["question_resolutions"] = [
            item for item in plan.get("question_resolutions", [])
            if not (isinstance(item, dict) and item.get("question_id") == question_id)
        ] + [resolution]
        plan["questions"] = [item for item in plan.get("questions", []) if item.get("id") != question_id]
        applied.append((action_id, answer, resolution))
        for ticket_key in (item for item in ticket_ids if ISSUE_KEY_RE.fullmatch(item)):
            ticket_entries.append((ticket_key, action_id, answer, resolution))

    if applied:
        plan["parking"] = expected_parking(plan, manifest)
        new_parked_ids = {
            str(item.get("ticket_id")) for item in plan["parking"]
            if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
        }
        for criterion in plan.get("criteria", []):
            if not isinstance(criterion, dict) or criterion.get("status") == "dropped":
                continue
            covered = {
                str(ticket.get("id")) for ticket in plan.get("tickets", [])
                if isinstance(ticket, dict) and criterion.get("id") in (ticket.get("criterion_ids") or [])
            }
            if covered and covered <= new_parked_ids:
                criterion["status"] = "deferred"
            elif covered - new_parked_ids and criterion.get("status") == "deferred":
                criterion["status"] = "covered"

    if not applied:
        for action_id in already_applied:
            actions[action_id] = {**actions[action_id], "application_status": "applied"}
        return actions, None

    errors = validate_plan(plan, manifest)
    if errors:
        for action_id, _answer, _resolution in applied:
            actions[action_id] = {
                **actions[action_id], "application_track": "planner",
                "application_status": "needs_planner",
                "application_note": "Direct answer validation failed: " + "; ".join(errors[:5]),
            }
        return actions, "Accepted answer(s) need the Planner track: " + "; ".join(errors[:5])

    # Persist ticket-local evidence first. Marker refs make interrupted writes safe to retry.
    checked_control = get_resolver_issue(
        control_key, fields=f"parent,labels,status,{config[1]}",
    )
    if (
        config[0] not in labels(checked_control)
        or parent_key(checked_control) != parent_key(control)
        or team_id(checked_control, config[1]) != team_id(control, config[1])
    ):
        return actions, "The control ticket scope changed; accepted answers remain pending."
    unpark_ids = {
        ticket_key for ticket_key in old_parked_ids - new_parked_ids
        if ISSUE_KEY_RE.fullmatch(ticket_key)
    }
    entries_by_ticket: dict[str, list[dict]] = {}
    for ticket_key, action_id, answer, resolution in ticket_entries:
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": "decision", "subject": resolution["question_id"],
            "comment_id": str(answer["comment_id"]), "author": str(answer.get("source_author") or "unknown"),
            "decision": str(resolution["summary"])[:300],
            "impact": f"Resolved {resolution['question_id']} for this ticket; approved plan scope is unchanged.",
            "ref": f"plan-v{state['plan_version']}/{resolution['question_id']}",
        })
    source_action = next((action for _action_id, action in selected if action.get("type") == "answer"), {})
    answer_evidence = source_action.get("answer_record") if isinstance(source_action, dict) else {}
    source_comment_id = str(answer_evidence.get("comment_id") or "") if isinstance(answer_evidence, dict) else ""
    author = str(source_action.get("decision_author") or source_action.get("accepted_by") or "Coordinator")
    for ticket_key in unpark_ids:
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": "unparked", "subject": ticket_key,
            "comment_id": source_comment_id or str(source_action.get("decision_comment_id") or "1"),
            "author": author,
            "decision": "Unparked after its blocking question was resolved.",
            "impact": "The ticket is eligible for readiness checks if no other blocker remains.",
            "ref": f"plan-v{state['plan_version']}/unpark-{source_action.get('question', 'resolved')}-{ticket_key}",
        })

    live_issues: dict[str, dict] = {}
    for ticket_key, entries in entries_by_ticket.items():
        child = get_resolver_issue(
            ticket_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if (
            parent_key(child) != parent_key(control) or ticket_key == control_key
            or is_control_ticket(child, config[0])
            or team_id(child, config[1]) != team_id(control, config[1])
        ):
            # P-N proposals and tickets outside this Control's Team wait for the Planner track.
            continue
        current_snapshot = planner_ticket_snapshot([child], config[1]).get(ticket_key)
        expected_snapshot = state.get("ticket_snapshot", {}).get(ticket_key)
        if current_snapshot != expected_snapshot:
            return actions, f"{ticket_key} changed since the approved plan; its answer remains pending."
        live_issues[ticket_key] = child
        issue_description = comment_body({"body": value(child, "description") or ""})
        target_description = append_coordinator_updates(
            issue_description, entries, plan_version=state["plan_version"],
        )
        child_labels = labels(child)
        target_labels = (
            _unparked_ticket_labels(child, ticket_key, plan, config[1])
            if ticket_key in unpark_ids else sorted(set(child_labels))
        )
        fields = {}
        if target_description != issue_description:
            fields["description"] = target_description
        if target_labels != sorted(child_labels):
            fields["labels"] = target_labels
        if fields:
            call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        verified_description = comment_body({"body": value(verified, "description") or ""})
        if any(entry["ref"] not in verified_description for entry in entries):
            raise RuntimeError(f"Coordinator update block was not verified on {ticket_key}")
        if ticket_key in unpark_ids and UNCLARIFIED_LABEL in labels(verified):
            raise RuntimeError(f"Unparked label was not removed from {ticket_key}")

    if unpark_ids:
        parking_data = parking_state.read(control_key)
        records = dict(parking_data.get("records") or {})
        for ticket_key in unpark_ids:
            issue = live_issues.get(ticket_key)
            if issue is None:
                continue
            record = records.get(ticket_key)
            if not isinstance(record, dict):
                recovered = parking_state.footer_reasons(
                    comment_body({"body": value(issue, "description") or ""}),
                )
                if not recovered:
                    continue
                record = {"status": "parked", "reasons": recovered, "plan_version": state["plan_version"]}
            records[ticket_key] = parking_state.close_record(
                record, author=author,
                source_comment_id=str(source_action.get("decision_comment_id") or source_comment_id or "1"),
            )
        if records:
            parking_state.write(
                control_key, parent_key(control), str(value(control, "summary") or control_key), records,
            )

    revision = state.get("minor_revision", 0) + 1
    change_log = list(state.get("change_log", []))
    change_log.extend({
        "minor_revision": revision,
        "action_id": action_id,
        "type": "answer",
        "question_id": resolution["question_id"],
        "source_comment_id": str(answer["comment_id"]),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id, answer, resolution in applied)
    updated["minor_revision"] = revision
    updated["change_log"] = change_log[-50:]
    if run.get("plan_applied"):
        new_plan_digest = stored_coordinator_plan_digest(updated)
        application_marker = plan_application_marker(str(state["published_comment_id"]), new_plan_digest)
        approved_snapshot_hash = _direct_approved_snapshot_hash(control, config, updated)
        applied_marker = f"Coordinator plan applied: {new_plan_digest} {approved_snapshot_hash}"
        receipt = call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Applied direct plan revision\n\n"
                f"Plan revision: v{state['plan_version']}.{revision}\n"
                f"Coordinator plan minor revision: {previous_plan_digest} {new_plan_digest}\n"
                f"{application_marker}\n{applied_marker}"
            ),
        })
        if not str(receipt.get("id") or "").isdigit():
            raise RuntimeError("Jira did not confirm the direct plan revision receipt")
    store_state(control_key, updated)
    for action_id, _answer, _resolution in applied:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
        }
    for action_id in already_applied:
        actions[action_id] = {**actions[action_id], "application_status": "applied"}
    return actions, None


def apply_direct_resolver_parking(
    control: dict, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Apply accepted park/unpark actions without asking the Planner to rerun."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") in {"park", "unpark"}
        and actions[action_id].get("application_status") != "applied"
    ]
    if not selected:
        return actions, None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import expected_parking, validate_plan
    from planner_task_document_state import read_state, store_state

    control_key = key_of(control)
    saved = read_state(control_key, parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        return actions, "The current published Planner state is unavailable; accepted parking actions remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; accepted parking actions remain pending."
    previous_plan_digest = stored_coordinator_plan_digest(state)

    updated = json.loads(json.dumps(state))
    plan = updated["plan"]
    manifest = updated["validation_manifest"]
    plan_tickets = {
        str(item.get("id")): item for item in plan.get("tickets", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    manual = list(manifest.get("manual_parking") or [])
    accepted = []
    blocked = []

    for action_id, action in selected:
        ticket_key = str(action.get("ticket") or "")
        if not ISSUE_KEY_RE.fullmatch(ticket_key) or ticket_key not in plan_tickets:
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Direct parking only applies to an existing Jira ticket in the current plan.",
            }
            continue
        if action.get("type") == "park":
            reason_text = str(action.get("proposal") or action.get("summary") or action.get("reason") or "").strip()
            if not reason_text:
                actions[action_id] = {
                    **action, "application_status": "needs_human_review",
                    "application_note": "Parking needs a recorded reason.",
                }
                continue
            author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200]
            comment_id = str(action.get("decision_comment_id") or "")
            if not comment_id.isdigit():
                comment_id = next((
                    str(item.get("comment_id")) for item in action.get("citations", [])
                    if isinstance(item, dict) and item.get("type") == "comment"
                    and str(item.get("comment_id") or "").isdigit()
                ), "")
            if not comment_id:
                actions[action_id] = {
                    **action, "application_status": "needs_human_review",
                    "application_note": "Parking needs a source Jira comment ID.",
                }
                continue
            if not any(
                isinstance(item, dict) and item.get("ticket_id") == ticket_key
                and item.get("source_comment_id") == comment_id for item in manual
            ):
                manual.append({
                    "ticket_id": ticket_key, "text": reason_text[:500],
                    "author": author, "source_comment_id": comment_id,
                })
            accepted.append(action_id)
        else:
            # Refresh external blocker states before deciding whether every
            # parking reason has cleared. A human acceptance alone cannot
            # override an open question or an incomplete Jira blocker.
            external = manifest.get("external_dependencies")
            if isinstance(external, dict):
                for dependency in external.get(ticket_key, []):
                    if not isinstance(dependency, dict) or not ISSUE_KEY_RE.fullmatch(str(dependency.get("key") or "")):
                        continue
                    blocker = get_resolver_issue(str(dependency["key"]), fields="status")
                    dependency["status"] = status_name(blocker) or "Unknown"
            # A catalog change can resolve the no-route reason. Recompute
            # current Team-specific routes instead of trusting the old plan's
            # route snapshot for this decision.
            if any(
                isinstance(reason, dict) and reason.get("type") == "no_implementation_agent"
                for item in plan.get("parking", []) if isinstance(item, dict) and item.get("ticket_id") == ticket_key
                for reason in item.get("reasons", [])
            ):
                catalog = bot_registry()
                route_map = dict(manifest.get("agent_routes") or {})
                available = set(manifest.get("available_repositories") or [])
                coordinator_team = str(manifest.get("control_team_id") or "")
                native_repositories = coordinator_repositories()
                native_agent = implementation_bot()
                native_name = next((name for name, item in catalog["agents"].items() if item == native_agent), "")
                for planned_key, planned_ticket in plan_tickets.items():
                    routing = planned_ticket.get("routing") if isinstance(planned_ticket.get("routing"), dict) else {}
                    repository = routing.get("repository")
                    if not isinstance(repository, str):
                        continue
                    live = next((
                        item for item in manifest.get("implementation_tickets", [])
                        if isinstance(item, dict) and item.get("key") == planned_key
                    ), {})
                    owner_team = str(live.get("team_id") or routing.get("team_id") or coordinator_team)
                    delegated = delegated_implementations().get(repository)
                    if isinstance(delegated, dict) and str(delegated.get("team_id") or "") == owner_team:
                        agent_name = str(delegated.get("agent") or "")
                        agent = catalog["agents"].get(agent_name)
                        if isinstance(agent, dict):
                            route_map[repository] = {
                                **delegated, "config_path": agent.get("config_path"),
                                "trigger": agent.get("trigger"),
                            }
                            available.add(repository)
                    elif repository in native_repositories and owner_team == coordinator_team and native_name:
                        route_map[repository] = {
                            "agent": native_name, "config_path": native_agent.get("config_path"),
                            "trigger": native_agent.get("trigger"),
                        }
                        available.add(repository)
                manifest["agent_routes"] = route_map
                manifest["available_repositories"] = sorted(available)
            # Manual reasons can be cleared by an accepted human unpark action.
            before_unpark_manual = manual
            manual = [item for item in manual if not (isinstance(item, dict) and item.get("ticket_id") == ticket_key)]
            plan["parking"] = expected_parking(plan, {**manifest, "manual_parking": manual})
            remains = next((
                item for item in plan["parking"] if item.get("ticket_id") == ticket_key
            ), None)
            if remains:
                blocked.append((action_id, ticket_key, remains.get("reasons", [])))
                # Preserve its manual reason if another reason still blocks it.
                manual = before_unpark_manual
                continue
            accepted.append(action_id)

    if not accepted:
        for action_id, ticket_key, reasons in blocked:
            actions[action_id] = {
                **actions[action_id], "application_status": "blocked",
                "application_note": f"{ticket_key} still has unresolved parking reasons: {_parking_reason_text(reasons)}",
            }
        return actions, None

    manifest["manual_parking"] = manual
    plan["parking"] = expected_parking(plan, manifest)
    old_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in state["plan"].get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    new_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in plan.get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    old_parked = set(old_parking_by_ticket)
    new_parked = set(new_parking_by_ticket)
    existing_plan_keys = {ticket_key for ticket_key in plan_tickets if ISSUE_KEY_RE.fullmatch(ticket_key)}
    changed_keys = (
        (old_parked ^ new_parked)
        | {ticket_key for ticket_key in old_parked & new_parked
           if old_parking_by_ticket.get(ticket_key) != new_parking_by_ticket.get(ticket_key)}
    ) & existing_plan_keys
    if not changed_keys:
        for action_id in accepted:
            actions[action_id] = {**actions[action_id], "application_status": "applied"}
        return actions, None

    for criterion in plan.get("criteria", []):
        if not isinstance(criterion, dict) or criterion.get("status") == "dropped":
            continue
        covered = {
            str(ticket.get("id")) for ticket in plan.get("tickets", [])
            if isinstance(ticket, dict) and criterion.get("id") in (ticket.get("criterion_ids") or [])
        }
        if covered and covered <= new_parked:
            criterion["status"] = "deferred"
        elif covered - new_parked and criterion.get("status") == "deferred":
            criterion["status"] = "covered"

    errors = validate_plan(plan, manifest)
    if errors:
        for action_id in accepted:
            actions[action_id] = {
                **actions[action_id], "application_status": "needs_planner",
                "application_note": "Parking change failed plan validation: " + "; ".join(errors[:5]),
            }
        return actions, "Accepted parking action(s) need Planner review: " + "; ".join(errors[:5])

    checked_control = get_resolver_issue(control_key, fields=f"parent,labels,status,{config[1]}")
    if (
        config[0] not in labels(checked_control)
        or parent_key(checked_control) != parent_key(control)
        or team_id(checked_control, config[1]) != team_id(control, config[1])
    ):
        return actions, "The control ticket scope changed; accepted parking actions remain pending."

    parking_data = parking_state.read(control_key)
    records = dict(parking_data.get("records") or {})
    entries_by_ticket: dict[str, list[dict]] = {}
    for action_id in accepted:
        action = actions[action_id]
        ticket_key = str(action.get("ticket") or "")
        source_comment_id = str(action.get("decision_comment_id") or "")
        if not source_comment_id.isdigit():
            source_comment_id = next((
                str(item.get("comment_id")) for item in action.get("citations", [])
                if isinstance(item, dict) and item.get("type") == "comment"
                and str(item.get("comment_id") or "").isdigit()
            ), "")
        if not source_comment_id:
            source_comment_id = "1"
        author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200]
        kind = "parked" if action.get("type") == "park" else "unparked"
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": kind, "subject": ticket_key,
            "comment_id": source_comment_id, "author": author,
            "decision": (
                "Parked: " + _parking_reason_text(next(
                    (item.get("reasons", []) for item in plan["parking"] if item.get("ticket_id") == ticket_key), []
                )) if kind == "parked" else "Unparked after all recorded reasons were resolved."
            ),
            "impact": "Excluded from implementation readiness until reasons clear." if kind == "parked"
            else "Eligible for readiness checks if no other blocker remains.",
            "machine": _parking_machine_line(next(
                (item.get("reasons", []) for item in plan["parking"] if item.get("ticket_id") == ticket_key), []
            )) if kind == "parked" else None,
            "ref": f"plan-v{state['plan_version']}/{kind}-{ticket_key}-{action_id}",
        })

    # Parking cascades through the dependency DAG. Give every ticket whose
    # parked state changed its own visible, idempotent footer entry.
    fallback_action_id = accepted[0]
    fallback_action = actions[fallback_action_id]
    fallback_comment_id = str(fallback_action.get("decision_comment_id") or "")
    if not fallback_comment_id.isdigit():
        fallback_comment_id = next((
            str(item.get("comment_id")) for item in fallback_action.get("citations", [])
            if isinstance(item, dict) and item.get("type") == "comment"
            and str(item.get("comment_id") or "").isdigit()
        ), "1")
    fallback_author = str(
        fallback_action.get("decision_author") or fallback_action.get("accepted_by") or "human reviewer"
    )[:200]
    for ticket_key in sorted(changed_keys):
        if ticket_key in entries_by_ticket:
            continue
        parked_now = ticket_key in new_parked
        reasons = new_parking_by_ticket.get(ticket_key, [])
        kind = "parked" if parked_now else "unparked"
        entries_by_ticket[ticket_key] = [{
            "plan_version": state["plan_version"], "type": kind, "subject": ticket_key,
            "comment_id": fallback_comment_id, "author": fallback_author,
            "decision": "Parked: " + _parking_reason_text(reasons) if parked_now
            else "Unparked after all recorded reasons were resolved.",
            "impact": "Excluded from implementation readiness until reasons clear." if parked_now
            else "Eligible for readiness checks if no other blocker remains.",
            "machine": _parking_machine_line(reasons) if parked_now else None,
            "ref": f"plan-v{state['plan_version']}/{kind}-cascade-{ticket_key}-{fallback_action_id}",
        }]

    live_issues = {}
    for ticket_key in sorted(changed_keys):
        child = get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if (
            parent_key(child) != parent_key(control) or is_control_ticket(child, config[0])
            or team_id(child, config[1]) != team_id(control, config[1])
        ):
            return actions, f"{ticket_key} changed its parent or Team; accepted parking actions remain pending."
        if planner_ticket_snapshot([child], config[1]).get(ticket_key) != state.get("ticket_snapshot", {}).get(ticket_key):
            return actions, f"{ticket_key} changed since the approved plan; accepted parking actions remain pending."
        live_issues[ticket_key] = child

    for ticket_key in sorted(changed_keys):
        child = live_issues[ticket_key]
        entries = entries_by_ticket.get(ticket_key, [])
        description = comment_body({"body": value(child, "description") or ""})
        target_description = append_coordinator_updates(description, entries, plan_version=state["plan_version"])
        old_labels = set(labels(child))
        target_labels = (
            sorted(old_labels | {UNCLARIFIED_LABEL}) if ticket_key in new_parked
            else _unparked_ticket_labels(child, ticket_key, plan, config[1])
        )
        fields = {}
        if target_description != description:
            fields["description"] = target_description
        if set(target_labels) != old_labels:
            fields["labels"] = sorted(target_labels)
        if fields:
            call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        verified_description = comment_body({"body": value(verified, "description") or ""})
        if any(entry["ref"] not in verified_description for entry in entries):
            raise RuntimeError(f"Coordinator parking entry was not verified for {ticket_key}")
        if (ticket_key in new_parked) != (UNCLARIFIED_LABEL in labels(verified)):
            raise RuntimeError(f"Coordinator parking label was not verified for {ticket_key}")

    for ticket_key in sorted(changed_keys):
        if ticket_key in new_parked:
            reasons = new_parking_by_ticket[ticket_key]
            record = parking_state.record(
                ticket_key, reasons=reasons, plan_version=state["plan_version"],
                author=str(entries_by_ticket[ticket_key][-1]["author"]),
                source_comment_id=str(entries_by_ticket[ticket_key][-1]["comment_id"]),
                existing=records.get(ticket_key),
            )
            records[ticket_key] = record
        else:
            record = records.get(ticket_key)
            if not isinstance(record, dict):
                description = comment_body({"body": value(live_issues[ticket_key], "description") or ""})
                recovered = parking_state.footer_reasons(description)
                record = {"status": "parked", "reasons": recovered, "plan_version": state["plan_version"]}
            records[ticket_key] = parking_state.close_record(
                record, author=str(entries_by_ticket[ticket_key][-1]["author"]),
                source_comment_id=str(entries_by_ticket[ticket_key][-1]["comment_id"]),
            )
    parking_state.write(control_key, parent_key(control), str(value(control, "summary") or control_key), records)

    revision = state.get("minor_revision", 0) + 1
    updated["minor_revision"] = revision
    change_log = list(state.get("change_log", []))
    change_log.extend({
        "minor_revision": revision, "action_id": action_id,
        "type": actions[action_id].get("type"), "ticket": actions[action_id].get("ticket"),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id in accepted)
    updated["change_log"] = change_log[-50:]
    if run.get("plan_applied"):
        new_plan_digest = stored_coordinator_plan_digest(updated)
        application_marker = plan_application_marker(str(state["published_comment_id"]), new_plan_digest)
        approved_snapshot_hash = _direct_approved_snapshot_hash(control, config, updated)
        applied_marker = f"Coordinator plan applied: {new_plan_digest} {approved_snapshot_hash}"
        receipt = call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Applied direct plan revision\n\n"
                f"Plan revision: v{state['plan_version']}.{revision}\n"
                f"Coordinator plan minor revision: {previous_plan_digest} {new_plan_digest}\n"
                f"{application_marker}\n{applied_marker}"
            ),
        })
        if not str(receipt.get("id") or "").isdigit():
            raise RuntimeError("Jira did not confirm the direct parking revision receipt")
    store_state(control_key, updated)
    for action_id in accepted:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
        }
    for action_id, ticket_key, reasons in blocked:
        actions[action_id] = {
            **actions[action_id], "application_status": "blocked",
            "application_note": f"{ticket_key} still has unresolved parking reasons: {_parking_reason_text(reasons)}",
        }
    return actions, None


def apply_direct_resolver_dependencies(
    control: dict, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Apply accepted dependency edits as a validated, minor plan revision."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") in {"add_dependency", "remove_dependency"}
        and actions[action_id].get("application_status") != "applied"
    ]
    if not selected:
        return actions, None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import expected_parking, validate_plan
    from planner_task_document_state import read_state, store_state

    control_key = key_of(control)
    saved = read_state(control_key, parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        return actions, "The current published Planner state is unavailable; dependency edits remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; dependency edits remain pending."
    previous_plan_digest = stored_coordinator_plan_digest(state)
    updated = json.loads(json.dumps(state))
    plan = updated["plan"]
    manifest = updated["validation_manifest"]
    tickets = {
        str(item.get("id")): item for item in plan.get("tickets", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    original_parking = plan.get("parking", [])
    modified: dict[str, dict] = {}
    ready: list[str] = []

    for action_id, action in selected:
        ticket_key = str(action.get("ticket") or "")
        blocker_key = str(action.get("blocker") or "")
        if ticket_key not in tickets or blocker_key not in tickets or ticket_key == blocker_key:
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Direct dependency edits require two distinct tickets in the published plan.",
            }
            continue
        ticket = tickets[ticket_key]
        dependencies = ticket.get("dependencies") if isinstance(ticket.get("dependencies"), list) else []
        dependencies = sorted({item for item in dependencies if isinstance(item, str)})
        if action.get("type") == "add_dependency":
            if blocker_key not in dependencies:
                ticket["dependencies"] = sorted([*dependencies, blocker_key])
        else:
            ticket["dependencies"] = [item for item in dependencies if item != blocker_key]
        modified[ticket_key] = action
        ready.append(action_id)

    if not ready:
        return actions, None
    dependency_intents: dict[tuple[str, str], bool] = {}
    conflicting_edges = set()
    for action_id in ready:
        action = actions[action_id]
        edge = (str(action.get("ticket") or ""), str(action.get("blocker") or ""))
        should_exist = action.get("type") == "add_dependency"
        if edge in dependency_intents and dependency_intents[edge] != should_exist:
            conflicting_edges.add(edge)
        dependency_intents[edge] = should_exist
    if conflicting_edges:
        for action_id in ready:
            action = actions[action_id]
            edge = (str(action.get("ticket") or ""), str(action.get("blocker") or ""))
            if edge in conflicting_edges:
                actions[action_id] = {
                    **action, "application_status": "needs_human_review",
                    "application_note": "Accepted actions both add and remove the same dependency.",
                }
        return actions, "Conflicting dependency actions need human review before application."
    plan["parking"] = expected_parking(plan, manifest)
    original_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in original_parking if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    new_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in plan["parking"] if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    original_parked = set(original_parking_by_ticket)
    new_parked = set(new_parking_by_ticket)
    planned_issue_keys = {key for key in tickets if ISSUE_KEY_RE.fullmatch(key)}
    changed_parking_keys = (
        (original_parked ^ new_parked)
        | {key for key in original_parked & new_parked
           if original_parking_by_ticket.get(key) != new_parking_by_ticket.get(key)}
    ) & planned_issue_keys
    for criterion in plan.get("criteria", []):
        if not isinstance(criterion, dict) or criterion.get("status") == "dropped":
            continue
        covered = {
            str(ticket.get("id")) for ticket in plan.get("tickets", [])
            if isinstance(ticket, dict) and criterion.get("id") in (ticket.get("criterion_ids") or [])
        }
        if covered and covered <= new_parked:
            criterion["status"] = "deferred"
        elif covered - new_parked and criterion.get("status") == "deferred":
            criterion["status"] = "covered"
    errors = validate_plan(plan, manifest)
    if errors:
        for action_id in ready:
            actions[action_id] = {
                **actions[action_id], "application_status": "needs_planner",
                "application_note": "Dependency change failed plan validation: " + "; ".join(errors[:5]),
            }
        return actions, "Accepted dependency change needs Planner review: " + "; ".join(errors[:5])

    checked_control = get_resolver_issue(control_key, fields=f"parent,labels,status,{config[1]}")
    if (
        config[0] not in labels(checked_control)
        or parent_key(checked_control) != parent_key(control)
        or team_id(checked_control, config[1]) != team_id(control, config[1])
    ):
        return actions, "The control ticket scope changed; accepted dependency edits remain pending."

    live: dict[str, dict] = {}
    original_snapshots = state.get("ticket_snapshot", {})
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        for issue_key in (ticket_key, blocker_key):
            if issue_key in live:
                continue
            issue = get_resolver_issue(
                issue_key,
                fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
            )
            if parent_key(issue) != parent_key(control) or team_id(issue, config[1]) != team_id(control, config[1]):
                return actions, f"{issue_key} is no longer in the control ticket's Epic and Team."
            expected = original_snapshots.get(issue_key)
            current = planner_ticket_snapshot([issue], config[1]).get(issue_key)
            if not isinstance(expected, dict) or not isinstance(current, dict):
                return actions, f"{issue_key} is missing from the approved plan snapshot."
            # A retry after a successful Jira link write is safe: tolerate only
            # the requested blocker set on the blocked ticket. All other inputs
            # remain protected by the original plan snapshot.
            current_without_links = {key: value for key, value in current.items() if key != "blockers"}
            expected_without_links = {key: value for key, value in expected.items() if key != "blockers"}
            if current_without_links != expected_without_links:
                return actions, f"{issue_key} changed since the approved plan; dependency edits remain pending."
            expected_blockers = {
                item for item in expected.get("blockers", []) if isinstance(item, str)
            }
            current_blockers = {
                item for item in current.get("blockers", []) if isinstance(item, str)
            }
            targeted_blockers = {
                blocker for (blocked, blocker) in dependency_intents if blocked == issue_key
            }
            if (current_blockers - targeted_blockers) != (expected_blockers - targeted_blockers):
                return actions, f"{issue_key} has an unrelated dependency change; refresh the plan before applying edits."
            for blocker in targeted_blockers:
                expected_value = blocker in expected_blockers
                desired_value = dependency_intents[(issue_key, blocker)]
                if (blocker in current_blockers) not in {expected_value, desired_value}:
                    return actions, f"{issue_key} has a conflicting dependency change; refresh the plan before applying edits."
            live[issue_key] = issue

    for issue_key in sorted(changed_parking_keys):
        if issue_key in live:
            continue
        issue = get_resolver_issue(
            issue_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if parent_key(issue) != parent_key(control) or team_id(issue, config[1]) != team_id(control, config[1]):
            return actions, f"{issue_key} is no longer in the control ticket's Epic and Team."
        expected = original_snapshots.get(issue_key)
        current = planner_ticket_snapshot([issue], config[1]).get(issue_key)
        if not isinstance(expected, dict) or current != expected:
            return actions, f"{issue_key} changed since the approved plan; dependent parking remains pending."
        live[issue_key] = issue

    # All ticket scope and DAG checks pass before the first Jira mutation.
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        if action.get("type") == "add_dependency":
            ensure_block_link(ticket_key, blocker_key)
        else:
            remove_block_link(ticket_key, blocker_key)

    refreshed = {}
    for issue_key in live:
        refreshed[issue_key] = get_resolver_issue(
            issue_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        blockers, _related = linked_issues(refreshed[ticket_key])
        should_exist = action.get("type") == "add_dependency"
        if (blocker_key in blockers) != should_exist:
            raise RuntimeError(f"Jira dependency {blocker_key} -> {ticket_key} did not match the accepted action")

    # Bring the stored plan snapshot and repository review forward with the
    # verified link changes, keeping the original major plan version intact.
    for issue_key, issue in refreshed.items():
        snapshot = planner_ticket_snapshot([issue], config[1]).get(issue_key)
        if snapshot is not None:
            updated["ticket_snapshot"][issue_key] = snapshot
        live_context = next((item for item in manifest.get("implementation_tickets", [])
                             if isinstance(item, dict) and item.get("key") == issue_key), None)
        if live_context is not None:
            live_context["blockers"] = sorted(linked_issues(issue)[0])
            live_context["related"] = sorted(linked_issues(issue)[1])
    manifest["ticket_snapshot"] = updated["ticket_snapshot"]
    snapshot_hash = ticket_plan_digest(updated["ticket_snapshot"])
    manifest["ticket_snapshot_hash"] = snapshot_hash
    updated["input_snapshot_hash"] = snapshot_hash
    plan["input_snapshot_hash"] = snapshot_hash
    review = updated.get("repository_review")
    if isinstance(review, dict):
        review["ticket_snapshot"] = updated["ticket_snapshot"]
        review["ticket_snapshot_hash"] = snapshot_hash
        review["validation_manifest"] = json.loads(json.dumps(manifest))
        review["request_id"] = hashlib.sha256(
            (str(review.get("request_id") or "") + snapshot_hash).encode("utf-8")
        ).hexdigest()

    revision = state.get("minor_revision", 0) + 1
    updated["minor_revision"] = revision
    dependency_change_log = [{
        "minor_revision": revision, "action_id": action_id,
        "type": actions[action_id].get("type"), "ticket": actions[action_id].get("ticket"),
        "blocker": actions[action_id].get("blocker"),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id in ready]
    for ticket_key in sorted(changed_parking_keys):
        source_action_id = next((
            action_id for action_id in ready
            if actions[action_id].get("ticket") == ticket_key or actions[action_id].get("blocker") == ticket_key
        ), ready[0])
        dependency_change_log.append({
            "minor_revision": revision,
            "action_id": f"{source_action_id}/parking/{ticket_key}",
            "type": "park" if ticket_key in new_parked else "unpark",
            "ticket": ticket_key,
            "cause_action_id": source_action_id,
            "decision_comment_id": actions[source_action_id].get("decision_comment_id"),
            "reasons": new_parking_by_ticket.get(ticket_key, []),
        })
    updated["change_log"] = [*(state.get("change_log") or []), *dependency_change_log][-50:]

    entries_by_ticket: dict[str, list[dict]] = {}
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        citations = action.get("citations", [])
        source = next((item for item in citations if isinstance(item, dict) and item.get("type") == "comment"), {})
        source_id = str(source.get("comment_id") or action.get("decision_comment_id") or "1")
        author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")
        entry_type = "new_dependency" if action.get("type") == "add_dependency" else "dependency_removed"
        ref_action = re.sub(r"[^A-Za-z0-9_.:-]", "-", action_id)
        entry = {
            "plan_version": state["plan_version"], "type": entry_type,
            "subject": f"{blocker_key} → {ticket_key}", "comment_id": source_id,
            "author": author[:200],
            "decision": f"{blocker_key} {('now blocks' if entry_type == 'new_dependency' else 'no longer blocks')} {ticket_key}.",
            "impact": "The dependency order in the approved plan was updated.",
            "ref": f"plan-v{state['plan_version']}/dependency-{ref_action}",
        }
        entries_by_ticket.setdefault(ticket_key, []).append(entry)

    parking_records = dict(parking_state.read(control_key).get("records") or {}) if changed_parking_keys else {}
    parking_sources: dict[str, tuple[str, str]] = {}
    for ticket_key in sorted(changed_parking_keys):
        source_action_id = next((
            action_id for action_id in ready
            if actions[action_id].get("ticket") == ticket_key or actions[action_id].get("blocker") == ticket_key
        ), ready[0])
        action = actions[source_action_id]
        citations = action.get("citations", [])
        source = next((item for item in citations if isinstance(item, dict) and item.get("type") == "comment"), {})
        source_id = str(source.get("comment_id") or action.get("decision_comment_id") or "1")
        if not source_id.isdigit():
            source_id = "1"
        author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200]
        parking_sources[ticket_key] = (author, source_id)
        parked_now = ticket_key in new_parked
        reasons = new_parking_by_ticket.get(ticket_key, [])
        kind = "parked" if parked_now else "unparked"
        suffix = re.sub(r"[^A-Za-z0-9_.:-]", "-", source_action_id)
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": kind, "subject": ticket_key,
            "comment_id": source_id, "author": author,
            "decision": "Parked: " + _parking_reason_text(reasons) if parked_now
            else "Unparked after dependency changes resolved its remaining reasons.",
            "impact": "Excluded from implementation readiness until every reason clears." if parked_now
            else "Eligible for readiness checks if no other blocker remains.",
            "machine": _parking_machine_line(reasons) if parked_now else None,
            "ref": f"plan-v{state['plan_version']}/{kind}-dependency-{ticket_key}-{suffix}",
        })

    # Preflight all unpark label restoration before changing dependency links.
    for ticket_key in changed_parking_keys - new_parked:
        try:
            _unparked_ticket_labels(live[ticket_key], ticket_key, plan, config[1])
        except ValueError as error:
            return actions, f"{ticket_key} cannot be safely unparked by this dependency change: {error}"

    verified_issues = {}
    for ticket_key, entries in sorted(entries_by_ticket.items()):
        issue = refreshed[ticket_key]
        description = comment_body({"body": value(issue, "description") or ""})
        target_description = append_coordinator_updates(
            description, entries, plan_version=state["plan_version"],
        )
        current_labels = set(labels(issue))
        if ticket_key in changed_parking_keys:
            target_labels = (
                sorted(current_labels | {UNCLARIFIED_LABEL}) if ticket_key in new_parked
                else _unparked_ticket_labels(issue, ticket_key, plan, config[1])
            )
        else:
            target_labels = sorted(current_labels)
        fields = {}
        if target_description != description:
            fields["description"] = target_description
        if set(target_labels) != current_labels:
            fields["labels"] = target_labels
        if fields:
            call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = get_resolver_issue(
            ticket_key, fields=f"description,labels,issuelinks,{config[1]}",
        )
        verified_description = comment_body({"body": value(verified, "description") or ""})
        if any(str(entry.get("ref") or "") not in verified_description for entry in entries):
            raise RuntimeError(f"Dependency or parking footer was not verified for {ticket_key}")
        if ticket_key in changed_parking_keys and (
            (ticket_key in new_parked) != (UNCLARIFIED_LABEL in labels(verified))
        ):
            raise RuntimeError(f"Dependent parking label was not verified for {ticket_key}")
        verified_issues[ticket_key] = verified

    if changed_parking_keys:
        for ticket_key in sorted(changed_parking_keys):
            if ticket_key in new_parked:
                author, source_id = parking_sources[ticket_key]
                parking_records[ticket_key] = parking_state.record(
                    ticket_key, reasons=new_parking_by_ticket[ticket_key],
                    plan_version=state["plan_version"], author=author,
                    source_comment_id=source_id, existing=parking_records.get(ticket_key),
                )
            else:
                existing_record = parking_records.get(ticket_key)
                if not isinstance(existing_record, dict):
                    description = comment_body({"body": value(verified_issues[ticket_key], "description") or ""})
                    recovered = parking_state.footer_reasons(description)
                    existing_record = {
                        "status": "parked", "reasons": recovered,
                        "plan_version": state["plan_version"],
                    }
                author, source_id = parking_sources[ticket_key]
                parking_records[ticket_key] = parking_state.close_record(
                    existing_record, author=author, source_comment_id=source_id,
                )
        parking_state.write(
            control_key, parent_key(control), str(value(control, "summary") or control_key), parking_records,
        )

    new_plan_digest = stored_coordinator_plan_digest(updated)
    if run.get("plan_applied"):
        application_marker = plan_application_marker(str(state["published_comment_id"]), new_plan_digest)
        approved_snapshot_hash = _direct_approved_snapshot_hash(control, config, updated)
        applied_marker = f"Coordinator plan applied: {new_plan_digest} {approved_snapshot_hash}"
        receipt = call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Applied direct plan revision\n\n"
                f"Plan revision: v{state['plan_version']}.{revision}\n"
                f"Coordinator plan minor revision: {previous_plan_digest} {new_plan_digest}\n"
                f"{application_marker}\n{applied_marker}"
            ),
        })
        if not str(receipt.get("id") or "").isdigit():
            raise RuntimeError("Jira did not confirm the dependency plan revision receipt")
    store_state(control_key, updated)
    for action_id in ready:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
            "auto_parked_ticket_ids": sorted(changed_parking_keys & new_parked),
            "auto_unparked_ticket_ids": sorted(changed_parking_keys - new_parked),
        }
    return actions, None


def _configured_closed_statuses() -> set[str]:
    raw = os.environ.get("COORDINATOR_CLOSED_STATUSES", "Done,Closed,Resolved")
    values = {item.strip().casefold() for item in raw.split(",") if item.strip()}
    if not values:
        raise ValueError("COORDINATOR_CLOSED_STATUSES must name at least one closed Jira status")
    return values


def _verified_merged_pr(controlled_ticket: dict, state: dict, ticket_key: str) -> dict:
    """Find a merged PR in the approved repository that explicitly names the ticket."""
    planned = next((
        item for item in state["plan"].get("tickets", [])
        if isinstance(item, dict) and item.get("id") == ticket_key
    ), None)
    repository = (planned.get("routing") or {}).get("repository") if isinstance(planned, dict) else None
    repo_config = load_project_repos().get(repository) if isinstance(repository, str) else None
    if not isinstance(repo_config, dict):
        raise ValueError(f"{ticket_key} has no configured repository for merged-PR verification")
    upstream = github_repo(repo_config)
    raw = run_gh([
        "pr", "list", "--repo", upstream, "--state", "merged", "--search", ticket_key,
        "--limit", "100", "--json", "number,title,body,url,state",
    ])
    prs = json.loads(raw)
    if not isinstance(prs, list):
        raise RuntimeError(f"GitHub returned an invalid merged PR list for {ticket_key}")
    for pr in prs:
        if not isinstance(pr, dict) or str(pr.get("state") or "").casefold() != "merged":
            continue
        reference_text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(ticket_key)}(?![A-Za-z0-9_-])", reference_text, re.IGNORECASE):
            return {"repository": upstream, "number": pr.get("number"), "url": pr.get("url")}
    raise ValueError(f"No merged PR in {upstream} explicitly references {ticket_key}")


def _has_duplicate_link(issue: dict, duplicate_key: str) -> bool:
    for link in value(issue, "issuelinks") or []:
        if not isinstance(link, dict):
            continue
        link_type = link.get("type") or {}
        description = " ".join(str(link_type.get(field) or "") for field in ("name", "inward", "outward"))
        if "duplicate" not in description.casefold():
            continue
        other = key_of(link.get("inwardIssue") or link.get("inward_issue") or link.get("outwardIssue") or link.get("outward_issue"))
        if other == duplicate_key:
            return True
    return False


def _duplicate_transfer_dependents(ticket_key: str, duplicate_key: str, dependents: list[dict]) -> list[str] | None:
    """Return affected dependents, or None when transfer would create a self-edge."""
    selected = [
        str(item.get("id") or "") for item in dependents
        if isinstance(item, dict)
        and isinstance(item.get("dependencies"), list)
        and ticket_key in item["dependencies"]
    ]
    if duplicate_key in selected:
        return None
    return sorted(set(item for item in selected if item))


def apply_direct_resolver_closures(
    control: dict, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Close accepted, independently verified tickets with a minor plan audit entry."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") == "close"
        and (actions[action_id].get("close_reason") != "obsolete" or actions[action_id].get("approved_plan") is True)
        and actions[action_id].get("application_status") != "applied"
    ]
    if not selected:
        return actions, None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import expected_parking, validate_plan
    from planner_task_document_state import read_state, store_state

    control_key = key_of(control)
    saved = read_state(control_key, parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        return actions, "The current published Planner state is unavailable; closure actions remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; closure actions remain pending."
    previous_plan_digest = stored_coordinator_plan_digest(state)

    ready = []
    live = {}
    duplicate_dependents: dict[str, list[str]] = {}
    for action_id, action in selected:
        ticket_key = str(action.get("ticket") or "")
        planned = next((
            item for item in state["plan"].get("tickets", [])
            if isinstance(item, dict) and item.get("id") == ticket_key
        ), None)
        if not ISSUE_KEY_RE.fullmatch(ticket_key) or planned is None:
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Direct closure requires an existing ticket in the published plan.",
            }
            continue
        issue = get_resolver_issue(
            ticket_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,resolution,comment,{config[1]}",
            comment_limit=RESOLVE_COMMENT_LIMIT,
        )
        if parent_key(issue) != parent_key(control) or team_id(issue, config[1]) != team_id(control, config[1]):
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Ticket is no longer in the control ticket's Epic and Team.",
            }
            continue
        expected = state.get("ticket_snapshot", {}).get(ticket_key)
        current = planner_ticket_snapshot([issue], config[1]).get(ticket_key)
        if not isinstance(expected, dict) or current != expected:
            actions[action_id] = {
                **action, "application_status": "blocked",
                "application_note": "Ticket changed since the approved plan; refresh the plan before closure.",
            }
            continue
        close_reason = action.get("close_reason")
        proof = None
        try:
            if close_reason == "already_done":
                if action.get("resolution", "Done") != "Done":
                    raise ValueError("Already-done closure requires a Done resolution")
                proof = _verified_merged_pr(control, state, ticket_key)
            elif close_reason == "duplicate":
                if action.get("resolution", "Duplicate") != "Duplicate":
                    raise ValueError("Duplicate closure requires a Duplicate resolution")
                duplicate_key = str(action.get("duplicate_of") or "")
                duplicate_planned = next((
                    item for item in state["plan"].get("tickets", [])
                    if isinstance(item, dict) and item.get("id") == duplicate_key
                ), None)
                duplicate = get_resolver_issue(duplicate_key, fields=f"parent,{config[1]}")
                if parent_key(duplicate) != parent_key(control):
                    raise ValueError("Duplicate target is outside the control ticket's Epic")
                if not _has_duplicate_link(issue, duplicate_key) and action.get("approved_plan") is not True:
                    actions[action_id] = {
                        **action, "application_track": "planner", "application_status": "needs_planner",
                        "application_note": "Jira has no verified duplicate link to the proposed target; route this closure through the Planner track.",
                    }
                    continue
                affected_dependents = [
                    item for item in state["plan"].get("tickets", [])
                    if isinstance(item, dict) and item.get("id") != ticket_key
                    and ticket_key in (item.get("dependencies") or [])
                ]
                if affected_dependents and (
                    duplicate_planned is None
                    or team_id(duplicate, config[1]) != team_id(control, config[1])
                ):
                    actions[action_id] = {
                        **action, "application_track": "planner", "application_status": "needs_planner",
                        "application_note": (
                            "Dependency transfer requires the duplicate target to be an in-plan ticket "
                            "in the control ticket's Team; route this closure through the Planner track."
                        ),
                    }
                    continue
                duplicate_dependents[action_id] = affected_dependents
                proof = {"duplicate_of": duplicate_key}
            elif close_reason == "obsolete" and action.get("approved_plan") is True:
                if action.get("resolution", "Done") != "Done":
                    raise ValueError("Approved obsolete closure requires a Done resolution")
                proof = {"approved_plan": True}
            else:
                raise ValueError("Obsolete closures require an approved Planner revision")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            actions[action_id] = {
                **action,
                "application_track": "planner" if "Planner revision" in str(error) else action.get("application_track", "direct"),
                "application_status": "needs_planner" if "Planner revision" in str(error) else "blocked",
                "application_note": str(error)[:500],
            }
            continue
        live[action_id] = (issue, planned, proof)
        ready.append(action_id)

    if not ready:
        return actions, None

    # Resolve every close transition before transferring duplicate dependencies.
    # Jira writes are not transactional, so a missing transition must not leave
    # the plan partially rewired while the duplicate remains open.
    allowed_statuses = _configured_closed_statuses()
    transition_targets = {}
    closable = []
    for action_id in ready:
        action = actions[action_id]
        issue, _planned, _proof = live[action_id]
        ticket_key = str(action["ticket"])
        desired_resolution = str(action.get("resolution") or os.environ.get(
            "COORDINATOR_DUPLICATE_RESOLUTION" if action.get("close_reason") == "duplicate"
            else "COORDINATOR_DONE_RESOLUTION",
            "Duplicate" if action.get("close_reason") == "duplicate" else "Done",
        ))
        current_status = status_name(issue).strip().casefold()
        current_resolution = value(issue, "resolution") or {}
        current_resolution = str(current_resolution.get("name") or "") if isinstance(current_resolution, dict) else str(current_resolution)
        if current_status not in allowed_statuses or current_resolution.casefold() != desired_resolution.casefold():
            transitions_result = jira_call("jira_get_transitions", {"issue_key": ticket_key})
            transitions = transitions_result.get("transitions") if isinstance(transitions_result, dict) else None
            if transitions is None and isinstance(transitions_result, dict) and isinstance(transitions_result.get("data"), dict):
                transitions = transitions_result["data"].get("transitions")
            target = next((
                item for item in transitions or [] if isinstance(item, dict)
                and isinstance(item.get("to"), dict)
                and str(item["to"].get("name") or "").strip().casefold() in allowed_statuses
            ), None)
            if target is None or not str(target.get("id") or "").isdigit():
                actions[action_id] = {
                    **action, "application_status": "blocked",
                    "application_note": f"Jira has no available transition from {ticket_key} to a configured closed status.",
                }
                continue
            available = ((target.get("fields") or {}).get("resolution") or {}).get("allowedValues") or []
            if available and not any(
                isinstance(item, dict) and str(item.get("name") or "").casefold() == desired_resolution.casefold()
                for item in available
            ):
                actions[action_id] = {
                    **action, "application_status": "blocked",
                    "application_note": f"Jira does not allow resolution {desired_resolution} for {ticket_key}.",
                }
                continue
            transition_targets[action_id] = str(target["id"])
        else:
            transition_targets[action_id] = None
        closable.append(action_id)
    ready = closable
    if not ready:
        note = next((item.get("application_note") for item in actions.values()
                     if isinstance(item, dict) and item.get("application_status") == "blocked"), None)
        return actions, note

    transfer_actions = {}
    transfer_owner = {}
    for action_id in ready:
        action = actions[action_id]
        if action.get("close_reason") != "duplicate":
            continue
        duplicate_key = str(action.get("duplicate_of") or "")
        ticket_key = str(action.get("ticket") or "")
        transfer_dependent_keys = _duplicate_transfer_dependents(
            ticket_key, duplicate_key, duplicate_dependents.get(action_id, []),
        )
        if transfer_dependent_keys is None:
            actions[action_id] = {
                **action, "application_track": "planner", "application_status": "needs_planner",
                "application_note": "Transferring this dependency would make the duplicate depend on itself.",
            }
            continue
        for dependent_key in transfer_dependent_keys:
            suffix = re.sub(r"[^A-Za-z0-9-]", "-", action_id)
            remove_id = f"A-DUP-{suffix}-{dependent_key}-REMOVE"
            add_id = f"A-DUP-{suffix}-{dependent_key}-ADD"
            common = {
                "status": "accepted", "application_track": "direct",
                "decision_comment_id": action.get("decision_comment_id"),
                "decision_author": action.get("decision_author") or action.get("accepted_by"),
                "accepted_by": action.get("accepted_by") or action.get("decision_author"),
                "citations": action.get("citations", []),
            }
            transfer_actions[remove_id] = {
                **common, "type": "remove_dependency", "ticket": dependent_key, "blocker": ticket_key,
            }
            transfer_actions[add_id] = {
                **common, "type": "add_dependency", "ticket": dependent_key, "blocker": duplicate_key,
            }
            transfer_owner[remove_id] = action_id
            transfer_owner[add_id] = action_id
    if transfer_actions:
        transferred, transfer_warning = apply_direct_resolver_dependencies(
            control, run, transfer_actions, list(transfer_actions), config,
        )
        failed_transfers = [
            action_id for action_id, item in transferred.items()
            if item.get("application_status") != "applied"
        ]
        for transfer_id in failed_transfers:
            close_id = transfer_owner[transfer_id]
            actions[close_id] = {
                **actions[close_id], "application_track": "planner", "application_status": "needs_planner",
                "application_note": (
                    transferred[transfer_id].get("application_note")
                    or transfer_warning or "Dependency transfer to the duplicate needs a Planner revision."
                ),
            }
            if close_id in ready:
                ready.remove(close_id)
        for action_id in list(ready):
            if actions[action_id].get("close_reason") == "duplicate" and actions[action_id].get("application_track") != "direct":
                ready.remove(action_id)
        if not ready:
            return actions, transfer_warning
        saved = read_state(control_key, parent_key(control))
        if saved is None or saved["data"].get("status") != "published":
            return actions, "The Planner state is unavailable after transferring duplicate dependencies."
        state = saved["data"]
        previous_plan_digest = stored_coordinator_plan_digest(state)
        for action_id in list(ready):
            issue = get_resolver_issue(
                str(actions[action_id].get("ticket")),
                fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,resolution,comment,{config[1]}",
                comment_limit=RESOLVE_COMMENT_LIMIT,
            )
            expected = state.get("ticket_snapshot", {}).get(key_of(issue))
            current = planner_ticket_snapshot([issue], config[1]).get(key_of(issue))
            if not isinstance(expected, dict) or current != expected:
                actions[action_id] = {
                    **actions[action_id], "application_status": "blocked",
                    "application_note": "Ticket changed during duplicate dependency transfer; refresh the plan before closure.",
                }
                ready.remove(action_id)
            else:
                live[action_id] = (issue, next((
                    item for item in state["plan"].get("tickets", [])
                    if isinstance(item, dict) and item.get("id") == key_of(issue)
                ), {}), live[action_id][2])
        if not ready:
            return actions, transfer_warning

    ready = [action_id for action_id in ready if actions[action_id].get("application_track") == "direct"]
    if not ready:
        return actions, None

    for action_id in ready:
        if transition_targets[action_id] is None:
            continue
        action = actions[action_id]
        ticket_key = str(action["ticket"])
        desired_resolution = str(action.get("resolution") or os.environ.get(
            "COORDINATOR_DUPLICATE_RESOLUTION" if action.get("close_reason") == "duplicate"
            else "COORDINATOR_DONE_RESOLUTION",
            "Duplicate" if action.get("close_reason") == "duplicate" else "Done",
        ))
        transition = call_write("jira_transition_issue", {
            "issue_key": ticket_key, "transition_id": transition_targets[action_id],
            "fields": {"resolution": {"name": desired_resolution}},
        })
        if transition.get("success") is False or transition.get("isError"):
            raise RuntimeError(f"Jira rejected the closure transition for {ticket_key}")

    for action_id in ready:
        action = actions[action_id]
        issue, planned, proof = live[action_id]
        ticket_key = str(action["ticket"])
        desired_resolution = str(action.get("resolution") or os.environ.get(
            "COORDINATOR_DUPLICATE_RESOLUTION" if action.get("close_reason") == "duplicate"
            else "COORDINATOR_DONE_RESOLUTION",
            "Duplicate" if action.get("close_reason") == "duplicate" else "Done",
        ))
        entry_ref = f"plan-v{state['plan_version']}/closed-{ticket_key}-{action_id}"
        description = str(value(issue, "description") or "")
        already_recorded = entry_ref in description

        citation_text = "\n".join(
            f"- {item.get('ticket')} comment {item.get('comment_id')}: {item.get('quote')}"
            for item in action.get("citations", []) if isinstance(item, dict) and item.get("type") == "comment"
        ) or "No source comment citation was retained."
        proof_text = (
            f"Merged PR: {proof['url']}" if isinstance(proof, dict) and proof.get("url")
            else f"Duplicate of: {proof['duplicate_of']}" if isinstance(proof, dict) and proof.get("duplicate_of")
            else ""
        )
        marker = f"Coordinator closure: {entry_ref}"
        already_commented = any(
            marker in comment_body(item)
            for item in resolve_issue_comments(issue)
        )
        if not already_commented:
            call_write("jira_add_comment", {
                "issue_key": ticket_key,
                "comment": (
                    f"COORDINATOR: Coordinator update - Ticket closed\n\n"
                    f"Reason: {action.get('close_reason')}\n{proof_text}\n"
                    f"Source citations:\n{citation_text}\n{marker}"
                ),
            })
        entry = {
            "plan_version": state["plan_version"], "type": "closed", "subject": ticket_key,
            "comment_id": str(action.get("decision_comment_id") or next((
                item.get("comment_id") for item in action.get("citations", [])
                if isinstance(item, dict) and item.get("type") == "comment"
            ), "1")),
            "author": str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200],
            "decision": f"Closed as {desired_resolution} ({action.get('close_reason')}).",
            "impact": "The ticket is complete and excluded from active execution readiness.",
            "ref": entry_ref,
        }
        additional_entries = action.get("additional_coordinator_entries")
        if not isinstance(additional_entries, list):
            additional_entries = []
        footer_entries = [entry, *[item for item in additional_entries if isinstance(item, dict)]]
        target_description = append_coordinator_updates(
            description, footer_entries, plan_version=state["plan_version"],
        )
        if target_description != description:
            call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps({"description": target_description})})
        verified = get_resolver_issue(
            ticket_key, fields=f"description,status,resolution,comment,{config[1]}",
            comment_limit=RESOLVE_COMMENT_LIMIT,
        )
        resolution = value(verified, "resolution") or {}
        resolution_name = str(resolution.get("name") or "") if isinstance(resolution, dict) else str(resolution)
        if status_name(verified).strip().casefold() not in allowed_statuses:
            raise RuntimeError(f"Jira did not verify the closed status for {ticket_key}")
        if resolution_name.casefold() != desired_resolution.casefold():
            raise RuntimeError(f"Jira did not verify resolution {desired_resolution} for {ticket_key}")
        verified_description = str(value(verified, "description") or "")
        if any(str(item.get("ref") or "") not in verified_description for item in footer_entries):
            raise RuntimeError(f"Coordinator closure footer was not verified for {ticket_key}")
        if not any(marker in comment_body(item) for item in resolve_issue_comments(verified)):
            raise RuntimeError(f"Coordinator closure comment was not verified for {ticket_key}")

    revision = state.get("minor_revision", 0) + 1
    updated = json.loads(json.dumps(state))
    updated["minor_revision"] = revision
    updated["change_log"] = [*(state.get("change_log") or []), *({
        "minor_revision": revision, "action_id": action_id,
        "type": "close", "ticket": actions[action_id].get("ticket"),
        "close_reason": actions[action_id].get("close_reason"),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id in ready)][-50:]
    new_plan_digest = stored_coordinator_plan_digest(updated)
    if run.get("plan_applied"):
        application_marker = plan_application_marker(str(state["published_comment_id"]), new_plan_digest)
        approved_snapshot_hash = _direct_approved_snapshot_hash(control, config, updated)
        applied_marker = f"Coordinator plan applied: {new_plan_digest} {approved_snapshot_hash}"
        receipt = call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Applied direct plan revision\n\n"
                f"Plan revision: v{state['plan_version']}.{revision}\n"
                f"Coordinator plan minor revision: {previous_plan_digest} {new_plan_digest}\n"
                f"{application_marker}\n{applied_marker}"
            ),
        })
        if not str(receipt.get("id") or "").isdigit():
            raise RuntimeError("Jira did not confirm the closure plan revision receipt")
    store_state(control_key, updated)
    for action_id in ready:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
        }
    return actions, None


def parking_command(request: dict, config: tuple[str, str, str]) -> dict:
    """Apply a human /coord park or /coord unpark command from Rehor context."""
    control_key = str(request.get("control_key") or "")
    control = checked_resolver_control(control_key, config)
    context = request.get("parking_command")
    if not isinstance(context, dict):
        raise ValueError("parking-command requires the verified Rehor command context")
    request_id = str(context.get("request_comment_id") or "")
    command = context.get("command")
    if (
        context.get("control_key") != control_key or context.get("parent_key") != parent_key(control)
        or not re.fullmatch(r"[1-9][0-9]*", request_id)
        or not isinstance(context.get("author_id"), str) or not context["author_id"].strip()
        or str(context.get("author_type") or "").casefold() in {"app", "bot", "addon"}
        or not isinstance(command, dict) or command.get("kind") not in {"park", "unpark"}
    ):
        raise ValueError("Parking command context is incomplete or not from a human control-ticket comment")
    _recent_control, source_comment = verified_human_control_comment(
        control_key, request_id, context["author_id"], str(context.get("author_type") or ""),
    )
    command_line = coordinator_request_line(comment_body(source_comment))
    ticket_key = str(command.get("ticket_key") or "")
    if not ISSUE_KEY_RE.fullmatch(ticket_key):
        raise ValueError("Parking command needs a valid Jira ticket key")
    reason_text = str(command.get("reason") or "").strip()
    if command.get("kind") == "park":
        parsed = re.fullmatch(
            r"/coord[ \t]+park[ \t]+([A-Z][A-Z0-9_]*-[1-9][0-9]*)(?:[ \t]+(.{1,500}))?",
            command_line, re.IGNORECASE,
        )
        parsed_reason = (parsed[2].strip() if parsed and parsed[2] else "Manual parking requested.")
        if not parsed or parsed[1].upper() != ticket_key or parsed_reason != reason_text:
            raise ValueError("Parking request does not match the human Jira command")
    else:
        parsed = re.fullmatch(
            r"/coord[ \t]+unpark[ \t]+([A-Z][A-Z0-9_]*-[1-9][0-9]*)",
            command_line, re.IGNORECASE,
        )
        if not parsed or parsed[1].upper() != ticket_key:
            raise ValueError("Unpark request does not match the human Jira command")
    if command["kind"] == "park" and (not reason_text or len(reason_text) > 500):
        raise ValueError("/coord park needs a reason of at most 500 characters")
    child = get_resolver_issue(ticket_key, fields=f"parent,labels,status,{config[1]}")
    if (
        parent_key(child) != parent_key(control) or is_control_ticket(child, config[0])
        or team_id(child, config[1]) != team_id(control, config[1])
    ):
        raise ValueError(f"{ticket_key} is outside this Coordinator control ticket's child and Team scope")

    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from planner_task_document_state import read_state

    saved = read_state(control_key, parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        raise ValueError("A published plan is required before parking or unparking a ticket")
    state = saved["data"]
    previously_parked = plan_parked_ticket_ids(state.get("plan", {}))
    author = str(context.get("author_name") or context["author_id"]).replace("\n", " ")[:200]
    action_id = f"R-{int(request_id)}"
    direct_action = {
        "id": "A-1", "type": command["kind"], "ticket": ticket_key,
        "status": "accepted", "application_track": "direct",
        "decision_comment_id": request_id, "decision_author": author, "accepted_by": author,
        "proposal": reason_text,
    }
    actions, warning = apply_direct_resolver_parking(
        control, {"plan_version": state["plan_version"],
                  "plan_applied": "dev-bot-coordinator:active" in labels(control)},
        {action_id: direct_action}, [action_id], config,
    )
    action_result = actions[action_id]
    if warning or action_result.get("application_status") != "applied":
        return {
            "status": "blocked", "control_key": control_key, "ticket_key": ticket_key,
            "request_comment_id": request_id,
            "reason": warning or action_result.get("application_note") or "The parking action was not applied.",
        }

    after_state = _read_coordinator_plan_state(control)
    currently_parked = (
        plan_parked_ticket_ids(after_state.get("plan", {}))
        if isinstance(after_state, dict) else previously_parked
    )
    handoff_candidates = previously_parked - currently_parked
    if command["kind"] == "unpark" and ticket_key not in currently_parked:
        handoff_candidates.add(ticket_key)
    handoff_result = (
        _handoff_newly_unparked(control, config, handoff_candidates)
        if command["kind"] == "unpark" and "dev-bot-coordinator:active" in labels(control)
        else {"handed_off": [], "failures": [], "skipped": []}
    )

    receipt = call_write("jira_add_comment", {
        "issue_key": control_key,
        "comment": (
            f"COORDINATOR: Coordinator update - Ticket {command['kind']}\n\n"
            f"Ticket: {ticket_key}\n"
            + (f"Reason: {reason_text}\n" if command["kind"] == "park" else "")
            + (f"Same-cycle handoff: {', '.join(handoff_result['handed_off']) or 'none'}.\n"
               if command["kind"] == "unpark" else "")
            + f"Requested by {author}.\n\nCoordinator parking command: {request_id}"
        ),
    })
    receipt_id = str(receipt.get("id") or "")
    if not receipt_id.isdigit():
        raise RuntimeError("Jira did not confirm the Coordinator parking command receipt")
    return {
        "status": "applied", "control_key": control_key, "ticket_key": ticket_key,
        "request_comment_id": request_id, "receipt_comment_id": receipt_id,
        "application_revision": action_result.get("application_revision"),
        "handoff_result": handoff_result,
    }


def reopen_command(request: dict, config: tuple[str, str, str]) -> dict:
    """Reopen only a ticket carrying a Coordinator-managed closure footer."""
    control_key = str(request.get("control_key") or "")
    control = checked_resolver_control(control_key, config)
    context = request.get("coordinator_reopen")
    if not isinstance(context, dict):
        raise ValueError("reopen-command requires the verified Rehor command context")
    request_id = str(context.get("request_comment_id") or "")
    command = context.get("command")
    if (
        context.get("control_key") != control_key or context.get("parent_key") != parent_key(control)
        or not re.fullmatch(r"[1-9][0-9]*", request_id)
        or not isinstance(context.get("author_id"), str) or not context["author_id"].strip()
        or str(context.get("author_type") or "").casefold() in {"app", "bot", "addon"}
        or not isinstance(command, dict)
    ):
        raise ValueError("Reopen command context is incomplete or not from a human control-ticket comment")
    _recent_control, source_comment = verified_human_control_comment(
        control_key, request_id, context["author_id"], str(context.get("author_type") or ""),
    )
    ticket_key = str(command.get("ticket_key") or "")
    if not ISSUE_KEY_RE.fullmatch(ticket_key):
        raise ValueError("Reopen command needs a valid Jira ticket key")
    parsed = re.fullmatch(
        r"/coord[ \t]+reopen[ \t]+([A-Z][A-Z0-9_]*-[1-9][0-9]*)",
        coordinator_request_line(comment_body(source_comment)), re.IGNORECASE,
    )
    if not parsed or parsed[1].upper() != ticket_key:
        raise ValueError("Reopen request does not match the human Jira command")
    child = get_resolver_issue(
        ticket_key,
        fields=f"summary,parent,description,status,labels,resolution,comment,{config[1]}",
        comment_limit=RESOLVE_COMMENT_LIMIT,
    )
    if (
        parent_key(child) != parent_key(control) or is_control_ticket(child, config[0])
        or team_id(child, config[1]) != team_id(control, config[1])
    ):
        raise ValueError("Reopen target must remain a direct child in the control ticket's Team")
    description = str(value(child, "description") or "")
    closure_ref = re.compile(rf"\[ref: plan-v[1-9][0-9]*/closed-{re.escape(ticket_key)}-[A-Za-z0-9_.:-]+\]")
    closure_comment = next((
        comment for comment in resolve_issue_comments(child)
        if re.search(
            rf"(?m)^Coordinator closure: (plan-v([1-9][0-9]*)/closed-{re.escape(ticket_key)}-[A-Za-z0-9_.:-]+)$",
            comment_body(comment),
        )
    ), None)
    compacted_closure = False
    if closure_comment:
        comment_match = re.search(
            rf"(?m)^Coordinator closure: plan-v([1-9][0-9]*)/closed-{re.escape(ticket_key)}-[A-Za-z0-9_.:-]+$",
            comment_body(closure_comment),
        )
        comment_version = int(comment_match[1]) if comment_match else 0
        summary_refs = re.search(
            r"(?m)^\[Summary through \d{4}-\d{2}-\d{2}, plans v([1-9][0-9]*)–v([1-9][0-9]*)\] \[refs: ([^\]]+)\]$",
            description,
        )
        if summary_refs and int(summary_refs[1]) <= comment_version <= int(summary_refs[2]):
            compacted_closure = any(
                (version_range := re.fullmatch(r"plan-v([1-9][0-9]*)…plan-v([1-9][0-9]*)", ref.strip()))
                and int(version_range[1]) <= comment_version <= int(version_range[2])
                for ref in summary_refs[3].split(",")
            )
    if not closure_ref.search(description) and not compacted_closure:
        raise ValueError(f"{ticket_key} has no verified Coordinator closure footer")

    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from planner_task_document_state import read_state, store_state

    saved = read_state(control_key, parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        raise ValueError("The approved Planner state is unavailable; cannot audit a reopen")
    state = saved["data"]
    existing_ref = f"plan-v{state['plan_version']}/reopen-{ticket_key}-{request_id}"
    closed_statuses = _configured_closed_statuses()
    reopen_statuses = {
        item.strip().casefold() for item in os.environ.get(
            "COORDINATOR_REOPEN_STATUSES", "To Do,Open,Reopened",
        ).split(",") if item.strip()
    }
    if not reopen_statuses:
        raise ValueError("COORDINATOR_REOPEN_STATUSES must name at least one reopen status")
    current_status = status_name(child).strip().casefold()
    if current_status in closed_statuses or value(child, "resolution"):
        transitions_result = jira_call("jira_get_transitions", {"issue_key": ticket_key})
        transitions = transitions_result.get("transitions") if isinstance(transitions_result, dict) else None
        if transitions is None and isinstance(transitions_result, dict) and isinstance(transitions_result.get("data"), dict):
            transitions = transitions_result["data"].get("transitions")
        target = next((
            item for item in transitions or [] if isinstance(item, dict)
            and isinstance(item.get("to"), dict)
            and str(item["to"].get("name") or "").strip().casefold() in reopen_statuses
        ), None)
        if target is None or not str(target.get("id") or "").isdigit():
            raise ValueError(f"Jira has no available transition to a configured reopen status for {ticket_key}")
        call_write("jira_transition_issue", {
            "issue_key": ticket_key, "transition_id": str(target["id"]),
            "fields": {"resolution": None},
        })

    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    entry = {
        "plan_version": state["plan_version"], "type": "reopened", "subject": ticket_key,
        "timestamp": timestamp, "comment_id": request_id,
        "author": str(context.get("author_name") or context["author_id"])[:200],
        "decision": "The approved Coordinator closure was reopened by human request.",
        "impact": "Return the ticket to active planning and implementation readiness.",
        "ref": existing_ref,
    }
    already_recorded = existing_ref in description
    reopen_marker = f"Coordinator reopen command: {request_id}"
    already_commented = any(
        reopen_marker in comment_body(item)
        for item in resolve_issue_comments(child)
    )
    if not already_recorded:
        target_description = append_coordinator_updates(description, [entry], plan_version=state["plan_version"])
        if target_description != description:
            call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps({"description": target_description})})
    if not already_commented:
        call_write("jira_add_comment", {
            "issue_key": ticket_key,
            "comment": (
                "COORDINATOR: Coordinator update - Ticket reopened\n\n"
                f"Reopened by {entry['author']}.\n{reopen_marker}"
            ),
        })
    verified = get_resolver_issue(
        ticket_key, fields=f"description,status,resolution,comment,{config[1]}",
        comment_limit=RESOLVE_COMMENT_LIMIT,
    )
    if status_name(verified).strip().casefold() in closed_statuses:
        raise RuntimeError(f"Jira did not verify the reopen status for {ticket_key}")
    if value(verified, "resolution"):
        raise RuntimeError(f"Jira did not clear the resolution for reopened ticket {ticket_key}")
    if existing_ref not in str(value(verified, "description") or ""):
        raise RuntimeError(f"Coordinator reopen footer was not verified for {ticket_key}")
    if not any(reopen_marker in comment_body(item) for item in resolve_issue_comments(verified)):
        raise RuntimeError(f"Coordinator reopen comment was not verified for {ticket_key}")

    already_in_plan_log = any(
        isinstance(item, dict) and item.get("type") == "reopen"
        and item.get("request_comment_id") == request_id for item in state.get("change_log", [])
    )
    revision = state.get("minor_revision", 0) if already_in_plan_log else state.get("minor_revision", 0) + 1
    if not already_in_plan_log:
        updated = json.loads(json.dumps(state))
        updated["minor_revision"] = revision
        updated["change_log"] = [*(state.get("change_log") or []), {
            "minor_revision": revision, "type": "reopen", "ticket": ticket_key,
            "request_comment_id": request_id,
        }][-50:]
        store_state(control_key, updated)
    receipt_marker = f"Coordinator reopen command: {request_id}"
    existing_receipt = get_resolver_issue(
        control_key, fields="comment", comment_limit=RESOLVE_COMMENT_LIMIT,
    )
    prior_receipt = next((
        item for item in resolve_issue_comments(existing_receipt)
        if receipt_marker in comment_body(item)
        and "Ticket reopen verified" in comment_body(item)
        and is_bot_authored(item)
    ), None)
    if prior_receipt:
        receipt_id = str(prior_receipt.get("id") or "")
    else:
        receipt = call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Ticket reopen verified\n\n"
                f"Ticket: {ticket_key}\nPlan revision: v{state['plan_version']}.{revision}\n"
                f"{receipt_marker}"
            ),
        })
        receipt_id = str(receipt.get("id") or "")
    if not receipt_id.isdigit():
        raise RuntimeError("Jira did not confirm the Coordinator reopen receipt")
    return {
        "status": "reopened", "control_key": control_key, "ticket_key": ticket_key,
        "request_comment_id": request_id, "receipt_comment_id": receipt_id,
        "application_revision": f"{state['plan_version']}.{revision}",
    }


def incremental_resolver_plan_context(
    control_key: str, run: dict, planner_actions: list[dict], *, plan_current: bool,
) -> dict:
    """Build the bounded affected-ticket context for a human-approved plan revision."""
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import excluded_from_execution, parked_ticket_ids
    from planner_task_document_state import read_state

    saved = read_state(control_key)
    if saved is None or saved["data"].get("status") != "published":
        return {
            "mode": "full", "fallback_reason": "The published plan is unavailable.",
            "accepted_actions": planner_actions,
        }
    state = saved["data"]
    plan = state["plan"]
    tickets = [item for item in plan.get("tickets", []) if isinstance(item, dict)]
    by_id = {str(item.get("id")): item for item in tickets if item.get("id")}
    parked = parked_ticket_ids(plan)
    active = {
        key for key, item in by_id.items()
        if key not in parked and not excluded_from_execution(item)
    }
    neighbors: dict[str, set[str]] = {key: set() for key in by_id}
    for key, item in by_id.items():
        for dependency in item.get("dependencies", []) if isinstance(item.get("dependencies"), list) else []:
            if not isinstance(dependency, str):
                continue
            neighbors.setdefault(key, set()).add(dependency)
            neighbors.setdefault(dependency, set()).add(key)
    affected: set[str] = set()
    for action in planner_actions:
        for field in ("ticket", "blocker", "duplicate_of"):
            value = action.get(field)
            if isinstance(value, str) and value in by_id:
                affected.add(value)
        for citation in action.get("citations", []) if isinstance(action.get("citations"), list) else []:
            if isinstance(citation, dict) and citation.get("type") == "jira":
                key = str(citation.get("key") or "")
                if key in by_id:
                    affected.add(key)
    allowed = affected | {
        neighbor for key in affected for neighbor in neighbors.get(key, set()) if neighbor in active
    }
    epic_questions = [
        item for item in plan.get("questions", [])
        if isinstance(item, dict) and item.get("scope", "epic") == "epic"
        and str(item.get("id") or "") not in {
            str(action.get("question")) for action in planner_actions
            if action.get("type") == "answer" and action.get("question")
        }
    ]
    create_actions = [action for action in planner_actions if action.get("type") == "create"]
    fallback_reasons = []
    if not plan_current:
        fallback_reasons.append("The approved plan is no longer current against Jira.")
    if epic_questions:
        fallback_reasons.append("An open Epic-scoped question requires a full Planner run.")
    if not affected and not create_actions:
        fallback_reasons.append("The accepted actions do not identify a bounded ticket set or new proposal.")
    if active and len(allowed & active) > len(active) / 2:
        fallback_reasons.append("The affected tickets and their direct DAG neighbours exceed half of active work.")
    return {
        "mode": "full" if fallback_reasons else "incremental",
        "fallback_reason": "; ".join(fallback_reasons) if fallback_reasons else None,
        "plan_version": state["plan_version"],
        "minor_revision": state.get("minor_revision", 0),
        "active_ticket_ids": sorted(active),
        "affected_ticket_ids": sorted(affected),
        "allowed_ticket_ids": sorted(allowed),
        "new_proposal_count": len(create_actions),
        "current_plan": plan,
        "accepted_actions": planner_actions,
        "unanswered_questions": run.get("unanswered_questions", []),
    }


def resolve_decision(request: dict, config: tuple[str, str, str]) -> dict:
    """Record an authenticated human accept/reject decision for the latest Resolver run."""
    control = checked_resolver_control(request["control_key"], config)
    control_key = key_of(control)
    context = request.get("resolver_decision")
    if not isinstance(context, dict):
        raise ValueError("resolve-decision requires the Rehor resolver_decision context")
    request_id = str(context.get("request_comment_id") or "")
    run_hash = str(context.get("latest_resolver_run_hash") or "")
    command = context.get("command")
    if (
        context.get("control_key") != control_key or context.get("parent_key") != parent_key(control)
        or not re.fullmatch(r"[1-9][0-9]*", request_id)
        or not re.fullmatch(r"[0-9a-f]{64}", run_hash)
        or not isinstance(context.get("author_id"), str) or not context["author_id"].strip()
        or str(context.get("author_type") or "").casefold() in {"app", "bot", "addon"}
    ):
        raise ValueError("Resolver decision context is incomplete or does not identify a human control-ticket comment")
    if not isinstance(command, dict) or command.get("kind") not in {"accept", "reject"}:
        raise ValueError("Resolver decision command is invalid")
    recent_control, decision_comment = verified_human_control_comment(
        control_key, request_id, context["author_id"], str(context.get("author_type") or ""),
    )
    recent_comments = resolve_issue_comments(recent_control)
    decision_line = coordinator_request_line(comment_body(decision_comment))
    if command.get("kind") == "accept":
        match = ACCEPT_COMMAND_RE.fullmatch(decision_line)
        supplied = match[1] if match else None
        expected_ids = "all" if supplied and supplied.casefold() == "all" else (
            [item.strip().upper() for item in supplied.split(",")] if supplied else None
        )
        if expected_ids != command.get("action_ids"):
            raise ValueError("Resolver accept context does not match the human Jira command")
    else:
        match = REJECT_COMMAND_RE.fullmatch(decision_line)
        if not match or match[1].upper() != command.get("action_id") or match[2].strip() != command.get("reason"):
            raise ValueError("Resolver reject context does not match the human Jira command")
    latest_run_hash = next((
        match[1]
        for item in reversed(recent_comments)
        if is_bot_authored(item) and comment_body(item).strip().startswith("RESOLVER:")
        for match in [re.search(r"(?m)^Resolver run: [A-Za-z0-9-]+ ([0-9a-f]{64})$", comment_body(item))]
        if match
    ), None)
    if latest_run_hash != run_hash:
        raise ValueError("Resolver decisions can apply only to the latest published run")

    data = resolver_state.read(control_key)
    runs = dict(data.get("runs") or {})
    run = runs.get(run_hash)
    if not isinstance(run, dict) or run.get("status") != "published":
        raise ValueError("The latest published Resolver run is unavailable; run /coord resolve again")
    actions = dict(run.get("actions") or {})
    kind = command["kind"]
    if kind == "accept":
        requested = command.get("action_ids")
        if requested == "all":
            selected_ids = sorted(
                action_id for action_id, action in actions.items()
                if isinstance(action, dict) and (
                    action.get("status") == "proposed"
                    or action.get("status") == "accepted" and action.get("application_status") != "applied"
                )
            )
        elif isinstance(requested, list) and requested and all(
            isinstance(item, str) and re.fullmatch(r"R-[1-9][0-9]*", item) for item in requested
        ):
            selected_ids = sorted(set(requested))
        else:
            raise ValueError("Accept must name one or more valid Resolver action IDs, or all")
        reason = None
    else:
        action_id = str(command.get("action_id") or "")
        reason = str(command.get("reason") or "").strip()
        if not re.fullmatch(r"R-[1-9][0-9]*", action_id) or not reason or len(reason) > 500:
            raise ValueError("Reject needs one valid Resolver action ID and a reason")
        selected_ids = [action_id]

    if not selected_ids:
        raise ValueError("There are no proposed Resolver actions to accept")
    before_plan_state = _read_coordinator_plan_state(control) if kind == "accept" else None
    previously_parked = (
        plan_parked_ticket_ids(before_plan_state.get("plan", {}))
        if isinstance(before_plan_state, dict) else set()
    )
    decision_time = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    changed = []
    for action_id in selected_ids:
        action = actions.get(action_id)
        if not isinstance(action, dict):
            raise ValueError(f"Resolver action {action_id} does not exist in the latest published run")
        decision_status = "accepted" if kind == "accept" else "rejected"
        if action.get("status") == decision_status and action.get("decision_comment_id") == request_id:
            changed.append(action_id)
            continue
        if kind == "accept" and action.get("status") == "accepted" and action.get("application_status") != "applied":
            changed.append(action_id)
            continue
        if action.get("status") != "proposed":
            raise ValueError(f"Resolver action {action_id} was already {action.get('status')}")
        actions[action_id] = {
            **action,
            "status": decision_status,
            "decision_comment_id": request_id,
            "decision_author_id": context["author_id"],
            "decision_author": str(context.get("author_name") or context["author_id"])[:200],
            "decision_created": context.get("created"),
            "decision_recorded_at": decision_time,
            **({"accepted_by": str(context.get("author_name") or context["author_id"])[:200],
                "accepted_at": decision_time} if decision_status == "accepted" else {}),
            **({"rejection_reason": reason} if reason else {}),
        }
        changed.append(action_id)

    runs[run_hash] = {**run, "actions": actions}
    resolver_state.write(
        control_key, parent_key(control), str(value(control, "summary") or control_key),
        {"control_key": control_key, "runs": runs},
    )

    selected_actions = [actions[action_id] for action_id in changed]
    direct_types = {"answer", "unpark", "park", "add_dependency", "remove_dependency"}
    direct_actions = []
    planner_actions = []
    for action in selected_actions:
        action_type = action.get("type")
        is_direct_close = action_type == "close" and action.get("close_reason") in {"already_done", "duplicate"}
        (direct_actions if action_type in direct_types or is_direct_close else planner_actions).append(action)

    application_warning = None
    if kind == "accept" and direct_actions:
        actions, application_warning = apply_direct_resolver_answers(
            control, run_hash, run, actions, changed, config,
        )
        actions, parking_warning = apply_direct_resolver_parking(
            control, run, actions, changed, config,
        )
        if parking_warning:
            application_warning = "; ".join(filter(None, (application_warning, parking_warning)))
        actions, dependency_warning = apply_direct_resolver_dependencies(
            control, run, actions, changed, config,
        )
        if dependency_warning:
            application_warning = "; ".join(filter(None, (application_warning, dependency_warning)))
        actions, closure_warning = apply_direct_resolver_closures(
            control, run, actions, changed, config,
        )
        if closure_warning:
            application_warning = "; ".join(filter(None, (application_warning, closure_warning)))
        runs[run_hash] = {**run, "actions": actions}
        resolver_state.write(
            control_key, parent_key(control), str(value(control, "summary") or control_key),
            {"control_key": control_key, "runs": runs},
        )
        selected_actions = [actions[action_id] for action_id in changed]
        direct_actions = [action for action in selected_actions if action.get("application_track") == "direct"]
        planner_actions = [action for action in selected_actions if action.get("application_track") == "planner"]

    planner_context = None
    if kind == "accept" and planner_actions:
        planner_context = incremental_resolver_plan_context(
            control_key, run, planner_actions, plan_current=context.get("plan_current") is True,
        )

    handoff_result = {"handed_off": [], "failures": [], "skipped": []}
    if kind == "accept" and run.get("plan_applied"):
        after_plan_state = _read_coordinator_plan_state(control)
        currently_parked = (
            plan_parked_ticket_ids(after_plan_state.get("plan", {}))
            if isinstance(after_plan_state, dict) else previously_parked
        )
        newly_unparked = unpark_handoff_candidates(
            previously_parked, currently_parked, run, selected_actions,
        )
        excluded_from_handoff = set()
        if isinstance(planner_context, dict):
            if planner_context.get("mode") == "full":
                excluded_from_handoff = {
                    str(item.get("id")) for item in (planner_context.get("current_plan") or {}).get("tickets", [])
                    if isinstance(item, dict) and item.get("id")
                }
            else:
                excluded_from_handoff = set(planner_context.get("allowed_ticket_ids", []))
        if newly_unparked:
            handoff_result = _handoff_newly_unparked(
                control, config, newly_unparked, excluded_ticket_keys=excluded_from_handoff,
            )

    source_author = str(context.get("author_name") or context["author_id"]).replace("\n", " ")[:200]
    if kind == "accept":
        body = (
            "RESOLVER: Coordinator update - Human decision\n\n"
            f"{source_author} accepted {', '.join(changed)} from Resolver run {run_hash[:12]}.\n"
            f"Direct actions applied: {sum(item.get('application_status') == 'applied' for item in direct_actions)}; "
            f"direct actions pending: {sum(item.get('application_status') != 'applied' for item in direct_actions)}; "
            f"planner actions pending: {len(planner_actions)}.\n"
            f"Same-cycle handoffs: {', '.join(handoff_result['handed_off']) or 'none'}.\n"
            f"{application_warning or ''}\n\n"
            f"Resolver decision: {request_id}"
        )
    else:
        body = (
            "RESOLVER: Coordinator update - Human decision\n\n"
            f"{source_author} rejected {', '.join(changed)}: {reason}\n\n"
            f"Resolver decision: {request_id}"
        )
    receipt = call_write("jira_add_comment", {"issue_key": control_key, "comment": body})
    receipt_id = str(receipt.get("id") or "")
    if not receipt_id.isdigit():
        raise RuntimeError("Jira did not confirm the Resolver decision receipt")
    return {
        "status": "accepted_pending_application" if kind == "accept" and (
            planner_actions or any(item.get("application_status") != "applied" for item in direct_actions)
        ) else "accepted" if kind == "accept" else "rejected",
        "control_key": control_key,
        "request_comment_id": request_id,
        "receipt_comment_id": receipt_id,
        "action_ids": changed,
        "direct_actions": direct_actions,
        "planner_actions": planner_actions,
        "planner_context": planner_context,
        "application_warning": application_warning,
        "handoff_result": handoff_result,
        "message": "Human decision recorded; pending actions are returned for their required application track.",
    }


def triage_tickets(request: dict, config: tuple[str, str, str]) -> dict:
    """Collect live Jira inputs for an explicitly requested child-ticket triage."""
    control = checked_control(request["control_key"], config)
    comment_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9]\d*", comment_id):
        raise ValueError("A valid request_comment_id is required")
    command = request_comment(
        control, comment_id, TRIAGE_SELECTOR_RE, requirement="an explicit /coord triage request",
    )
    selection = TRIAGE_SELECTOR_RE.fullmatch(coordinator_request_line(comment_body(command)))
    selector, requested_agent = selection.groups()
    parent = parent_key(control)
    siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
    children = implementation_children(siblings, control, config[1], config[0])
    by_key = {key_of(child): child for child in children}
    if selector.casefold() == "all":
        selected = sorted(by_key)
    else:
        selected = list(dict.fromkeys(key.strip().upper() for key in selector.split(",")))
        outside = sorted(set(selected) - by_key.keys())
        if outside:
            raise ValueError(f"Triage selection is outside the control ticket's scope: {', '.join(outside)}")
    catalog = bot_registry()
    options = step_options(catalog)
    settings, _ = effective_step_settings(control, options)
    (selected_agent,) = options["triage"][settings["triage"]]
    agent = (requested_agent or selected_agent).lower()
    result = run_ticket_triage(control, config, catalog, children, selected, agent, comment_id)
    return {**result, "request_comment_id": comment_id}


def triage_planned(request: dict, config: tuple[str, str, str]) -> dict:
    """Prepare or queue advisory triage once per current plan, mode, and agent."""
    control = checked_control(request["control_key"], config)
    control_key = key_of(control)
    catalog = bot_registry()
    options = step_options(catalog)
    settings, _ = effective_step_settings(control, options)
    mode = settings["triage-mode"]
    if mode == "false" or is_complete(control):
        return {"status": "skipped", "reason": "triage_disabled_or_closed"}
    (agent,) = options["triage"][settings["triage"]]
    children, assessment = fresh_assessment(control, config)
    plan = assessment["planner_plan"]
    history = comments(control)
    latest_request = next((str(item.get("id") or "") for item in reversed(history)
                           if planner_focus(item) is not None), None)
    if not plan["current"] or (latest_request and not any(
        str(item.get("id") or "") == plan["comment_id"] and planner_receipt(item) == latest_request
        for item in history
    )):
        return {"status": "skipped", "reason": "no_current_plan"}
    action_id = f"auto-triage-{plan['comment_id']}-{mode}-{agent}"
    if any(is_own_comment(item) and f"Coordinator action: {action_id}" in comment_body(item).splitlines()
           for item in history):
        return {"status": "skipped", "reason": "triage_already_reported"}
    excluded = set(plan.get("excluded_ticket_keys", []))
    excluded.update(plan.get("deferred_placement_keys", []))
    excluded.update(ticket["id"] for ticket in plan["tickets"] if ticket.get("action") == "remove_from_epic")
    unclear = plan_question_ticket_keys(plan)
    selected = sorted(
        key_of(child) for child in children
        if key_of(child) not in excluded and not is_complete(child)
        and (mode == "always" or key_of(child) in unclear or NEEDS_INFO_LABEL in labels(child))
    )
    if not selected:
        return {"status": "skipped", "reason": "no_matching_tickets"}
    result = run_ticket_triage(control, config, catalog, children, selected, agent, action_id, plan=plan)
    return {**result, "status": "ready", "action_id": action_id, "mode": mode}


def run_ticket_triage(
    control: dict, config: tuple[str, str, str], catalog: dict, children: list[dict],
    selected: list[str], agent: str, request_id: str, *, plan: dict | None = None,
) -> dict:
    by_key = {key_of(child): child for child in children}
    result = {"control_key": key_of(control), "agent": agent}
    if agent == DEFAULT_AGENTS["triage"]:
        parent = parent_key(control)
        snapshot = planner_ticket_snapshot([by_key[key] for key in selected], config[1])
        return {
            **result,
            "parent": planner_ticket_snapshot([get_issue(parent)], config[1])[parent],
            "tickets": [
                {"key": key, **snapshot[key], "status": status_name(by_key[key]), "labels": labels(by_key[key])}
                for key in selected
            ],
        }

    comment_route(catalog, "triage", agent)
    project_repos = set(load_project_repos())
    allowed = project_repos if placement.enabled() else coordinator_repositories() & project_repos
    control_repos = set() if placement.enabled() else {label[5:] for label in labels(control) if is_plan_repo_label(label)}
    if plan is None:
        plan = current_planner_plan(control, children, config[1], project_repos)
    assignments = plan.get("assignments", {}) if plan["current"] else {}
    queued = []
    skipped = []
    for key in selected:
        try:
            live_child = checked_child(control, key, config[0], team_field=config[1])
        except ValueError as error:
            skipped.append({"key": key, "reason": str(error)})
            continue
        repos = {label[5:] for label in labels(live_child) if is_plan_repo_label(label)}
        if not repos and not placement.enabled():
            planned_repo = (assignments.get(key) or {}).get("repository")
            repos = {planned_repo} if planned_repo else control_repos
        if len(repos) != 1 or not repos <= allowed or (control_repos and not repos <= control_repos):
            skipped.append({"key": key, "reason": "A single allowed repository is required"})
            continue
        try:
            trigger, repo_labels = comment_route(catalog, "triage", agent, next(iter(repos)))
        except ValueError as error:
            skipped.append({"key": key, "reason": str(error)})
            continue
        try:
            triggered = dispatch_jira_comment(
                key, trigger, repo_labels, triage_request=f"{key_of(control)}#{request_id}",
            )
        except (OSError, RuntimeError, ValueError) as error:
            skipped.append({"key": key, "reason": str(error)})
        else:
            queued.append({"key": key, "triggered": triggered})
    return {**result, "queued": queued, "skipped": skipped}


def setup_proposal(
    control: dict,
    approval_comment_id: str,
    inline_proposal: object | None = None,
) -> dict:
    """Read the latest setup proposal or accept the freshly checked inline plan."""
    items = comments(control)
    approval_indexes = [
        index for index, item in enumerate(items)
        if str(item.get("id") or "") == approval_comment_id
    ]
    if len(approval_indexes) != 1:
        raise ValueError("Setup approval comment not found or ambiguous")
    approval_index = approval_indexes[0]
    approved_comment = request_comment(
        control,
        approval_comment_id,
        APPROVAL_RE,
        requirement="an explicit approval such as /coord plan approve all",
        legacy_approval=True,
    )
    if str(approved_comment.get("id") or "") != approval_comment_id:
        raise ValueError("Setup approval comment changed during validation")
    if any(
        is_plan_feedback(item)
        for item in items[approval_index + 1:]
    ):
        raise ValueError("A newer user comment exists after this setup request; process the latest comment")
    if inline_proposal is not None:
        if not isinstance(inline_proposal, dict):
            raise ValueError("Inline setup proposal must be an object")
        return inline_proposal
    for proposal_index in range(approval_index - 1, -1, -1):
        item = items[proposal_index]
        body = comment_body(item)
        if not is_own_comment(item):
            continue
        match = SETUP_PROPOSAL_RE.search(body)
        if not match:
            continue
        if any(
            is_plan_feedback(comment)
            for comment in items[proposal_index + 1:approval_index]
        ):
            raise ValueError("Setup proposal is stale; refresh it after the latest user feedback")
        try:
            proposal = json.loads(match.group(1))
        except json.JSONDecodeError as error:
            raise ValueError("Coordinator setup proposal is invalid JSON") from error
        if not isinstance(proposal, dict):
            raise ValueError("Coordinator setup proposal must be an object")
        return proposal
    raise ValueError("No coordinator setup proposal exists before this approval")


def published_plan_revision(control: dict, approval_comment_id: str) -> dict | None:
    """Return the latest published revision when a needs-plan state is pending approval."""
    if "dev-bot-coordinator:needs-plan" not in labels(control):
        return None
    items = comments(control)
    approval_indexes = [
        index for index, item in enumerate(items)
        if str(item.get("id") or "") == approval_comment_id
    ]
    if len(approval_indexes) != 1:
        raise ValueError("Setup approval comment not found or ambiguous")
    approval_index = approval_indexes[0]
    if any(planner_receipt(item) for item in items[:approval_index]):
        # Planner YAML packages use diff-ID approval; an older coordinator
        # proposal must not intercept approval of a newer planner package.
        return None
    revision = None
    for index, item in enumerate(items[:approval_index]):
        if not is_own_comment(item):
            continue
        lines = [line.strip() for line in comment_body(item).splitlines() if line.strip()]
        heading = lines[0].lstrip("#").strip() if lines else ""
        if heading.casefold().startswith("coordinator:"):
            heading = heading[len("COORDINATOR:"):].strip()
        if re.fullmatch(rf"{re.escape(OWN_COMMENT_PREFIX)} - Plan revision #\d+", heading, re.IGNORECASE):
            revision = item
    if revision is None:
        return None
    match = SETUP_PROPOSAL_RE.search(comment_body(revision))
    if not match:
        raise ValueError("Plan revision has no published coordinator setup proposal")
    try:
        revision_proposal = json.loads(match.group(1))
    except json.JSONDecodeError as error:
        raise ValueError("Published plan revision proposal is invalid JSON") from error
    if not isinstance(revision_proposal, dict):
        raise ValueError("Published plan revision proposal must be an object")
    approved_proposal = setup_proposal(control, approval_comment_id)
    if approved_proposal != revision_proposal:
        raise ValueError("Approval does not match the latest published plan revision")
    return revision_proposal


def approve_setup(request: dict, config: tuple[str, str, str]) -> dict:
    """Apply the approved setup and hand off eligible tickets in its first phase."""
    control = checked_control(request["control_key"], config)
    control_label, team_field_id, implementation_label = config
    comment_id = str(request.get("request_comment_id") or "")
    if not comment_id:
        raise ValueError("request_comment_id is required")
    revision_proposal = published_plan_revision(control, comment_id)
    if revision_proposal is not None:
        if request.get("proposal") is not None:
            raise ValueError("Plan revision approval must use the published proposal")
        proposal = revision_proposal
        direct_plan_approval = False
    elif request.get("proposal") is not None:
        proposal = setup_proposal(control, comment_id, request.get("proposal"))
        direct_plan_approval = False
    else:
        request_comment(control, comment_id, APPROVAL_RE, legacy_approval=True)
        proposal = {}
        direct_plan_approval = True

    repo_names = set(load_project_repos())
    parent = parent_key(control)
    siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
    children = implementation_children(siblings, control, team_field_id, control_label)
    if has_active_team_control(siblings, control, team_field_id, control_label):
        raise ValueError("Parent has multiple active Coordinator control tickets")
    planner_plan = current_planner_plan(control, children, team_field_id, repo_names)
    if not planner_plan["current"]:
        raise ValueError("No current PLANNER technical plan covers the current Jira tickets")
    if "dev-bot-coordinator:active" in labels(control) and plan_was_applied(planner_plan, comments(control)):
        raise ValueError("This plan has already been applied to the active project")
    if placement.enabled() and not planner_plan.get("placement_required"):
        raise ValueError("Start /coord plan to confirm child placement before applying this plan")
    epic_questions = open_epic_questions(planner_plan)
    if epic_questions:
        ids = ", ".join(str(item.get("id") or "?") for item in epic_questions)
        raise ValueError(
            "Epic-scoped blocking questions must be answered and incorporated in a new plan before approval: " + ids
        )
    approval_comment = next(
        (item for item in comments(control) if str(item.get("id") or "") == comment_id), None,
    )
    if approval_comment is None:
        raise ValueError("Approval comment is unavailable in the current Jira history")
    parked_ids = plan_parked_ticket_ids(planner_plan)
    approved_diff_ids, remaining_diff_ids = approved_diff_selection(control, comment_id, planner_plan)
    if remaining_diff_ids:
        return {
            "control_key": key_of(control),
            "planner_comment_id": planner_plan["comment_id"],
            "approved_diff_ids": sorted(approved_diff_ids),
            "remaining_diff_ids": sorted(remaining_diff_ids),
            "plan_applied": False,
            "next_action": "wait_for_remaining_diff_approval",
        }
    if "dev-bot-coordinator:complete" in labels(control):
        raise ValueError("Setup approval cannot change a complete project plan")
    choices = approval_choices(control, comment_id, planner_plan["comment_id"], APPROVAL_RE, coordinator_request_line)
    catalog = bot_registry()
    delegations = delegated_implementations()
    proposed_teams = {
        planned["id"]: proposal_team(control, {**planned, **planned["routing"]}, team_field_id)
        for planned in planner_plan["tickets"]
        if placement.enabled() and planned.get("action") == "create" and planned.get("id") not in parked_ids
    }
    for proposal_id, selected_team in proposed_teams.items():
        assignment = planner_plan["proposal_assignments"][proposal_id]
        planned_child = {"fields": {team_field_id: selected_team}}
        route = approved_delegation(planned_child, assignment, team_field_id, delegations)
        if route:
            delegated_handoff_labels(assignment["repository"], route, catalog)
        elif assignment.get("lane") == "agent":
            if selected_team != bot_team_config("rbac-project-coordinator")["jira_team_id"]:
                raise ValueError(f"{proposal_id} needs a configured implementation route for its Jira Team")
            repository_handoff_labels([assignment["repository"]], implementation_label)
    applied_proposals = set(planner_plan.get("generated_tickets", {}).values())
    children_by_key = {key_of(child): child for child in children}
    for key, assignment in planner_plan["assignments"].items():
        if key in proposed_teams or key in applied_proposals:
            continue
        route = approved_delegation(children_by_key.get(key, {}), assignment, team_field_id, delegations)
        if route:
            delegated_handoff_labels(assignment["repository"], route, catalog)
    removed = {ticket["id"] for ticket in planner_plan.get("tickets", []) if ticket.get("action") == "remove_from_epic"}
    for stage, choice in choices.items():
        for agent in stage_agents(stage, choice):
            if agent == DEFAULT_AGENTS[stage]:
                continue
            comment_route(catalog, stage, agent)
            if stage == "triage":
                continue
            for key, assignment in planner_plan["assignments"].items():
                if key in removed or (assignment.get("lane") == "human" and not assignment.get("repository")) or (stage == "implementation" and (
                    assignment.get("lane") != "agent" or assignment.get("agent")
                )):
                    continue
                repository = assignment.get("repository")
                if not repository or repository not in repo_names:
                    raise ValueError(f"{key} needs a configured repository before selecting a {stage} agent")
                comment_route(catalog, stage, agent, repository)
    if planner_plan.get("application_started"):
        if (stored_agent_choices(control, planner_plan["plan_digest"]) or {}) != choices:
            raise ValueError("Agent choices are fixed once plan application starts")
    else:
        marker = plan_application_marker(str(planner_plan["comment_id"]), planner_plan["plan_digest"])
        call_write("jira_add_comment", {
            "issue_key": key_of(control),
            "comment": f"{APPLYING_HEADING}\n\n"
            + agent_selection_marker(planner_plan["plan_digest"], choices) + "\n" + marker,
        })
    coordinator_entries_by_ticket = approved_coordinator_entries(
        planner_plan, approval_comment, approved_diff_ids,
    )
    parked_tickets = park_approved_tickets(
        control, children, planner_plan, approval_comment, config,
        coordinator_entries_by_ticket=coordinator_entries_by_ticket,
    )
    coordinator_entries_written: set[str] = set(parked_tickets)
    created_tickets = []
    if direct_plan_approval:
        parent_issue = get_issue(parent)
        for planned in planner_plan.get("tickets", []):
            if not isinstance(planned, dict):
                continue
            proposal_id = str(planned.get("id") or "")
            if proposal_id in parked_ids:
                continue
            action = planned.get("action")
            if re.fullmatch(r"P-[1-9][0-9]*", proposal_id):
                if action != "create":
                    raise ValueError(f"New planned ticket {proposal_id} must use action create")
                routing = planned.get("routing") or {}
                assignment = planner_plan["proposal_assignments"].get(proposal_id)
                if not isinstance(assignment, dict) or not isinstance(routing, dict):
                    raise ValueError(f"Planner proposal {proposal_id} is missing routing data")
                created_tickets.append(create_from_proposal(
                    control,
                    {
                        "id": proposal_id,
                        "summary": planned.get("summary"),
                        "description": planned.get("description"),
                        "phase": assignment.get("phase"),
                        "repository": routing.get("repository"),
                        "team_id": proposed_teams.get(proposal_id),
                        "lane": routing.get("lane"),
                        "definition_of_done": planned.get("definition_of_done", []),
                        "verification": planned.get("verification", []),
                        "dependencies": planned.get("dependencies", []),
                        "parent_id": planned.get("parent_id"),
                        "coordinator_entries": coordinator_entries_by_ticket.get(proposal_id, []),
                    },
                    str(planner_plan["comment_id"]),
                    comment_id,
                    config,
                    siblings=siblings,
                    parent_issue=parent_issue,
                ))
            elif action in {"refine", "split"}:
                source = (planner_plan.get("input_ticket_snapshot") or {}).get(proposal_id)
                if not isinstance(source, dict):
                    raise ValueError(f"Planner refinement {proposal_id} has no original ticket snapshot")
                update_planned_ticket(
                    control, proposal_id, planned, source, control_label, team_field_id,
                    coordinator_entries=coordinator_entries_by_ticket.get(proposal_id, []),
                    plan_version=int(planner_plan.get("plan_version") or 1),
                )
                if coordinator_entries_by_ticket.get(proposal_id):
                    coordinator_entries_written.add(proposal_id)
            elif action == "remove_from_epic":
                if proposal_id in {key_of(child) for child in children}:
                    write_approved_coordinator_entries(
                        control, proposal_id, coordinator_entries_by_ticket.get(proposal_id, []), config,
                    )
                    if coordinator_entries_by_ticket.get(proposal_id):
                        coordinator_entries_written.add(proposal_id)
                    checked_child(control, proposal_id, control_label, team_field=team_field_id)
                    remove_ticket_from_epic(proposal_id, parent)
        approved_close_keys = {
            str(item.get("ticket_id") or "") for item in planner_plan.get("diff", [])
            if isinstance(item, dict) and item.get("operation") == "close"
            and str(item.get("id") or "") in approved_diff_ids
        }
        for ticket_key, entries in sorted(coordinator_entries_by_ticket.items()):
            if (ticket_key in coordinator_entries_written or ticket_key in approved_close_keys
                or re.fullmatch(r"P-[1-9][0-9]*", ticket_key)):
                continue
            if ticket_key in {key_of(child) for child in children}:
                write_approved_coordinator_entries(control, ticket_key, entries, config)
                coordinator_entries_written.add(ticket_key)
        control = get_issue(key_of(control))
        siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
        children = implementation_children(siblings, control, team_field_id, control_label)
        planner_plan = current_planner_plan(control, children, team_field_id, repo_names)
        if not planner_plan["current"]:
            raise ValueError("The planner plan no longer matches Jira after its approved ticket creation")
        if open_epic_questions(planner_plan):
            raise ValueError("Epic-scoped blocking planner questions remain after ticket creation")
        phase_by_ticket = {
            key: assignment["phase"] for key, assignment in planner_plan["assignments"].items()
            if key in {key_of(item) for item in children}
        }
        repo_by_ticket = {
            key: assignment["repository"] for key, assignment in planner_plan["assignments"].items()
            if key in {key_of(item) for item in children}
        }
        proposal = {
            "phase_assignments": {
                phase: [key for key, assigned_phase in phase_by_ticket.items() if assigned_phase == phase]
                for phase in sorted(set(phase_by_ticket.values()))
            },
            "ticket_repositories": repo_by_ticket,
            "planner_comment_id": planner_plan["comment_id"],
            "planner_input_snapshot_hash": planner_plan["input_snapshot_hash"],
            "ticket_snapshot_hash": ticket_plan_digest(
                ticket_plan_snapshot(children, team_field_id, implementation_label, planner_plan=planner_plan)
            ),
        }
    assignments = proposal.get("phase_assignments")
    if not isinstance(assignments, dict):
        raise ValueError("Setup proposal must include phase_assignments")
    phase_by_ticket: dict[str, str] = {}
    for phase, ticket_keys in assignments.items():
        if not isinstance(phase, str) or not PHASE_RE.fullmatch(phase) or not isinstance(ticket_keys, list):
            raise ValueError("Setup proposal has invalid phase assignments")
        for ticket_key in ticket_keys:
            if not isinstance(ticket_key, str) or not ISSUE_KEY_RE.fullmatch(ticket_key):
                raise ValueError("Setup proposal has an invalid implementation ticket key")
            if ticket_key in phase_by_ticket:
                raise ValueError(f"{ticket_key} appears in more than one proposed phase")
            phase_by_ticket[ticket_key] = phase
    planner_plan = current_planner_plan(control, children, team_field_id, repo_names)
    current_ticket_snapshot_hash = ticket_plan_digest(
        ticket_plan_snapshot(children, team_field_id, implementation_label, planner_plan=planner_plan)
    )
    if proposal.get("ticket_snapshot_hash") != current_ticket_snapshot_hash:
        raise ValueError("Tickets changed after the coordinator label proposal; refresh it before approval")
    if not planner_plan["current"]:
        raise ValueError("No current PLANNER technical plan covers every direct Epic child implementation ticket")
    if open_epic_questions(planner_plan):
        raise ValueError("Epic-scoped planner questions must be answered and incorporated in a new plan before approval")
    if (proposal.get("planner_comment_id") != planner_plan["comment_id"]
            or proposal.get("planner_input_snapshot_hash") != planner_plan["input_snapshot_hash"]):
        raise ValueError("Setup proposal does not reference the latest current PLANNER plan")
    parent = parent_key(control)
    child_keys = {key_of(item) for item in children}
    excluded = set(planner_plan.get("excluded_ticket_keys", []))
    parked = plan_parked_ticket_ids(planner_plan)
    execution_keys = {
        key_of(item) for item in children
        if is_planning_ticket(item) or key_of(item) in planner_plan["assignments"]
    } - excluded - set(planner_plan.get("deferred_placement_keys", [])) - parked
    if execution_keys and (not phase_by_ticket or "phase:01" not in assignments):
        raise ValueError("Setup proposal must assign at least one phase:01 ticket")
    if set(phase_by_ticket) != execution_keys:
        missing = execution_keys - set(phase_by_ticket)
        unknown = set(phase_by_ticket) - execution_keys
        raise ValueError(
            "Setup proposal must assign every direct Epic child implementation ticket"
            + (f"; missing {', '.join(sorted(missing))}" if missing else "")
            + (f"; out of scope {', '.join(sorted(unknown))}" if unknown else "")
        )
    ticket_repositories = proposal.get("ticket_repositories")
    if ticket_repositories is None:
        default_repository = proposal.get("repository")
        if not isinstance(default_repository, str) or default_repository not in repo_names:
            raise ValueError("Setup proposal must include configured ticket_repositories or a configured repository")
        repo_by_ticket = {key: default_repository for key in execution_keys}
    else:
        if not isinstance(ticket_repositories, dict) or set(ticket_repositories) != execution_keys:
            raise ValueError("Setup proposal must assign a configured repository to every implementation ticket")
        if any(not isinstance(repo, str) or (repo and repo not in repo_names) for repo in ticket_repositories.values()):
            raise ValueError("Setup proposal contains an unconfigured ticket repository")
        repo_by_ticket = dict(ticket_repositories)
    expected_phases = {
        key: assignment["phase"] for key, assignment in planner_plan["assignments"].items()
    }
    expected_repositories = {
        key: assignment["repository"] for key, assignment in planner_plan["assignments"].items()
    }
    if phase_by_ticket != expected_phases or repo_by_ticket != expected_repositories:
        raise ValueError("Setup labels must match the latest PLANNER phase and repository assignments")
    native_agent_repos = {
        repository for key, repository in repo_by_ticket.items()
        if not placement.enabled() or planner_plan["assignments"][key].get("lane") == "agent"
    } - delegations.keys()
    if native_agent_repos:
        repository_handoff_labels(sorted(native_agent_repos), implementation_label)
    if revision_proposal is not None:
        expected_snapshot_hash = revision_proposal.get("ticket_snapshot_hash")
        actual_snapshot = ticket_plan_snapshot(children, team_field_id, implementation_label, planner_plan=planner_plan)
        if expected_snapshot_hash != ticket_plan_digest(actual_snapshot):
            raise ValueError("Tickets changed after the plan revision; refresh the proposal and request approval again")
    children_by_key = {key_of(item): item for item in children}
    # Re-read in-scope Jira tickets before applying the approved plan.
    deferred = set(planner_plan.get("deferred_placement_keys", []))
    fresh_children = {
        key: checked_child(control, key, control_label, team_field=team_field_id)
        for key in sorted(child_keys - deferred)
    }
    if revision_proposal is not None:
        current_children, current_assessment = fresh_assessment(control, config)
        fresh_snapshot = ticket_plan_snapshot(
            current_children, team_field_id, implementation_label,
            planner_plan=current_assessment["planner_plan"],
        )
        if revision_proposal.get("ticket_snapshot_hash") != ticket_plan_digest(fresh_snapshot):
            raise ValueError("Tickets changed during approval validation; refresh the Plan revision and request approval again")
        fresh_children = {key_of(item): item for item in current_children if key_of(item) not in deferred}
    current_control_labels = labels(control)
    if any(PHASE_RE.fullmatch(label) for label in current_control_labels):
        raise ValueError("Phase labels belong on implementation tickets, not the control ticket")

    phase_updates: dict[str, list[str]] = {}
    created_ticket_teams = {
        item["ticket_key"]: proposed_teams[item["proposal_id"]]
        for item in created_tickets if item["proposal_id"] in proposed_teams
    }
    for ticket_key, phase in phase_by_ticket.items():
        child = fresh_children[ticket_key]
        if not is_planning_ticket(child):
            continue
        existing = labels(child)
        existing_phases = {label for label in existing if PHASE_RE.fullmatch(label)}
        existing_repositories = {label[5:] for label in existing if is_plan_repo_label(label)}
        selected_repository = repo_by_ticket[ticket_key]
        lane = planner_plan["assignments"].get(ticket_key, {}).get("lane", "agent")
        if lane not in {"agent", "human"}:
            raise ValueError(f"{ticket_key} has an invalid approved lane")
        child_team_id = team_id(child, team_field_id)
        if ticket_key in created_ticket_teams and child_team_id != created_ticket_teams[ticket_key]:
            raise ValueError(f"{ticket_key} Team differs from the approved placement")
        control_team_id = (
            bot_team_config("rbac-project-coordinator")["jira_team_id"]
            if placement.enabled() else team_id(control, team_field_id)
        )
        if placement.enabled() and not requires_placement(child) and lane != "human":
            raise ValueError(f"{ticket_key} is marked human-only. Run /coord plan again.")
        split_parent = ticket_key in planner_plan.get("split_recommendations", {})
        if placement.enabled() and requires_placement(child) and not split_parent and existing_repositories != {selected_repository}:
            raise ValueError(f"{ticket_key} repository differs from confirmed placement. Run /coord plan again.")
        route = approved_delegation(child, planner_plan["assignments"][ticket_key], team_field_id, delegations)
        if lane == "agent" and child_team_id != control_team_id and not route:
            raise ValueError(
                f"{ticket_key} has no control-Team assignment and must stay in the human lane"
            )
        if lane == "agent" and is_assigned(value(child, "assignee")):
            raise ValueError(f"{ticket_key} is assigned to a person and must stay in the human lane")
        if existing_phases - {phase} or existing_repositories - {selected_repository}:
            status = value(child, "status") or {}
            status = str(status.get("name", "") if isinstance(status, dict) else status).lower()
            if implementation_label in existing or status not in START_STATUSES:
                raise ValueError(f"Cannot change phase or repository for handed-off or started ticket {ticket_key}")
        updated = [
            label for label in existing
            if not PHASE_RE.fullmatch(label)
            and label not in {AGENT_READY_LABEL, HUMAN_READY_LABEL}
            and (placement.enabled() or not is_plan_repo_label(label))
        ]
        updated.extend([phase, AGENT_READY_LABEL if lane == "agent" else HUMAN_READY_LABEL])
        if split_parent and HUMAN_ONLY_LABEL not in updated:
            updated.append(HUMAN_ONLY_LABEL)
        if not placement.enabled():
            updated.append(f"repo:{selected_repository}")
        phase_updates[ticket_key] = updated

    selected_repositories = sorted(set(repo_by_ticket.values()))
    updated_control_labels = [label for label in current_control_labels if not is_plan_repo_label(label)]
    updated_control_labels.extend(f"repo:{repo}" for repo in selected_repositories)
    control_repo_labels_added = sorted(
        set(updated_control_labels) - set(current_control_labels)
    )
    if placement.enabled():
        control_repo_labels_added = []
    elif set(updated_control_labels) != set(current_control_labels):
        set_labels(key_of(control), updated_control_labels)
    updated_phases: list[str] = []
    for ticket_key, updated in sorted(phase_updates.items()):
        child = checked_child(control, ticket_key, control_label, team_field=team_field_id)
        if set(labels(child)) != set(labels(fresh_children[ticket_key])):
            raise ValueError(f"{ticket_key} labels changed while applying the approved plan")
        if set(updated) != set(labels(child)):
            set_labels(ticket_key, updated)
            updated_phases.append(ticket_key)
    dependency_links_created: list[dict[str, str]] = []
    current_keys = {key_of(item) for item in fresh_children.values()}
    for blocked_key, assignment in planner_plan["assignments"].items():
        if blocked_key not in current_keys:
            continue
        for blocker_key in assignment.get("dependencies", []):
            if blocker_key not in current_keys:
                continue
            checked_child(control, blocked_key, control_label, team_field=team_field_id)
            checked_child(control, blocker_key, control_label, team_field=team_field_id)
            if ensure_block_link(blocked_key, blocker_key):
                dependency_links_created.append({"blocked": blocked_key, "blocker": blocker_key})
    plan_ticket_to_issue = planner_plan.get("generated_tickets", {})
    definitions_written: list[str] = []
    plan_ref = (
        f"{key_of(control)}#{planner_plan['comment_id']}"
        if completed_reset_id(comments(control, include_before_reset=True)) else ""
    )
    for planned_ticket in planner_plan.get("tickets", []):
        if not isinstance(planned_ticket, dict):
            continue
        plan_id = str(planned_ticket.get("id") or "")
        ticket_key = plan_ticket_to_issue.get(plan_id, plan_id)
        if plan_id in parked_ids:
            continue
        if ticket_key in current_keys - excluded:
            checked_child(control, ticket_key, control_label, team_field=team_field_id)
            if write_definition_of_done(
                ticket_key, planner_plan.get("plan_version"), planned_ticket, plan_ref=plan_ref,
            ):
                definitions_written.append(ticket_key)
    approved_closures = {}
    for diff in planner_plan.get("diff", []):
        if (
            not isinstance(diff, dict) or diff.get("operation") != "close"
            or str(diff.get("id") or "") not in approved_diff_ids
            or str(diff.get("ticket_id") or "") in parked_ids
        ):
            continue
        action_id = f"A-APPROVE-{diff['id']}"
        approved_closures[action_id] = {
            "status": "accepted", "application_track": "direct", "type": "close",
            "ticket": diff.get("ticket_id"), "close_reason": diff.get("close_reason"),
            "resolution": diff.get("resolution"), "duplicate_of": diff.get("duplicate_of"),
            "citations": diff.get("citations", []), "approved_plan": True,
            "decision_author": _comment_author_name(approval_comment),
            "decision_comment_id": comment_id,
            "additional_coordinator_entries": coordinator_entries_by_ticket.get(
                str(diff.get("ticket_id") or ""), [],
            ),
        }
    if approved_closures:
        applied_closures, closure_warning = apply_direct_resolver_closures(
            control, {"plan_version": planner_plan["plan_version"], "plan_applied": True},
            approved_closures, list(approved_closures), config,
        )
        if closure_warning:
            raise RuntimeError("Approved ticket closure needs recovery: " + closure_warning)
        pending_closures = [
            action_id for action_id, action in applied_closures.items()
            if action.get("application_status") != "applied"
        ]
        if pending_closures:
            reasons = "; ".join(
                str(applied_closures[action_id].get("application_note") or "closure was not verified")
                for action_id in pending_closures
            )
            raise RuntimeError("Approved ticket closure was not verified: " + reasons)
    refreshed_control = get_issue(key_of(control))
    assessed_children, assessment = fresh_assessment(refreshed_control, config)
    children_by_key = {key_of(child): child for child in assessed_children}
    handed_off: list[str] = []
    handoff_failures: list[dict[str, str]] = []
    if not assessment["gaps"]:
        for ready_ticket in assessment["ready"]:
            ticket_key = ready_ticket["key"]
            child_repos = {
                label[5:] for label in labels(children_by_key[ticket_key])
                if is_plan_repo_label(label)
            }
            selected_repos = sorted(child_repos) or [repo_by_ticket[ticket_key]]
            try:
                outcome = handoff(
                    {"control_key": key_of(control), "ticket_key": ticket_key, "repos": selected_repos},
                    config,
                    approved_plan=True,
                )
            except (RuntimeError, ValueError) as error:
                handoff_failures.append({"ticket_key": ticket_key, "error": str(error)})
            else:
                if outcome["triggered"]:
                    handed_off.append(ticket_key)

    already_released = [
        ticket["key"] for ticket in assessment["tickets"]
        if ticket["implementation_labeled"] and not is_complete(ticket)
        and ticket["status"].strip().casefold() not in REVIEW_STATUSES
    ]
    if not assessment["gaps"]:
        snapshot_hash = ticket_plan_digest(ticket_plan_snapshot(
            assessed_children, team_field_id, implementation_label, planner_plan=assessment["planner_plan"],
        ))
        applied_marker = f"Coordinator plan applied: {planner_plan['plan_digest']} {snapshot_hash}"
        if not any(
            is_bot_authored(item) and applied_marker in comment_body(item).splitlines()
            for item in comments(refreshed_control)
        ):
            call_write("jira_add_comment", {
                "issue_key": key_of(control),
                "comment": "COORDINATOR: Coordinator update - Applied approved plan\n\n" + applied_marker,
            })
        set_state(
            {"control_key": key_of(control), "state": "dev-bot-coordinator:active"},
            config,
            approved_plan=True,
        )
    refreshed_control = get_issue(key_of(control))
    final_children, final_assessment = fresh_assessment(refreshed_control, config)
    final_snapshot = ticket_plan_snapshot(
        final_children, team_field_id, implementation_label, planner_plan=final_assessment["planner_plan"],
    )
    return {
        "control_key": key_of(control),
        "repositories": selected_repositories,
        "control_repo_labels_added": control_repo_labels_added,
        "phase_labels_updated": updated_phases,
        "dependency_links_created": dependency_links_created,
        "definitions_of_done_written": definitions_written,
        "approval_comment_id": comment_id,
        "tickets": created_tickets,
        "parked_tickets": parked_tickets,
        "agents": {**DEFAULT_AGENTS, **choices},
        "handed_off": handed_off,
        "already_released": already_released,
        "handoff_failures": handoff_failures,
        "handoff_blockers": assessment["gaps"],
        "blocked_tickets": assessment["blocked_tickets"],
        "waiting": assessment["waiting"],
        "human_ready": assessment.get("human_ready", []),
        "plan_snapshot": final_snapshot,
        "approved_plan_snapshot_hash": ticket_plan_digest(final_snapshot),
        "plan_approval_pending": False,
        "next_action": "report_handoff_results",
    }


def creation_fields(
    control: dict,
    team_field_id: str,
    extra_labels: list[str],
    *,
    parent_issue: dict | None = None,
    planned_team: str | None = None,
) -> tuple[str, dict]:
    parent = parent_issue if parent_issue is not None else get_issue(parent_key(control))
    issue_type = value(parent, "issuetype") or value(parent, "issue_type") or {}
    if isinstance(issue_type, dict):
        type_name = str(issue_type.get("name") or "").lower()
    else:
        type_name = str(issue_type).lower()
    if type_name == "epic":
        child_type, hierarchy = "Story", {"epicKey": key_of(parent)}
    elif type_name in {"story", "task", "bug"}:
        child_type, hierarchy = "Sub-task", {"parent": key_of(parent)}
    else:
        raise ValueError("Unsupported parent issue type for child creation")
    if placement.enabled() and planned_team is None:
        return child_type, {**hierarchy, "labels": extra_labels}
    team_value = planned_team or team_id(control, team_field_id)
    if not team_value:
        raise ValueError("Control ticket has no Team field value")
    if child_type == "Sub-task":
        if team_id(parent, team_field_id) != team_value:
            raise ValueError("Sub-task inherits Team from parent, which differs from the selected Team")
        return child_type, {**hierarchy, "labels": extra_labels}
    return child_type, {**hierarchy, team_field_id: team_value, "labels": extra_labels}


def create_selection(control: dict, request_comment_id: str, config: tuple[str, str, str]) -> tuple[list[dict], str, str, bool]:
    """Resolve a create request from the current validated planner task document."""
    items = comments(control)
    command = request_comment(
        control,
        request_comment_id,
        CREATE_SELECTOR_RE,
        requirement="an explicit user request with a ticket creation selection",
    )
    request_index = next(
        index for index, item in enumerate(items)
        if str(item.get("id") or "") == request_comment_id
    )
    match = CREATE_SELECTOR_RE.fullmatch(coordinator_request_line(comment_body(command)))
    if not match:
        raise ValueError("Use /coord create plan, /coord create phase:NN, or comma-separated P-IDs")
    selector = match[1].casefold()
    if any(
        is_plan_feedback(item) or planner_focus(item) is not None
        for item in items[request_index + 1:]
    ):
        raise ValueError("A newer coordinator request exists; process the latest comment")

    children, assessment = fresh_assessment(control, config)
    planner_plan = assessment["planner_plan"]
    if not planner_plan["current"]:
        raise ValueError("A current PLANNER plan is required before creating proposed tickets. Post /coord plan to initialize or refresh it")
    plan_positions = [
        index for index, item in enumerate(items)
        if str(item.get("id") or "") == str(planner_plan.get("comment_id") or "")
    ]
    if len(plan_positions) != 1 or plan_positions[0] >= request_index:
        raise ValueError("The current planner plan comment is missing or follows the create request")
    source_index = plan_positions[0]
    if any(
        is_plan_feedback(item) or planner_focus(item) is not None
        for item in items[source_index + 1:request_index]
    ):
        raise ValueError("The planner proposal is stale after intervening user feedback or a planner refresh request")

    by_id = {}
    for planned in planner_plan.get("tickets", []):
        if not isinstance(planned, dict) or planned.get("action") != "create":
            continue
        proposal_id = str(planned.get("id") or "").upper()
        if not re.fullmatch(r"P-[1-9][0-9]*", proposal_id) or proposal_id in by_id:
            raise ValueError("Planner task document contains invalid or duplicate proposal IDs")
        assignment = planner_plan["proposal_assignments"].get(proposal_id)
        if not isinstance(assignment, dict):
            raise ValueError(f"{proposal_id} has no validated phase and repository assignment")
        routing = planned.get("routing")
        if not isinstance(routing, dict):
            raise ValueError(f"{proposal_id} has no validated routing data")
        by_id[proposal_id] = {
            **planned,
            "id": proposal_id,
            "phase": assignment.get("phase"),
            "repository": routing.get("repository"),
            "team_id": routing.get("team_id"),
            "lane": routing.get("lane"),
            "plan_version": planner_plan.get("plan_version"),
            "coordinator_entries": [
                {
                    "plan_version": planner_plan.get("plan_version"),
                    "type": "decision",
                    "subject": resolution.get("question_id"),
                    "comment_id": str(resolution.get("answer_comment_id") or ""),
                    "author": str(resolution.get("source_author") or "unknown"),
                    "decision": str(resolution.get("summary") or "")[:300],
                    "impact": f"Resolved {resolution.get('question_id')} for this ticket; approved plan scope is unchanged.",
                    "ref": f"plan-v{planner_plan.get('plan_version')}/{resolution.get('question_id')}",
                }
                for resolution in planner_plan.get("question_resolutions", [])
                if isinstance(resolution, dict) and proposal_id in (resolution.get("ticket_ids") or [])
            ],
        }

    if selector == "plan":
        selected_ids = list(by_id)
    elif selector.startswith("phase:"):
        selected_ids = [key for key, proposal in by_id.items()
                        if str(proposal.get("phase") or "").casefold() == selector]
    else:
        selected_ids = [item.upper() for item in selector.split(",")]
        if len(selected_ids) != len(set(selected_ids)):
            raise ValueError("A selected proposal ID may appear only once")
        unknown = set(selected_ids) - set(by_id)
        if unknown:
            raise ValueError(f"Unknown proposal IDs: {', '.join(sorted(unknown))}")
    if not selected_ids:
        raise ValueError("The selected plan or phase has no proposed tickets")
    if len(selected_ids) > 100:
        raise ValueError("At most 100 proposed tickets can be created from one request")
    selected_proposals = [by_id[item] for item in selected_ids]
    allowed_repositories = {
        label.removeprefix("repo:") for label in labels(control)
        if isinstance(label, str) and is_plan_repo_label(label)
    }
    for proposal in selected_proposals:
        repository = proposal.get("repository")
        if not isinstance(repository, str) or not repository:
            raise ValueError(f"{proposal['id']} must name a repository")
        if not placement.enabled():
            if repository not in allowed_repositories or repository not in load_project_repos():
                raise ValueError(f"{proposal['id']} repository {repository} is not allowed on the control ticket")
            repository_handoff_labels([repository], config[2])
    source_comment_id = str(planner_plan["comment_id"])
    if not re.fullmatch(r"[1-9][0-9]*", source_comment_id):
        raise ValueError("Published planner plan has no valid Jira comment ID")
    return selected_proposals, source_comment_id, request_comment_id, False


def proposal_team(control: dict, proposal: dict, field: str) -> str:
    repository = proposal.get("repository")
    pairs = placement.catalog_pairs(bot_registry(), load_project_repos(), field, key_of(control).split("-", 1)[0])
    teams = {team for team, repo in pairs if repo == repository}
    selected = proposal.get("team_id")
    if scope_team := team_id(control, field):
        teams &= {scope_team}
    if selected is None and len(teams) == 1:
        (selected,) = teams
    if not isinstance(selected, str) or selected not in teams:
        raise ValueError(f"{proposal['id']} needs a Jira Team from the shared catalog for repository {repository}")
    return selected


def create_from_proposal(
    control: dict,
    proposal: dict,
    source_comment_id: str,
    request_comment_id: str,
    config: tuple[str, str, str],
    *,
    siblings: list[dict],
    parent_issue: dict,
) -> dict:
    control_label, team_field_id, implementation_label = config
    check_control_scope(control, team_field_id, control_label)
    proposal_id = str(proposal["id"])
    summary = str(proposal["summary"])
    description = str(proposal["description"])
    phase = str(proposal["phase"])
    repository = str(proposal.get("repository") or "")
    lane = str(proposal.get("lane") or "agent")
    if lane not in {"agent", "human"}:
        raise ValueError(f"{proposal_id} lane must be agent or human")
    planned_team = proposal_team(control, proposal, team_field_id) if placement.enabled() else None
    issue_labels = [f"repo:{repository}"] if planned_team else [phase, *bot_team_config("rbac-project-coordinator")["jira_labels"]]
    if repository and not planned_team:
        allowed_repositories = {
            label.removeprefix("repo:") for label in labels(control)
            if isinstance(label, str) and is_plan_repo_label(label)
        }
        if repository not in allowed_repositories or repository not in load_project_repos():
            raise ValueError(f"{proposal_id} repository {repository} is not allowed on the control ticket")
        repository_handoff_labels([repository], implementation_label)
        issue_labels.append(f"repo:{repository}")
    if not planned_team:
        issue_labels.append(AGENT_READY_LABEL if lane == "agent" else HUMAN_READY_LABEL)
    issue_labels.append(f"plan-ticket:{proposal_id}")
    done = proposal.get("definition_of_done")
    verification = proposal.get("verification")
    parent_id = proposal.get("parent_id")
    if isinstance(parent_id, str) and parent_id:
        description += f"\n\nParent work item: {parent_id}"
    if isinstance(done, list) and done:
        description += "\n\nDefinition of Done\n" + "\n".join(f"- {item}" for item in done)
    if isinstance(verification, list) and verification:
        description += "\n\nVerification\n" + "\n".join(f"- {item}" for item in verification)
    marker = (
        f"Coordinator proposal: {key_of(control)}#{source_comment_id} {proposal_id}"
        if source_comment_id.isdigit()
        else f"Coordinator request: {key_of(control)}#{request_comment_id} {proposal_id}"
    )
    description += f"\n\n{marker}"
    coordinator_entries = proposal.get("coordinator_entries")
    if isinstance(coordinator_entries, list) and coordinator_entries:
        description = append_coordinator_updates(
            description, coordinator_entries, plan_version=int(proposal.get("plan_version") or 1),
        )
    existing = [
        issue for issue in siblings
        if marker in str(value(issue, "description") or "").splitlines()
    ]
    if len(existing) > 1:
        raise ValueError(f"{proposal_id} matches multiple previously created tickets")
    if existing:
        # A prior create may have succeeded without its Team field. Its unique
        # proposal marker permits completing the approved placement on retry.
        issue = checked_child(control, key_of(existing[0]), control_label)
        current_team = team_id(issue, team_field_id)
        selected_team = team_id(control, team_field_id)
        if selected_team and current_team != selected_team and not (planned_team == selected_team and not current_team):
            raise ValueError("Ticket is outside the control ticket's Jira Team")
        if planned_team:
            current_repos = {label for label in labels(issue) if is_plan_repo_label(label)}
            expected_repos = {f"repo:{repository}"}
            if current_team not in ("", planned_team) or current_repos - expected_repos:
                raise ValueError(f"Previously created {proposal_id} has a different Team or repository")
            if not current_team or not current_repos:
                if status_name(issue).strip().casefold() not in START_STATUSES or implementation_label in labels(issue):
                    raise ValueError(f"Previously created {proposal_id} has started or completed without its approved placement")
                check_control_scope(control, team_field_id, control_label)
                call_write("jira_update_issue", {
                    "issue_key": key_of(issue),
                    "fields": json.dumps({
                        "labels": sorted(set(labels(issue)) | expected_repos),
                        **({team_field_id: planned_team} if not current_team else {}),
                    }),
                })
                issue = checked_child(control, key_of(issue), control_label, team_field=team_field_id)
            if team_id(issue, team_field_id) != planned_team:
                raise RuntimeError(f"Could not verify the approved Jira Team for {proposal_id}")
        if any(label not in labels(issue) for label in issue_labels):
            raise ValueError(f"Previously created {proposal_id} is missing its plan labels")
        coordinator_entries = proposal.get("coordinator_entries")
        if isinstance(coordinator_entries, list) and coordinator_entries:
            live = get_resolver_issue(
                key_of(issue), fields=f"summary,parent,description,status,labels,{team_field_id}",
            )
            current_description = comment_body({"body": value(live, "description") or ""})
            target_description = append_coordinator_updates(
                current_description,
                coordinator_entries,
                plan_version=int(proposal.get("plan_version") or 1),
            )
            if target_description != current_description:
                call_write("jira_update_issue", {
                    "issue_key": key_of(issue),
                    "fields": json.dumps({"description": target_description}),
                })
            verified = get_resolver_issue(
                key_of(issue), fields=f"summary,parent,description,status,labels,{team_field_id}",
            )
            verified_description = comment_body({"body": value(verified, "description") or ""})
            if any(entry.get("ref") not in verified_description for entry in coordinator_entries):
                raise RuntimeError(f"Coordinator update block was not verified on {key_of(issue)}")
        return {"proposal_id": proposal_id, "ticket_key": key_of(issue), "created": False}
    child_type, additional = creation_fields(
        control, team_field_id, issue_labels, parent_issue=parent_issue, planned_team=planned_team,
    )
    if implementation_label in additional["labels"]:
        raise ValueError("Proposed ticket cannot have the implementation bot label")
    project_key = bot_team_config("rbac-project-coordinator")["jira-project"]
    result = call_write(
        "jira_create_issue",
        {
            "project_key": project_key,
            "summary": summary,
            "issue_type": child_type,
            "description": description,
            "additional_fields": json.dumps(additional),
        },
    )
    ticket_key = result.get("key") or key_of(result.get("issue"))
    if not ticket_key:
        raise RuntimeError("Jira create returned no issue key; inspect parent before retry")
    child = checked_child(control, ticket_key, control_label, team_field=team_field_id)
    if implementation_label in labels(child):
        raise RuntimeError("Created ticket unexpectedly has the implementation bot label")
    if any(label not in labels(child) for label in issue_labels):
        raise RuntimeError("Created ticket is missing its phase or repository label")
    if planned_team and team_id(child, team_field_id) != planned_team:
        raise RuntimeError(f"Could not verify the approved Jira Team for {proposal_id}")
    return {"proposal_id": proposal_id, "ticket_key": ticket_key, "created": True}


def create_tickets(request: dict, config: tuple[str, str, str]) -> dict:
    control = checked_control(request["control_key"], config)
    comment_id = str(request.get("request_comment_id") or "")
    if not comment_id:
        raise ValueError("request_comment_id is required")
    proposals, source_comment_id, request_comment_id, legacy = create_selection(
        control, comment_id, config,
    )
    if legacy:
        proposal_id = source_comment_id
        summary = str(request.get("summary") or "").strip()
        description = str(request.get("description") or "").strip()
        if not any(
            is_own_comment(item) and proposal_id in comment_body(item)
            for item in comments(control)
        ):
            raise ValueError("Proposal ID was not found in a coordinator comment")
        phase = str(request.get("phase") or "")
        if not summary or not description:
            raise ValueError("Summary and description are required")
        if not re.fullmatch(r"\d{2}", phase):
            raise ValueError("Implementation ticket phase must be two digits")
        proposals = [{
            "id": proposal_id,
            "summary": summary,
            "description": description,
            "phase": f"phase:{phase}",
            "repository": str(request.get("repository") or ""),
        }]
    parent_issue = get_issue(parent_key(control))
    creation_fields(control, config[1], [], parent_issue=parent_issue)
    siblings = search_all(f'parent = "{parent_key(control)}" ORDER BY key ASC')
    results = []
    failures = []
    for proposal in proposals:
        try:
            results.append(create_from_proposal(
                control,
                proposal,
                source_comment_id,
                request_comment_id,
                config,
                siblings=siblings,
                parent_issue=parent_issue,
            ))
        except (OSError, RuntimeError, ValueError) as error:
            failures.append({"proposal_id": proposal["id"], "error": str(error)})
    return {
        "control_key": key_of(control),
        "request_comment_id": request_comment_id,
        "tickets": results,
        "failures": failures,
    }


def create_ticket(request: dict, config: tuple[str, str, str]) -> dict:
    """Compatibility wrapper for an explicitly selected single proposal."""
    control = checked_control(request["control_key"], config)
    comment_id = str(request.get("request_comment_id") or "")
    if not comment_id:
        raise ValueError("request_comment_id is required")
    command = request_comment(
        control,
        comment_id,
        CREATE_SELECTOR_RE,
        requirement="an explicit user request with a ticket creation selection",
    )
    match = CREATE_SELECTOR_RE.fullmatch(coordinator_request_line(comment_body(command)))
    if not match or not re.fullmatch(r"P-\d+", match[1], re.IGNORECASE):
        raise ValueError("create-ticket accepts one P-ID; use create-tickets for a plan, phase, or batch")
    result = create_tickets(request, config)
    if result["failures"]:
        raise ValueError(result["failures"][0]["error"])
    if len(result["tickets"]) != 1:
        raise ValueError("create-ticket accepts exactly one proposal; use create-tickets for a batch")
    ticket = result["tickets"][0]
    return {**ticket, "request_comment_id": result["request_comment_id"]}


def comment_control(
    request: dict, config: tuple[str, str, str], *,
    step_changes: dict[str, str] | None = None,
    compact: bool = False,
) -> dict:
    control = checked_control(request["control_key"], config, require_parent=False, require_team=False)
    action_id = str(request.get("action_id") or "")
    comment_type = str(request.get("comment_type") or "Status update").strip()
    body = str(request.get("body") or "").strip()
    next_steps = request.get("next_steps")
    include_agent_catalog = request.get("include_agent_catalog", False)
    if not isinstance(include_agent_catalog, bool):
        raise ValueError("include_agent_catalog must be a boolean")
    if not action_id or not (body or include_agent_catalog):
        raise ValueError("Provide action_id and either body or include_agent_catalog")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 /-]{0,39}", comment_type):
        raise ValueError("comment_type must be a short, single-line label")
    body_lines = body.splitlines()
    if any(line.strip().startswith(STEP_SETTINGS_MARKER) for line in body_lines):
        raise ValueError("Use /coord steps to change step settings")
    if any(line.strip().startswith(RESET_RECEIPT) for line in body_lines):
        raise ValueError("Use /coord reset to reset Coordinator state")
    while body_lines:
        heading = body_lines[0].strip().lstrip("#").strip().casefold()
        if heading.startswith("coordinator:"):
            heading = heading[len("coordinator:"):].strip()
        prefix = OWN_COMMENT_PREFIX.casefold()
        if heading != prefix and not heading.startswith(prefix + " -"):
            break
        body_lines.pop(0)
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
    body = "\n".join(body_lines).strip()
    if not body and not include_agent_catalog:
        raise ValueError("body must contain update text after the coordinator heading")
    if not isinstance(next_steps, list) or not 1 <= len(next_steps) <= 5:
        raise ValueError("next_steps must contain between one and five suggestions")
    if any(
        not isinstance(step, str)
        or not step.strip()
        or len(step.strip()) > 280
        or "\n" in step
        or "\r" in step
        for step in next_steps
    ):
        raise ValueError("Each next step must be a non-empty single-line suggestion of at most 280 characters")
    if re.search(r"(?im)^#{1,6}\s+possible next steps\s*$", body):
        raise ValueError("Pass next_steps separately; the action adds the footer")
    marker = f"Coordinator action: {action_id}"
    existing_comments = comments(control)
    if comment_type.casefold() == "plan gate":
        latest_activity = next((
            item for item in reversed(existing_comments)
            if is_coordination_feedback(item) or is_own_comment(item) or planner_receipt(item) is not None
        ), None)
        if latest_activity is None or not is_coordination_feedback(latest_activity):
            return {
                "control_key": key_of(control), "commented": False, "action_id": action_id,
                "reason": "no_new_user_comment",
            }
    if any(is_own_comment(item) and marker in comment_body(item).splitlines() for item in existing_comments):
        return {"control_key": key_of(control), "commented": False, "action_id": action_id}
    if include_agent_catalog:
        body = "\n\n".join(filter(None, (body, render_agent_catalog(bot_registry()))))
    update_number = sum(1 for item in existing_comments if is_own_comment(item)) + 1
    footer = "### Possible next steps\n" + "\n".join(f"- {step.strip()}" for step in next_steps)
    heading = f"COORDINATOR: {OWN_COMMENT_PREFIX} - {comment_type} #{update_number}"
    receipt = f"{STEP_SETTINGS_MARKER} {json.dumps(step_changes, sort_keys=True)}\n" if step_changes else ""
    if compact:
        comment = f"{heading}\n\n{footer}\n\n{body}\n\n{receipt}{marker}"
    else:
        comment = f"{heading}\n\n{body}\n\n{footer}\n\n{COMMAND_HELP_FOOTER}\n\n{receipt}{marker}"
    call_write("jira_add_comment", {"issue_key": key_of(control), "comment": comment})
    return {"control_key": key_of(control), "commented": True, "action_id": action_id}


def report_events(request: dict, config: tuple[str, str, str]) -> dict:
    """Post idempotent Jira notices for human-ready work and reopened prerequisites."""
    control = checked_control(request["control_key"], config)
    _, assessment = fresh_assessment(control, config)
    current_plan = assessment["planner_plan"]
    control_labels = set(labels(control))
    if (
        "dev-bot-coordinator:active" not in control_labels
        or "dev-bot-coordinator:needs-plan" in control_labels
        or not current_plan["current"]
        or current_plan.get("questions")
        or not plan_was_applied(current_plan, comments(control))
    ):
        return {
            "status": "skipped", "reason": "no_active_approved_plan",
            "control_key": key_of(control), "notices": [], "notice_count": 0,
        }
    if assessment["gaps"]:
        raise ValueError("Cannot report plan events: " + "; ".join(assessment["gaps"]))

    notices: list[dict] = []

    def emit(event_type: str, event: dict, comment_type: str, body: str, next_step: str) -> None:
        identity = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        result = comment_control({
            "control_key": key_of(control),
            "action_id": f"event:{event_type}:{digest}",
            "comment_type": comment_type,
            "body": body,
            "next_steps": [next_step],
        }, config)
        notices.append({"event": event_type, "key": event["key"], **result})

    for event in assessment["dependency_risks"]:
        prerequisites = event.get("prerequisite_details") or []
        prerequisite_text = ", ".join(
            f"{item['key']} ({item['status']})" for item in prerequisites
        ) or ", ".join(event.get("incomplete_prerequisites") or [])
        external_prerequisites = event.get("external_prerequisites") or []
        if external_prerequisites:
            prerequisite_text += (
                "; external prerequisites: " + ", ".join(external_prerequisites)
            )
        emit(
            "dependency-risk",
            {
                "key": event["key"],
                "status": event["status"],
                "status_updated": event.get("status_updated", ""),
                "assignee_id": event.get("assignee_id", ""),
                "prerequisites": prerequisites,
                "external_prerequisites": event.get("external_prerequisites", []),
            },
            "Dependency risk",
            f"{event['key']} is {event['status']} while prerequisite work is incomplete: {prerequisite_text}. Recheck the dependency before continuing downstream work.",
            f"Confirm the current state of {prerequisite_text} and pause or resume {event['key']} accordingly.",
        )

    for event in assessment["human_ready"]:
        dependencies = ", ".join(event.get("dependencies") or []) or "none"
        owner = event.get("assignee_id") or "the assigned Jira owner"
        emit(
            "human-ready",
            {
                "key": event["key"],
                "owner": owner,
                "status": event["status"],
                "status_updated": event.get("status_updated", ""),
                "dependencies": event.get("dependencies", []),
                "prerequisite_history": event.get("prerequisite_history", []),
            },
            "Human ready",
            f"{event['key']} is ready for its human owner ({owner}). Status: {event['status']}. Dependencies: {dependencies}.",
            f"The owner of {event['key']} can start the approved work.",
        )
    return {"control_key": key_of(control), "notices": notices, "notice_count": len(notices)}


def archive_closed_control(control_key: str) -> dict:
    team = bot_team_config("rbac-project-coordinator")
    if control_key.split("-", 1)[0] != team["jira-project"]:
        raise ValueError("Control ticket project differs from the bot catalog")
    control = jira_call("jira_get_issue", {
        "issue_key": control_key, "fields": "status,labels,resolutiondate", "comment_limit": 0,
    })
    if (
        not isinstance(control, dict) or control.get("isError") or control.get("success") is False
        or key_of(control) != control_key
    ):
        raise RuntimeError("Could not verify the Jira control ticket before archiving")
    status = status_name(control).strip()
    result = {"control_key": control_key, "status": "archived"}
    if coordinator_trigger_label() not in labels(control) or status.casefold() not in {"done", "closed", "resolved"}:
        return {**result, "status": "skipped", "reason": "control_not_closed"}

    identity = {"external_key": control_key, "source_type": "jira"}
    closure = {"status": status, "resolved_at": value(control, "resolutiondate")}
    memory, cleanup = resolve_memory_tools()
    try:
        task = read_coordinator_task(control_key, memory)
        if task is None or task.get("status") == "archived":
            return {**result, "status": "skipped", "reason": "inactive_task"}
        if (task.get("metadata") or {}).get("coordinator_archive") == closure:
            # Retry an interrupted archive using an outcome already staged for this closure.
            archived = memory("task_remove", identity)
            if (
                isinstance(archived, dict) and archived.get("external_key") == control_key
                and archived.get("status") == "archived"
            ):
                return result
        else:
            marked = memory("task_update", {**identity, "metadata": {"coordinator_archive": closure}})
            if not isinstance(marked, dict) or (marked.get("metadata") or {}).get("coordinator_archive") != closure:
                raise RuntimeError("Bot Memory did not confirm the archive attempt")
        outcome = memory("task_outcome_report", {
            **identity,
            "artifacts": [],
            "evidence": [{
                "source": "jira",
                "reference": control_key,
                "resolution": "unknown",
                "disposition": status,
                "reason": f"Jira control ticket is {status}.",
            }],
            "notes": "Coordinator monitoring ended when the Jira control ticket closed.",
            "workflow": "project-coordinator",
            "reported_by": "workflow",
        })
        if (
            not isinstance(outcome, dict) or outcome.get("external_key") != control_key
            or not isinstance(outcome.get("outcome"), dict)
        ):
            raise RuntimeError("Bot Memory did not confirm the closed control's outcome report")
        archived = memory("task_remove", identity)
        if (
            not isinstance(archived, dict) or archived.get("external_key") != control_key
            or archived.get("status") != "archived"
        ):
            raise RuntimeError("Bot Memory did not confirm the closed control's archive")
        return result
    finally:
        cleanup()


def dispatch(request: dict) -> dict:
    control_key = request.get("control_key")
    if not isinstance(control_key, str) or not ISSUE_KEY_RE.fullmatch(control_key):
        raise ValueError("Invalid control issue key")
    action = request.get("action")
    if action == "archive-closed":
        return archive_closed_control(control_key)
    try:
        task = require_active_task(control_key)
    except InactiveCoordinatorTask:
        return {"status": "skipped", "control_key": control_key, "reason": "inactive_task"}
    config = require_config()
    if action == "reset":
        return reset_control(request, config, has_task=task is not None)
    if action == "placement":
        return placement.run(sys.modules[__name__], request, config)
    if action == "set-state":
        return set_state(request, config)
    if action == "approve-setup":
        return approve_setup(request, config)
    if action == "handoff":
        return handoff(request, config)
    if action == "label-review-prs":
        return label_review_prs(request, config)
    if action == "steps":
        return step_settings(request, config)
    if action == "status":
        return project_status(request, config)
    if action == "continue-plan":
        return project_status(request, config, continue_plan=True)
    if action == "list":
        return list_control(request, config)
    if action == "resolve-collect":
        return resolve_collect(request, config)
    if action == "resolve-publish":
        return resolve_publish(request, config)
    if action == "resolve-decision":
        return resolve_decision(request, config)
    if action == "parking-command":
        return parking_command(request, config)
    if action == "reopen-command":
        return reopen_command(request, config)
    if action == "triage-tickets":
        return triage_tickets(request, config)
    if action == "triage-planned":
        return triage_planned(request, config)
    if action == "sync-needs-info":
        return sync_needs_info(request, config)
    if action == "create-ticket":
        return create_ticket(request, config)
    if action == "create-tickets":
        return create_tickets(request, config)
    if action == "comment":
        return comment_control(request, config)
    if action == "report-events":
        return report_events(request, config)
    raise ValueError("Unknown coordinator action")


def record_coordinator_failure(control_key: object, operation: str, error: Exception) -> None:
    """Pause a control after a runtime failure and record the Jira notification."""
    from planner_task_document_state import ensure_task_record

    if not isinstance(control_key, str) or not ISSUE_KEY_RE.fullmatch(control_key):
        return
    try:
        task = require_active_task(control_key)
    except InactiveCoordinatorTask:
        return

    team = bot_team_config("rbac-project-coordinator")
    if control_key.split("-", 1)[0] != team["jira-project"]:
        return
    issue = jira_call("jira_get_issue", {
        "issue_key": control_key, "fields": "summary,parent,status,labels", "comment_limit": 0,
    })
    issue_available = isinstance(issue, dict) and not issue.get("isError") and issue.get("success") is not False
    if issue_available and (
        key_of(issue) != control_key or coordinator_trigger_label() not in labels(issue) or is_complete(issue)
    ):
        return
    if task is None:
        if not issue_available:
            raise RuntimeError("The control could not be verified in Jira and has no Bot Memory task")
        ensure_task_record(control_key, str(value(issue, "summary") or control_key), parent_key(issue))

    if isinstance(error, IncompleteJiraHistory):
        reason = (
            "Jira MCP did not return the complete comment history required by the Coordinator. "
            "The Coordinator limits this Jira MCP read to 50 comments."
        )
        recovery = (
            "Restore complete comment access and resume the task in Bot Memory, or close this control "
            "ticket and open a fresh one under the same Epic. Link the new ticket to this one."
        )
    else:
        reason = "The Coordinator encountered a runtime error. The run log contains the details."
        recovery = "Resolve the runtime error, then resume the task in Bot Memory."

    identity = {"external_key": control_key, "source_type": "jira"}
    failure = {"operation": operation, "error_type": type(error).__name__, "reason": reason}

    try:
        task = require_active_task(control_key)
    except InactiveCoordinatorTask:
        return
    if not task or task.get("status") not in {"in_progress", "pr_open", "pr_changes"}:
        return

    memory_call, cleanup = resolve_memory_tools()
    try:
        # Set status alone so an intervening dashboard pause keeps its reason.
        paused = memory_call("task_update", {**identity, "status": "paused"})
        if (
            not isinstance(paused, dict) or paused.get("external_key") != control_key
            or paused.get("source_type") != "jira" or paused.get("instance_id") != task["instance_id"]
            or paused.get("status") != "paused"
        ):
            raise RuntimeError("Bot Memory did not confirm the Coordinator task pause")
        if paused.get("paused_reason"):
            return
        try:
            receipt = call_write("jira_add_comment", {
                "issue_key": control_key,
                "comment": (
                    f"COORDINATOR: Coordinator runtime failure\n\n"
                    f"The Coordinator paused this task after a failure during {operation}.\n\n"
                    f"{reason}\n\n{recovery}"
                ),
            })
            comment_id = str(receipt.get("id") or "")
            if not comment_id:
                raise RuntimeError("Jira did not confirm the failure comment")
        except Exception as notice_error:
            memory_call("task_update", {
                **identity,
                "metadata": {"coordinator_failure": {
                    **failure, "jira_comment_id": None, "jira_notification": "unconfirmed",
                }},
            })
            raise RuntimeError("The task is paused. Jira did not confirm the failure comment") from notice_error
        saved = memory_call("task_update", {
            **identity,
            "metadata": {"coordinator_failure": {**failure, "jira_comment_id": comment_id}},
        })
        if not isinstance(saved, dict) or saved.get("external_key") != control_key:
            raise RuntimeError("The task is paused and the Jira comment was posted, but its receipt could not be saved")
    finally:
        cleanup()


def report_coordinator_failure(control_key: object, operation: str, error: Exception) -> None:
    try:
        record_coordinator_failure(control_key, operation, error)
    except Exception as reporting_error:
        print(json.dumps({"failure_report_error": str(reporting_error)}), file=sys.stderr)


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] != "--request-file":
        raise ValueError("Pass --request-file PATH")
    request = json.loads(Path(sys.argv[2]).read_text())
    if not isinstance(request, dict):
        raise ValueError("Request must be a JSON object")
    try:
        result = dispatch(request)
    except (ValueError, KeyError):
        # Invalid requests are handled through the ordinary command response.
        raise
    except Exception as error:
        action = request.get("action")
        operation = action if isinstance(action, str) and re.fullmatch(r"[a-z-]{1,32}", action) else "coordinator action"
        if operation != "archive-closed":
            report_coordinator_failure(request.get("control_key"), operation, error)
        raise
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        raise SystemExit(1) from error
    finally:
        jira_cleanup()
