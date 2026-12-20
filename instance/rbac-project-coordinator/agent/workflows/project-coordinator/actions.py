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

from resolver_intake import (
    _resolver_external_context,
    _resolver_manifest_from_preflight,
    resolve_collect,
)

from resolver_validation import (
    RESOLVE_ACTION_TYPES,
    _resolver_action_validation,
    _resolver_citation_is_verified,
    _resolver_comment_audit,
    validate_resolver_triage_verdicts,
)

from resolver_direct import (
    _direct_approved_snapshot_hash,
    _unparked_ticket_labels,
    apply_direct_resolver_answers,
    apply_direct_resolver_dependencies,
    apply_direct_resolver_parking,
    stored_coordinator_plan_digest,
)

from resolver_incremental import (
    incremental_resolver_plan_context,
)

from triage import (
    run_ticket_triage,
    triage_planned,
    triage_tickets,
)

from closure import (
    _configured_closed_statuses,
    _duplicate_transfer_dependents,
    _has_duplicate_link,
    _verified_merged_pr,
    apply_direct_resolver_closures,
    reopen_command,
)

from parking import (
    parking_command,
)

from resolver_records import (
    resolve_decision,
)

from resolver_report import (
    resolve_publish,
    verified_resolver_receipt,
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
    """Resolve a GitHub upstream from the shared agent catalog entry."""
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
    if open_epic_questions(planner_plan):
        raise ValueError("/coord create is blocked while an Epic-scoped Planner question is open; answer it and re-plan before creating tickets")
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

    # R-D9 / R-C3: parked proposals are never created.
    parked_proposal_ids = {
        str(entry.get("ticket_id") or "").upper()
        for entry in planner_plan.get("parking", []) if isinstance(entry, dict)
    }
    by_id = {}
    for planned in planner_plan.get("tickets", []):
        if not isinstance(planned, dict) or planned.get("action") != "create":
            continue
        proposal_id = str(planned.get("id") or "").upper()
        if proposal_id in parked_proposal_ids:
            continue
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
