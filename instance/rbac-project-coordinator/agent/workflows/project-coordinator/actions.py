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
from pathlib import Path

sys.path.insert(0, str(Path.cwd() / ".claude" / "skills"))
sys.path.insert(0, str(Path.cwd() / "presets" / "shared" / "preflight"))

from jira_mcp import jira_call, jira_cleanup  # noqa: E402
from coordinator_updates import (  # noqa: E402
    Update, append_updates, footer_parking_reasons, plan_updates, prague_timestamp,
    read_history, split_updates, strip_coordinator_updates, with_parking_reasons,
)
from coordinator_helpers import (  # noqa: E402
    AGENT_READY_LABEL,
    applied_plan_hashes,
    COORDINATOR_ROLE_PREFIX,
    coordinator_request_line,
    COORD_STATES,
    COMPLETED_TICKET_EDIT_ACTIONS,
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
    requires_placement,
    refinement_search_text,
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
    effective_resolve_settings,
    effective_step_settings,
    parse_step_changes,
    stage_agents,
    step_options,
    stored_agent_choices,
)
from coordinator_tables import (  # noqa: E402
    TABLE_BODY_LIMIT, bounded_table, catalog_team_step_rows, comment_units, dependency_graph,
    project_status_table, render_agent_catalog, table_cell, ticket_table,
)

import placement  # noqa: E402
from coordinator_parking import read_parking, save_parking  # noqa: E402
from parking import expected_parking  # noqa: E402
from planner_memory_tools import (  # noqa: E402
    InactiveCoordinatorTask,
    read_coordinator_task,
    require_active_task,
    resolve_memory_tools,
)

STATES = COORD_STATES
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
FULLSEND_TRIAGE_BATCH_SIZE = 10
TRIAGE_ANCHOR_LINK_RE = re.compile(r"\[([A-Z][A-Z0-9_]*-[1-9]\d*(?:#[\w-]+)?)\]\([^\n)]+\)")
TRIAGED_LABEL = "dev-bot-triaged"
FULLSEND_TRIAGE_SUCCESS = re.compile(r"^🤖\s+Finished Triage\s*·\s*✅\s+Success(?:\s*·|$)")
STEPS_RE = re.compile(r"/coord[ \t]+steps(?:[ \t]+(.+))?", re.IGNORECASE)
STEP_TEAM_RE = re.compile(r"team[ \t]+([A-Za-z0-9_][A-Za-z0-9_.-]*)[ \t]+(.+)", re.IGNORECASE)
STATUS_RE = re.compile(r"/coord[ \t]+status", re.IGNORECASE)
CONTINUE_PLAN_RE = re.compile(r"/coord[ \t]+plan[ \t]+continue", re.IGNORECASE)
ASK_RE = re.compile(r"/coord[ \t]+ask[ \t]+.+", re.IGNORECASE)
LIST_RE = re.compile(r"/coord[ \t]+agents", re.IGNORECASE)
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

- /coord status — show project steps, Epic tickets, and their dependencies. You can also ask about progress, blockers, or next steps in plain language.
- /coord plan continue — check project status and start eligible tickets from the approved plan when their agents have capacity.
- /coord reset — clear saved Coordinator state for this control ticket so the next plan starts fresh.
- /coord ask <question> — ask about this Epic, its tickets, plan, blockers, or next steps.
- /coord triage all or /coord triage RHCLOUD-123,RHCLOUD-456 — check existing Epic child tickets for unclear scope, acceptance criteria, ownership, or dependencies before approval.
- /coord triage all using fullsend-triage — use Fullsend for eligible tickets when it is available in the shared catalog.
- /coord complete — after verification, move the parent and control ticket to Release Pending.

**Jira · Agent settings**

- /coord steps — show this control ticket's Triage, Review, and Verify settings and the Team-specific update commands.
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
    issue: dict | None = None,
) -> dict:
    if not ISSUE_KEY_RE.fullmatch(control_key):
        raise ValueError("Invalid control issue key")
    control = issue if issue is not None else get_issue(control_key)
    if key_of(control) != control_key:
        raise ValueError("Control ticket response does not match the requested key")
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


def checked_child(control: dict, ticket_key: str, control_label: str, *, team_field: str | None = None,
                  issue: dict | None = None) -> dict:
    if not ISSUE_KEY_RE.fullmatch(ticket_key):
        raise ValueError("Invalid child issue key")
    child = issue if issue is not None else get_issue(ticket_key)
    if key_of(child) != ticket_key:
        raise ValueError("Child ticket response does not match the requested key")
    if parent_key(child) != parent_key(control):
        raise ValueError("Ticket is not a direct child of the control ticket's parent")
    if ticket_key == key_of(control) or is_control_ticket(child, control_label):
        raise ValueError("Control ticket cannot be an implementation ticket")
    if team_field and (selected := team_id(control, team_field)) and team_id(child, team_field) != selected:
        raise ValueError("Ticket is outside the control ticket's Jira Team")
    return child


def has_active_team_control(
    siblings: list[dict], control: dict, team_field_id: str, control_label: str,
) -> bool:
    control_team_id = team_id(control, team_field_id)
    return any(
        key_of(issue) != key_of(control)
        and parent_key(issue) == parent_key(control)
        and control_label in labels(issue)
        and (
            (placement.enabled() and (not control_team_id or team_id(issue, team_field_id) in {"", control_team_id}))
            or (not placement.enabled() and team_id(issue, team_field_id) == control_team_id)
        )
        and not is_complete(issue)
        for issue in siblings
    )


def call_write(tool: str, arguments: dict) -> dict:
    result = jira_call(tool, arguments)
    if not isinstance(result, dict) or result.get("isError") or result.get("success") is False:
        raise RuntimeError(f"{tool} failed: {result}")
    return result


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
    if route.get("team_id") != team_id(child, team_field_id):
        route = {}
    if assignment.get("lane") != "agent" or (not route and not agent):
        return {}
    if not route or agent != route["agent"]:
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
    """Resolve the configured upstream GitHub repository."""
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


def set_labels(issue_key: str, new_labels: list[str]) -> None:
    call_write("jira_update_issue", {"issue_key": issue_key, "fields": json.dumps({"labels": sorted(set(new_labels))})})
    actual = set(labels(get_issue(issue_key)))
    if actual != set(new_labels):
        raise RuntimeError(f"Label update not verified for {issue_key}")


def dispatch_jira_comment(
    ticket_key: str, command: str, required_labels: list[str], *, triage_request: str | None = None,
    issue: dict | None = None,
) -> bool:
    issue = issue if issue is not None else get_issue(ticket_key)
    intent_prefix = "Coordinator triage request: "
    intent = f"{intent_prefix}{triage_request} {command}" if triage_request else None
    last_intent = None
    for item in comments(issue):
        body = comment_body(item).strip()
        if intent and body.startswith(intent_prefix) and is_bot_authored(item):
            last_intent = TRIAGE_ANCHOR_LINK_RE.sub(r"\1", body).replace(r"\#", "#")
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
    current = get_issue(blocked_key)
    blockers, _ = linked_issues(current)
    if blocker_key in blockers or is_complete(current) or is_complete(get_issue(blocker_key)):
        return False
    call_write("jira_create_issue_link", {
        "link_type": "Blocks",
        "inward_issue_key": blocker_key,
        "outward_issue_key": blocked_key,
    })
    updated_blockers, _ = linked_issues(get_issue(blocked_key))
    if blocker_key not in updated_blockers:
        raise RuntimeError(f"Jira dependency link {blocker_key} blocks {blocked_key} was not verified")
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
    return strip_coordinator_updates(str(value(projected, "description") or "")).strip()


def matches_planned_description(issue: dict, planned: str) -> bool:
    actual = strip_coordinator_updates(str(value(issue, "description") or "")).strip()
    planned = strip_coordinator_updates(planned).strip()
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


def managed_description(issue: dict) -> str:
    return comment_body({"body": value(issue, "description")}, preserve_hard_breaks=True)


def verify_managed_updates(issue: dict, refs: set[str]) -> None:
    if refs and not refs <= read_history(split_updates(managed_description(issue))[1]).refs:
        raise RuntimeError(f"Coordinator updates were not verified for {key_of(issue)}")


def append_ticket_updates(control: dict, issue: dict, entries: list[Update], notes: list[str]) -> None:
    description = managed_description(issue)
    updated, refs, note = append_updates(description, description, entries, str(control.get("browse_url") or ""))
    if note:
        notes.append(f"{key_of(issue)} · {note}")
    if updated == description:
        return
    call_write("jira_update_issue", {
        "issue_key": key_of(issue), "fields": json.dumps({"description": updated}),
    })
    verify_managed_updates(get_issue(key_of(issue)), refs)


def write_ticket_parking(control: dict, issue: dict, plan_version: int, reasons: list[dict],
                         source: dict, notes: list[str], *, active: bool) -> None:
    """Persist and verify a parked or unparked ticket, including retry state."""
    ticket_key = key_of(issue)
    comment_id = str(source.get("id") or "")
    author = jira_author_id(source)
    if not comment_id or not author:
        raise ValueError("Parking needs an attributable Jira source comment")
    save_parking(control, ticket_key, plan_version, reasons, comment_id, author, active=active)
    action = f"{'parked' if active else 'unparked'}-{comment_id}"
    update = Update(
        plan_version, action, prague_timestamp(source.get("created")),
        "Ticket parked" if active else "Ticket unparked",
        impact="Parking reasons recorded below" if active else "Parking reasons resolved",
        comment=comment_id, author=author,
    )
    description = managed_description(issue)
    updated, refs, note = append_updates(description, description, [update], str(control.get("browse_url") or ""))
    if note:
        notes.append(f"{ticket_key} · {note}")
    updated = with_parking_reasons(updated, reasons if active else [])
    if updated != description:
        call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps({"description": updated})})
    refreshed = get_issue(ticket_key)
    verify_managed_updates(refreshed, refs)
    actual = footer_parking_reasons(managed_description(refreshed))
    if actual != (reasons if active else None):
        raise RuntimeError(f"Parking reasons were not verified for {ticket_key}")
    issue_labels = set(labels(refreshed))
    updated_labels = issue_labels | {"dev-bot-unclarified"} if active else issue_labels - {"dev-bot-unclarified"}
    if issue_labels != updated_labels:
        set_labels(ticket_key, sorted(updated_labels))


def update_planned_ticket(
    control: dict, ticket_key: str, ticket: dict, source: dict, control_label: str,
    *, entries: list[Update] | None = None, notes: list[str] | None = None,
) -> bool:
    """Apply an approved refinement to an existing ticket's title and scope."""
    issue = checked_child(control, ticket_key, control_label)
    require_open_for_plan_edit(issue, ticket["action"])
    summary = str(ticket.get("summary") or "").strip()
    description = str(ticket.get("description") or "").strip()
    if not summary or not description:
        raise ValueError(f"{ticket_key} refinement needs a summary and description")
    current_summary = str(value(issue, "summary") or "").strip()
    existing_description = managed_description(issue)
    current_description = strip_coordinator_updates(existing_description).strip()
    already_refined = current_summary == summary and matches_planned_description(issue, description)
    updated, refs, note = append_updates(
        current_description if already_refined else description,
        existing_description, entries or [], str(control.get("browse_url") or ""),
    )
    if note and notes is not None:
        notes.append(f"{ticket_key} · {note}")
    if already_refined and updated.strip() == existing_description.strip():
        return False
    original_summary = str(source.get("summary") or "").strip()
    original_description = strip_coordinator_updates(str(source.get("description") or "")).strip()
    if not already_refined and current_summary != original_summary:
        raise ValueError(f"{ticket_key} changed while applying the approved refinement")
    if (not already_refined and current_description != original_description
            and refinement_search_description(issue) != original_description):
        raise ValueError(f"{ticket_key} changed while applying the approved refinement")
    call_write("jira_update_issue", {
        "issue_key": ticket_key,
        "fields": json.dumps({"summary": summary, "description": updated}),
    })
    refreshed = get_issue(ticket_key)
    if str(value(refreshed, "summary") or "").strip() != summary:
        raise RuntimeError(f"Updated summary was not verified for {ticket_key}")
    if (not matches_planned_description(refreshed, description)
            and refinement_search_description(refreshed) != refinement_search_text(description)):
        raise RuntimeError(f"Updated description was not verified for {ticket_key}")
    verify_managed_updates(refreshed, refs)
    return True


def remove_ticket_from_epic(ticket_key: str, expected_parent: str) -> bool:
    """Remove an approved out-of-scope issue from the Epic without deleting it."""
    issue = get_issue(ticket_key)
    if parent_key(issue) != expected_parent:
        return False
    require_open_for_plan_edit(issue, "remove_from_epic")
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
    # A historical ticket-list request must not invalidate a pending Jira write.
    if re.fullmatch(r"/coord[ \t]+tickets", first, re.IGNORECASE):
        return False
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
    diff_ids = {
        str(item.get("id")) for item in planner_plan.get("diff", [])
        if isinstance(item, dict) and re.fullmatch(r"D[1-9][0-9]*", str(item.get("id") or ""))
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
            unknown = chosen - diff_ids
            if unknown:
                raise ValueError("Approval references unknown change IDs: " + ", ".join(sorted(unknown)))
            approvals.update(chosen)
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
        if assessment["planner_plan"].get("parking"):
            raise ValueError("Parked tickets must be resolved before project completion")
        if assessment["gaps"] or any(
            not is_complete(child) for child in children if key_of(child) not in excluded
        ):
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


def fresh_assessment(
    control: dict, config: tuple[str, str, str], *, siblings: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    control_label, team_field_id, implementation_label = config
    control_team_id = team_id(control, team_field_id)
    configured_team_id = bot_team_config("rbac-project-coordinator")["jira_team_id"]
    if not placement.enabled() and control_team_id != configured_team_id:
        raise ValueError("Control ticket Team ID differs from the bot catalog")
    if siblings is None:
        siblings = search_all(f'parent = "{parent_key(control)}" ORDER BY key ASC')
    children = implementation_children(
        siblings, control, team_field_id, control_label, team_scoped=placement.enabled(),
    )
    repositories = set(load_project_repos())
    planner_plan = current_planner_plan(control, children, team_field_id, repositories)
    excluded = set(planner_plan.get("excluded_ticket_keys", [])) if (
        planner_plan.get("current") and planner_plan.get("application_started") and not has_epic_questions(planner_plan)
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
        prerequisite_children=tuple(implementation_children(
            siblings, control, team_field_id, control_label, team_scoped=False,
        )) if placement.enabled() and control_team_id else (),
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
            review_children = [child for child in children if is_planning_ticket(child)]
            current_hash = ticket_plan_digest(planner_ticket_snapshot(review_children, config[1]))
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
        children = review_children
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
    criteria = {
        question["criterion_id"] for question in questions
        if question.get("criterion_id") and question.get("scope", "epic") != "tickets"
    }
    keys.update(
        str(ticket.get("id")) for ticket in plan.get("tickets", [])
        if isinstance(ticket, dict) and criteria.intersection(ticket.get("criterion_ids") or [])
    )
    return keys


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


def continuation_matches_approval(control_key: str, children: list[dict], live_snapshot: dict, receipts: set[str]) -> bool:
    """Check unfinished work against an approved snapshot and allow completed-ticket progress."""
    completed = {key_of(child) for child in children if is_complete(child)}
    if not receipts or not completed:
        return False
    task = require_active_task(control_key)
    metadata = (task or {}).get("metadata") or {}
    # Older workflows saved the latest snapshot under plan_snapshot. It may
    # serve as the approved baseline only when a Jira receipt authenticates it.
    for baseline in (metadata.get("approved_plan_snapshot"), metadata.get("plan_snapshot")):
        if not isinstance(baseline, dict) or ticket_plan_digest(baseline) not in receipts:
            continue
        if baseline.keys() != live_snapshot.keys():
            continue
        comparable = dict(live_snapshot)
        for key in completed & comparable.keys():
            comparable[key] = {
                **comparable[key],
                "summary": baseline[key]["summary"],
                "assignee": baseline[key]["assignee"],
            }
        if comparable == baseline:
            return True
    return False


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
    if has_epic_questions(planner_plan):
        raise ValueError("Blocking planner questions must be resolved before implementation handoff")
    if not approved_plan:
        if "dev-bot-coordinator:active" not in control_states or not planner_plan.get("application_started"):
            raise ValueError("Handoff requires an active project with an approved planner package")
        expected_snapshot_hash = request.get("approved_plan_snapshot_hash")
        live_snapshot = ticket_plan_snapshot(children, team_field_id, implementation_label, planner_plan=planner_plan)
        actual_snapshot_hash = ticket_plan_digest(live_snapshot)
        if expected_snapshot_hash != actual_snapshot_hash:
            raise ValueError("Plan inputs changed after approval; refresh the PLANNER plan and request approval")
        applied_hashes = applied_plan_hashes(control_comments, planner_plan["plan_digest"])
        if actual_snapshot_hash not in applied_hashes and not (
            continuing_plan and continuation_matches_approval(key_of(control), children, live_snapshot, applied_hashes)
        ):
            raise ValueError("The current ticket snapshot has no verified coordinator approval. Run /coord plan and approve the refreshed plan.")
    ticket_key = request["ticket_key"]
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
        control, ticket_key, config[0], team_field=team_field_id if placement.enabled() else None,
    )
    if "dev-bot-unclarified" in labels(child):
        raise ValueError(f"{ticket_key} is parked and cannot be handed off")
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
        current_plan = current_assessment["planner_plan"]
        current_snapshot_hash = ticket_plan_digest(
            ticket_plan_snapshot(
                current_children, team_field_id, implementation_label,
                planner_plan=current_plan,
            )
        )
        if current_snapshot_hash != expected_snapshot_hash:
            raise ValueError("Plan inputs changed during handoff validation; refresh the PLANNER plan and request approval")
        if (
            not current_plan["current"] or current_plan["plan_digest"] != planner_plan["plan_digest"]
            or ticket_key not in {item["key"] for item in current_assessment["ready"]}
        ):
            raise ValueError(f"{ticket_key} is no longer ready under the approved plan")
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
    child = checked_child(control, ticket_key, control_label)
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
    title_marker = re.compile(rf"(?<![A-Za-z0-9])\[{re.escape(ticket_key)}\](?![A-Za-z0-9])", re.IGNORECASE)
    bot_login = os.environ.get("GH_USER_NAME", "").strip().casefold()
    followup_bot_logins = {"platex-rehor-bot", bot_login}
    for repo_name in sorted(selected_repos or allowed_repos):
        delegated_route = delegations.get(repo_name)
        if delegated_route and delegated_route["team_id"] == team_id(child, team_field_id):
            continue
        try:
            repo_config = project_repos.get(repo_name)
            if not isinstance(repo_config, dict):
                raise ValueError(f"Repository {repo_name} is missing from the shared agent catalog")
            if repo_config.get("host") == "gitlab":
                continue
            upstream = github_repo(repo_config)
            prs = json.loads(run_gh([
                "pr", "list", "--repo", upstream, "--state", "open", "--limit", "1000",
                "--json", "number,title,labels,author",
            ]))
            if not isinstance(prs, list):
                raise RuntimeError(f"gh pr list returned an invalid list for {upstream}")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            repository_errors[repo_name] = str(error)
            continue
        followup_label = pr_followup_label_for(repo_name) if code_review else None
        for pr in prs:
            if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
                continue
            if not title_marker.search(str(pr.get("title") or "")):
                continue
            entry = {"repo": upstream, "number": pr["number"], "url": f"https://github.com/{upstream}/pull/{pr['number']}"}
            author = pr.get("author")
            raw_login = author.get("login") if isinstance(author, dict) else None
            login = raw_login.strip().casefold() if isinstance(raw_login, str) else ""
            is_bot = (
                login in followup_bot_logins
                or login.endswith("[bot]")
                or (isinstance(author, dict) and author.get("is_bot") is True)
            )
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
                        if dispatch_github_comment(upstream, pr["number"], review_command):
                            reviews_requested.append({**entry, "agent": agent, "command": review_command})
                    except (OSError, RuntimeError, ValueError) as error:
                        review_failures.append({**entry, "agent": agent, "error": str(error)})
            if not desired:
                continue
            current = pr.get("labels") or []
            current_names = {
                item.get("name") for item in current
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
            missing = sorted(desired - current_names)
            if not missing:
                already_labeled.append(entry)
                continue
            try:
                run_gh([
                    "pr", "edit", str(pr["number"]), "--repo", upstream,
                    "--add-label", ",".join(missing),
                ])
                verified = json.loads(run_gh([
                    "pr", "view", str(pr["number"]), "--repo", upstream, "--json", "labels",
                ]))
                verified_names = {
                    item.get("name") for item in verified.get("labels", [])
                    if isinstance(item, dict) and isinstance(item.get("name"), str)
                } if isinstance(verified, dict) else set()
                if not set(missing) <= verified_names:
                    raise RuntimeError(f"PR label update was not verified for {upstream}#{pr['number']}")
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
    resolve_settings = effective_resolve_settings(control, changes=changes, request_id=int(comment_id))
    rows = ["| Step | Team | Current setting | Available settings | Trigger |",
            "| --- | --- | --- | --- | --- |"]
    for stage, available in options.items():
        value = settings[stage]
        agents = available.get(value, ())
        current = value if stage == "triage-mode" else (
            f"{value} ({', '.join(agents)})" if agents else "Unavailable"
        )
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
        step_name = {"triage-mode": "Triage", "triage": "Triage agent"}.get(stage, stage.capitalize())
        rows.append(
            f"| {step_name} | {team} | {table_cell(current)} | "
            f"{', '.join(available) or '—'} | {table_cell(', '.join(triggers)) or '—'} |"
        )
    for stage, title, available in (
        ("resolve-answers", "Resolve answers", "auto-factual, confirm-all"),
        ("resolve-after-triage", "Resolve after triage", "true, false"),
        ("resolve-on-unblock", "Resolve on unblock", "true, false"),
        ("resolve-on-comments", "Resolve on comments", "true, false"),
        ("resolve-comment-limit", "Resolve comment limits", "control epic child external total"),
    ):
        rows.append(f"| {title} | {team} | {table_cell(resolve_settings[stage])} | {available} | /coord resolve |")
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
    return {**result, "settings": settings, "resolve_settings": resolve_settings,
            "available_settings": {key: list(values) for key, values in options.items()}}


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

    siblings = None if continue_plan else search_all(f'parent = "{parent_key(control)}" ORDER BY key ASC')
    children, assessment = fresh_assessment(control, config, siblings=siblings)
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
        if plan_pending or has_epic_questions(planned) or is_complete(control) or "dev-bot-coordinator:active" not in labels(control):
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
    release_pending = is_complete(control) or (
        not plan_pending and not planned.get("parking") and bool(children)
        and all(is_complete(child) for child in work)
    )
    release_done = is_complete(control) and status_name(control).strip().casefold() != "release pending"
    if placement_needed and not (drafting or planned["current"]):
        next_step = "Confirm the missing Jira assignments, then post /coord placement status."
    elif needs_info or questions:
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
        limit=TABLE_BODY_LIMIT if continue_plan else 9_000,
    )
    if planned.get("parking"):
        body += "\n\n**Parked tickets**\n\n" + parked_status_table(control, planned, children)
    resolve_settings = effective_resolve_settings(control)
    body += "\n\n**Resolve settings**\n\n" + "\n".join(
        f"- {name.removeprefix('resolve-')}: {value}" for name, value in resolve_settings.items()
    )
    if siblings is not None:
        epic_tickets = implementation_children(siblings, control, config[1], config[0], team_scoped=False)
        graph = dependency_graph(epic_tickets, limit=9_000)
        heading = "\n\n**Epic tickets**\n\n"
        dependencies = "\n\n**Ticket dependencies**\n\n" + graph
        limit = TABLE_BODY_LIMIT - comment_units(body + heading + dependencies)
        body += heading + ticket_table(epic_tickets, limit=limit) + dependencies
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
    """Post the current agent catalog for a human request."""
    control = checked_control(request["control_key"], config, require_parent=False)
    comment_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9]\d*", comment_id):
        raise ValueError("A valid request_comment_id is required")
    request_comment(
        control, comment_id, LIST_RE, requirement="an explicit /coord agents request",
        single_line=True,
    )
    return comment_control({
        "control_key": key_of(control),
        "action_id": f"list-agents-{comment_id}",
        "comment_type": "Agent catalog",
        "include_agent_catalog": True,
        "next_steps": ["Use the agent options in the published plan to see which agents can work on this Epic."],
    }, config)


def bulk_triage_eligible(issue: dict) -> bool:
    status = status_name(issue).strip().casefold()
    return (not is_complete(issue) and status not in REVIEW_STATUSES | {"in progress"}
            and TRIAGED_LABEL not in labels(issue))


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
    select_all = selector.casefold() == "all"
    parent = parent_key(control)
    siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
    children = implementation_children(siblings, control, config[1], config[0], team_scoped=select_all)
    by_key = {key_of(child): child for child in children}
    if select_all:
        selected = sorted(key for key, child in by_key.items() if bulk_triage_eligible(child))
    else:
        selected = list(dict.fromkeys(key.strip().upper() for key in selector.split(",")))
        outside = sorted(set(selected) - by_key.keys())
        if outside:
            raise ValueError(f"Triage selection is outside the Epic's direct child tickets: {', '.join(outside)}")
    catalog = bot_registry()
    options = step_options(catalog)
    settings, _ = effective_step_settings(control, options)
    (selected_agent,) = options["triage"][settings["triage"]]
    agent = (requested_agent or selected_agent).lower()
    result = run_ticket_triage(
        control, config, catalog, children, selected, agent, comment_id,
        batch_all=select_all,
    )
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
    batch_all: bool = False,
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
    routes = []
    skipped = []
    for key in selected:
        repos = {label[5:] for label in labels(by_key[key]) if is_plan_repo_label(label)}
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
        routes.append((key, trigger, repo_labels))
    if batch_all:
        return run_triage_batch(control, config, result, request_id, routes, skipped)
    queued, failures = dispatch_triage_routes(key_of(control), request_id, routes)
    return {**result, "queued": queued, "skipped": skipped + failures}


def dispatch_triage_routes(
    control_key: str, request_id: str, routes: list[tuple[str, str, list[str]]], *,
    control: dict | None = None, config: tuple[str, str, str] | None = None,
) -> tuple[list[dict], list[dict]]:
    queued = []
    skipped = []
    result_author = os.getenv("FABRIC_FULLSEND_JIRA_ACCOUNT_ID", "").strip()
    for key, trigger, repo_labels in routes:
        try:
            issue = None
            if control is not None and config is not None:
                issue = get_issue(key)
                if not bulk_triage_eligible(issue) or not implementation_children([issue], control, config[1], config[0]):
                    skipped.append({"key": key, "reason": "Ticket is no longer eligible for bulk triage"})
                    continue
                if result_author and any(
                    jira_author_id(item) == result_author and FULLSEND_TRIAGE_SUCCESS.match(comment_body(item).lstrip())
                    for item in comments(issue)
                ):
                    skipped.append({"key": key, "reason": "Fullsend already completed triage"})
                    continue
            triggered = dispatch_jira_comment(
                key, trigger, repo_labels, triage_request=f"{control_key}#{request_id}", issue=issue,
            )
        except (OSError, RuntimeError, ValueError) as error:
            skipped.append({"key": key, "reason": str(error)})
        else:
            queued.append({"key": key, "triggered": triggered})
    return queued, skipped


def run_triage_batch(
    control: dict, config: tuple[str, str, str], result: dict, request_id: str,
    routes: list[tuple[str, str, list[str]]], skipped: list[dict],
) -> dict:
    """Queue one batch and use Jira receipts to resume an interrupted all-ticket request."""
    control_key = key_of(control)
    receipts = {
        line.removeprefix("Coordinator action: ")
        for item in comments(control) if is_own_comment(item)
        for line in comment_body(item).splitlines() if line.startswith("Coordinator action: ")
    }
    final_receipt = f"triage-{request_id}"
    if final_receipt in receipts:
        return {**result, "status": "completed", "action_id": final_receipt}
    batches = [routes[start:start + FULLSEND_TRIAGE_BATCH_SIZE]
               for start in range(0, len(routes), FULLSEND_TRIAGE_BATCH_SIZE)]
    pending = []
    for number, batch in enumerate(batches, 1):
        digest = hashlib.sha256(json.dumps(batch, sort_keys=True).encode()).hexdigest()[:16]
        batch_id = f"triage-batch-{request_id}-{digest}"
        if f"{batch_id}-done" not in receipts:
            pending.append((number, batch_id, batch))
    if pending:
        number, batch_id, batch = pending[0]
        comment_control({
            "control_key": control_key,
            "action_id": f"{batch_id}-start",
            "comment_type": "Triage batch starting",
            "body": f"Starting Fullsend batch {number} of {len(batches)} · " + ", ".join(key for key, _, _ in batch),
            "next_steps": ["The Coordinator will queue this batch and continue with the remaining tickets."],
        }, config, compact=True)
        queued, failures = dispatch_triage_routes(control_key, request_id, batch, control=control, config=config)
        details = [f"Queued in batch {number} · " + (", ".join(item["key"] for item in queued) or "None")]
        details.extend(f"- {item['key']} · {item['reason']}" for item in failures)
        remaining = len(pending) - 1
        comment_control({
            "control_key": control_key,
            "action_id": f"{batch_id}-done",
            "comment_type": "Triage batch progress",
            "body": "\n\n".join(details),
            "next_steps": ["Fullsend results will appear on the child tickets."],
        }, config, compact=True)
        if remaining:
            return {**result, "status": "batch_pending", "queued": queued, "remaining_batches": remaining}
    return {**result, "status": "completed", **comment_control({
        "control_key": control_key,
        "action_id": final_receipt,
        "comment_type": "Triage",
        "body": f"Fullsend dispatch processed {len(routes)} eligible tickets in {len(batches)} batches. "
                f"Repository checks skipped {len(skipped)} tickets. See the batch updates for dispatch results.",
        "next_steps": ["Review the Fullsend results on the child tickets."],
    }, config, compact=True)}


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


def has_epic_questions(plan: dict) -> bool:
    return any(question.get("scope", "epic") != "tickets" for question in plan.get("questions", []))


def parked_status_table(control: dict, plan: dict, children: list[dict]) -> str:
    """Show recorded reasons and re-read blocker statuses for parked work."""
    children_by_key = {key_of(child): child for child in children}
    rows = ["| Ticket | Parking reasons |", "| --- | --- |"]
    for entry in plan.get("parking", []):
        key = entry["key"]
        reasons = entry["reasons"]
        if key in children_by_key and "dev-bot-unclarified" in labels(children_by_key[key]):
            saved = read_parking(control, key)
            if saved and saved["data"]["active"]:
                reasons = saved["data"]["reasons"]
            elif not saved:
                reasons = footer_parking_reasons(managed_description(children_by_key[key])) or []
        details = []
        for reason in reasons:
            kind = reason["type"]
            if kind == "question":
                details.append("Questions " + ", ".join(reason["question_ids"]))
            elif kind == "external_dependency":
                blocker = reason["blocker"]
                try:
                    current_status = status_name(get_issue(blocker)) or "status unavailable"
                except RuntimeError:
                    current_status = "status unavailable"
                details.append(f"Blocked by {blocker} ({current_status})")
            elif kind == "dependent_of":
                details.append("Depends on parked " + ", ".join(reason["ancestors"]))
            elif kind == "no_implementation_agent":
                details.append(f"No implementation agent for {reason['repository']} and Team {reason['team']}")
            elif kind == "manual":
                details.append(str(reason.get("reason") or "Manually parked"))
        rows.append(f"| {table_cell(key)} | {table_cell('; '.join(details) or 'Reasons unavailable')} |")
    return bounded_table(rows, "parked tickets")


def verify_live_parking(control: dict, plan: dict, children: list[dict], siblings: list[dict],
                        team_field_id: str) -> None:
    """Recompute the approved parking set from live Jira and catalog data."""
    if plan.get("parking_inputs") is None:
        if any(question.get("scope") == "tickets" for question in plan.get("questions", [])):
            raise ValueError("Ticket-scoped questions require verified parking inputs")
        return
    by_key = {key_of(issue): issue for issue in children}
    siblings_by_key = {key_of(issue): issue for issue in siblings}
    planned = {
        ticket["id"] for ticket in plan.get("tickets", [])
        if isinstance(ticket, dict) and ticket.get("id") in by_key
    }
    blocker_keys = set().union(*(linked_issues(by_key[key])[0] for key in planned))
    blockers_by_key = {key: siblings_by_key[key] for key in blocker_keys if key in siblings_by_key}
    for key in sorted(blocker_keys - blockers_by_key.keys()):
        blockers_by_key[key] = get_issue(key)
    manual = {}
    for key in planned:
        issue = by_key[key]
        if "dev-bot-unclarified" not in labels(issue):
            continue
        saved = read_parking(control, key)
        if saved:
            if not saved["data"]["active"]:
                raise ValueError(f"{key} has a parked label but its parking record is closed")
            reasons = saved["data"]["reasons"]
        else:
            reasons = footer_parking_reasons(managed_description(issue))
            if not reasons:
                raise ValueError(f"{key} has no recoverable parking reasons")
        manual[key] = [{field: value for field, value in reason.items() if field != "type"}
                       for reason in reasons if reason.get("type") == "manual"]
    implementation = implementation_bot()
    native_repos = set(load_project_repos()) & coordinator_repositories() & {
        repo["name"] for repo in implementation["repositories"]
    }
    control_team = bot_team_config("rbac-project-coordinator")["jira_team_id"]
    delegations = delegated_implementations()
    routes = {(control_team, repo) for repo in native_repos}
    routes.update((route["team_id"], repo) for repo, route in delegations.items())
    inputs = {
        "blockers": {
            key: [{"key": blocker, "status": status_name(blockers_by_key[blocker]),
                   "in_epic": blocker in siblings_by_key}
                  for blocker in sorted(linked_issues(by_key[key])[0])]
            for key in planned
        },
        "tickets": {
            key: {"team_id": team_id(by_key[key], team_field_id),
                  "assignee": is_assigned(value(by_key[key], "assignee"))}
            for key in planned
        },
        "manual": manual,
        "routes": [{"team": owner, "repository": repo} for owner, repo in sorted(routes)],
    }
    if expected_parking(plan, inputs) != plan.get("parking", []):
        raise ValueError("Parking reasons changed since the plan was published; refresh the plan before approval")


def approve_setup(request: dict, config: tuple[str, str, str]) -> dict:
    """Apply the approved setup and hand off eligible tickets in its first phase."""
    from planner_memory_tools import persist_approved_snapshot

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
    children = implementation_children(
        siblings, control, team_field_id, control_label, team_scoped=placement.enabled(),
    )
    if has_active_team_control(siblings, control, team_field_id, control_label):
        raise ValueError("Parent has multiple active Coordinator control tickets")
    planner_plan = current_planner_plan(control, children, team_field_id, repo_names)
    if not planner_plan["current"]:
        raise ValueError("No current PLANNER technical plan covers the current Jira tickets")
    if "dev-bot-coordinator:active" in labels(control) and plan_was_applied(planner_plan, comments(control)):
        raise ValueError("This plan has already been applied to the active project")
    if placement.enabled() and not planner_plan.get("placement_required"):
        raise ValueError("Start /coord plan to confirm child placement before applying this plan")
    if has_epic_questions(planner_plan):
        raise ValueError("Blocking planner questions must be answered and incorporated in a new plan before approval")
    parked = set(planner_plan.get("parked_ticket_keys", []))
    verify_live_parking(control, planner_plan, children, siblings, team_field_id)
    approved_diff_ids, remaining_diff_ids = approved_diff_selection(control, comment_id, planner_plan)
    parked_diff_ids = {
        entry["id"] for entry in planner_plan.get("diff", [])
        if entry.get("ticket_id") in parked
    }
    remaining_diff_ids -= parked_diff_ids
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
    child_keys = {key_of(child) for child in children}
    for planned in planner_plan.get("tickets", []):
        if isinstance(planned, dict) and planned.get("id") in child_keys - parked:
            action = planned.get("action")
            if action in COMPLETED_TICKET_EDIT_ACTIONS:
                child = checked_child(control, planned["id"], control_label)
                require_open_for_plan_edit(child, action)
    choices = approval_choices(control, comment_id, planner_plan["comment_id"], APPROVAL_RE, coordinator_request_line)
    catalog = bot_registry()
    delegations = delegated_implementations()
    proposed_teams = {
        planned["id"]: proposal_team(control, {**planned, **planned["routing"]}, team_field_id)
        for planned in planner_plan["tickets"]
        if placement.enabled() and planned.get("action") == "create" and planned["id"] not in parked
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
                if key in removed or is_complete(children_by_key.get(key, {})) or (
                    assignment.get("lane") == "human" and not assignment.get("repository")
                ) or (stage == "implementation" and (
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
    if parked:
        source = next((item for item in comments(control) if str(item.get("id") or "") == comment_id), None)
        if source is None:
            raise ValueError("Parking approval source comment is missing")
        parking_by_key = {entry["key"]: entry["reasons"] for entry in planner_plan["parking"]}
        for key in sorted(parked & child_keys):
            child = checked_child(control, key, control_label)
            write_ticket_parking(control, child, planner_plan["plan_version"], parking_by_key[key], source, [], active=True)
    created_tickets = []
    previous_dod = {}
    for child in children:
        for item in reversed(comments(child)):
            body = comment_body(item)
            if body.startswith("Coordinator plan v") and ": Definition of Done" in body.split("\n", 1)[0]:
                previous_dod[key_of(child)] = body.partition("\n\n")[2].partition("\n\nVerification\n")[0].strip()
                break
    updates = plan_updates(
        planner_plan, comments(control), comment_id,
        completed={key_of(child) for child in children if is_complete(child)}, previous_dod=previous_dod,
    )
    updates_processed = set()
    update_notes: list[str] = []
    if direct_plan_approval:
        parent_issue = get_issue(parent)
        for planned in planner_plan.get("tickets", []):
            if not isinstance(planned, dict):
                continue
            proposal_id = str(planned.get("id") or "")
            if proposal_id in parked:
                continue
            action = planned.get("action")
            if re.fullmatch(r"P-[1-9][0-9]*", proposal_id):
                if action != "create":
                    raise ValueError(f"New planned ticket {proposal_id} must use action create")
                routing = planned.get("routing") or {}
                assignment = planner_plan["proposal_assignments"].get(proposal_id)
                if not isinstance(assignment, dict) or not isinstance(routing, dict):
                    raise ValueError(f"Planner proposal {proposal_id} is missing routing data")
                created = create_from_proposal(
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
                    },
                    str(planner_plan["comment_id"]),
                    comment_id,
                    config,
                    siblings=siblings,
                    parent_issue=parent_issue,
                    entries=updates[proposal_id],
                    notes=update_notes,
                )
                created_tickets.append(created)
                if created["created"]:
                    updates_processed.add(created["ticket_key"])
            elif action in {"refine", "split"}:
                source = (planner_plan.get("input_ticket_snapshot") or {}).get(proposal_id)
                if not isinstance(source, dict):
                    raise ValueError(f"Planner refinement {proposal_id} has no original ticket snapshot")
                update_planned_ticket(
                    control, proposal_id, planned, source, control_label,
                    entries=updates[proposal_id], notes=update_notes,
                )
                updates_processed.add(proposal_id)
            elif action == "remove_from_epic" and proposal_id in child_keys:
                child = checked_child(control, proposal_id, control_label)
                if updates[proposal_id]:
                    append_ticket_updates(control, child, updates[proposal_id], update_notes)
                remove_ticket_from_epic(proposal_id, parent)
        control = get_issue(key_of(control))
        siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
        children = implementation_children(
            siblings, control, team_field_id, control_label, team_scoped=placement.enabled(),
        )
        planner_plan = current_planner_plan(control, children, team_field_id, repo_names)
        if not planner_plan["current"]:
            raise ValueError("The planner plan no longer matches Jira after its approved ticket creation")
        if has_epic_questions(planner_plan):
            raise ValueError("Blocking planner questions remain after ticket creation")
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
    if has_epic_questions(planner_plan):
        raise ValueError("Blocking planner questions must be answered and incorporated in a new plan before approval")
    if (proposal.get("planner_comment_id") != planner_plan["comment_id"]
            or proposal.get("planner_input_snapshot_hash") != planner_plan["input_snapshot_hash"]):
        raise ValueError("Setup proposal does not reference the latest current PLANNER plan")
    parent = parent_key(control)
    child_keys = {key_of(item) for item in children}
    excluded = set(planner_plan.get("excluded_ticket_keys", []))
    execution_keys = {
        key_of(item) for item in children
        if is_planning_ticket(item) or key_of(item) in planner_plan["assignments"]
    } - excluded - parked - set(planner_plan.get("deferred_placement_keys", []))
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
        key: checked_child(control, key, control_label, team_field=team_field_id if placement.enabled() else None)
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
        if existing_phases - {phase} or (selected_repository and existing_repositories - {selected_repository}):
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

    selected_repositories = sorted({repository for repository in repo_by_ticket.values() if repository})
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
        if set(updated) != set(labels(fresh_children[ticket_key])):
            set_labels(ticket_key, updated)
            updated_phases.append(ticket_key)
    dependency_links_created: list[dict[str, str]] = []
    current_keys = {key_of(item) for item in fresh_children.values()}
    for blocked_key, assignment in planner_plan["assignments"].items():
        if blocked_key not in current_keys or not is_planning_ticket(fresh_children[blocked_key]):
            continue
        for blocker_key in assignment.get("dependencies", []):
            if blocker_key not in current_keys or is_complete(fresh_children[blocker_key]):
                continue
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
        if ticket_key in current_keys - excluded - parked and is_planning_ticket(fresh_children[ticket_key]):
            if write_definition_of_done(ticket_key, planner_plan.get("plan_version"), planned_ticket, plan_ref=plan_ref):
                definitions_written.append(ticket_key)
    for plan_id, entries in updates.items():
        ticket_key = plan_ticket_to_issue.get(plan_id, plan_id)
        if entries and ticket_key in current_keys - parked and ticket_key not in updates_processed:
            append_ticket_updates(control, get_issue(ticket_key), entries, update_notes)
    refreshed_control = get_issue(key_of(control))
    assessed_children, assessment = fresh_assessment(refreshed_control, config)
    children_by_key = {key_of(child): child for child in assessed_children}
    handed_off: list[str] = []
    handoff_failures: list[dict[str, str]] = []
    if not assessment["gaps"]:
        approved_snapshot = ticket_plan_snapshot(
            assessed_children, team_field_id, implementation_label, planner_plan=assessment["planner_plan"],
        )
        persist_approved_snapshot(key_of(control), approved_snapshot)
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
        snapshot_hash = ticket_plan_digest(approved_snapshot)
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
        "coordinator_update_notes": update_notes,
        "definitions_of_done_written": definitions_written,
        "approval_comment_id": comment_id,
        "tickets": created_tickets,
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
    entries: list[Update] | None = None,
    notes: list[str] | None = None,
) -> dict:
    control_label, team_field_id, implementation_label = config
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
    existing = [
        issue for issue in siblings
        if marker in str(value(issue, "description") or "").splitlines()
    ]
    if len(existing) > 1:
        raise ValueError(f"{proposal_id} matches multiple previously created tickets")
    if existing:
        issue = checked_child(control, key_of(existing[0]), control_label)
        if planned_team:
            current_team = team_id(issue, team_field_id)
            current_repos = {label for label in labels(issue) if is_plan_repo_label(label)}
            expected_repos = {f"repo:{repository}"}
            if current_team not in ("", planned_team) or current_repos - expected_repos:
                raise ValueError(f"Previously created {proposal_id} has a different Team or repository")
            if not current_team or not current_repos:
                if status_name(issue).strip().casefold() not in START_STATUSES or implementation_label in labels(issue):
                    raise ValueError(f"Previously created {proposal_id} has started or completed without its approved placement")
                call_write("jira_update_issue", {
                    "issue_key": key_of(issue),
                    "fields": json.dumps({
                        "labels": sorted(set(labels(issue)) | expected_repos),
                        **({team_field_id: planned_team} if not current_team else {}),
                    }),
                })
                issue = checked_child(control, key_of(issue), control_label)
            if team_id(issue, team_field_id) != planned_team:
                raise RuntimeError(f"Could not verify the approved Jira Team for {proposal_id}")
        if any(label not in labels(issue) for label in issue_labels):
            raise ValueError(f"Previously created {proposal_id} is missing its plan labels")
        return {"proposal_id": proposal_id, "ticket_key": key_of(issue), "created": False}
    child_type, additional = creation_fields(
        control, team_field_id, issue_labels, parent_issue=parent_issue, planned_team=planned_team,
    )
    if implementation_label in additional["labels"]:
        raise ValueError("Proposed ticket cannot have the implementation bot label")
    project_key = bot_team_config("rbac-project-coordinator")["jira-project"]
    description, refs, note = append_updates(
        f"{description}\n\n{marker}", "", entries or [], str(control.get("browse_url") or ""),
    )
    if note and notes is not None:
        notes.append(f"{proposal_id} · {note}")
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
    child = checked_child(control, ticket_key, control_label)
    if implementation_label in labels(child):
        raise RuntimeError("Created ticket unexpectedly has the implementation bot label")
    if any(label not in labels(child) for label in issue_labels):
        raise RuntimeError("Created ticket is missing its phase or repository label")
    if planned_team and team_id(child, team_field_id) != planned_team:
        raise RuntimeError(f"Could not verify the approved Jira Team for {proposal_id}")
    verify_managed_updates(child, refs)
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
    triage_verdicts = request.get("triage_verdicts")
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
    if any(line.strip().startswith("[triage-verdict]") for line in body_lines):
        raise ValueError("Use structured triage_verdicts for triage receipts")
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
    if triage_verdicts is not None:
        if (comment_type.casefold() != "triage" or not re.fullmatch(r"(?:triage-[1-9][0-9]*|auto-triage-[A-Za-z0-9-]+)", action_id)
                or not isinstance(triage_verdicts, list) or not triage_verdicts):
            raise ValueError("Structured triage verdicts require a triage receipt")
        verdict_lines = []
        seen = set()
        for entry in triage_verdicts:
            if not isinstance(entry, dict):
                raise ValueError("Each triage verdict must be an object")
            key, verdict = entry.get("key"), entry.get("verdict")
            reason, evidence = entry.get("reason"), entry.get("evidence")
            if (not isinstance(key, str) or not ISSUE_KEY_RE.fullmatch(key) or key in seen
                    or not isinstance(verdict, str) or verdict not in {"ready", "clarify", "split", "close"}
                    or any(not isinstance(text, str) or not text.strip() or len(text) > 300
                           or any(char in text for char in "\r\n·") for text in (reason, evidence))):
                raise ValueError("Invalid or duplicate structured triage verdict")
            close_reason = entry.get("close_reason")
            if verdict == "close":
                if not isinstance(close_reason, str) or close_reason not in {"already_done", "duplicate", "obsolete"}:
                    raise ValueError("Close triage verdict needs a supported reason")
                reason = f"{close_reason}: {reason.strip()}"
            elif close_reason is not None:
                raise ValueError("Only a close verdict can include close_reason")
            child = jira_call("jira_get_issue", {"issue_key": key, "fields": f"parent,labels,{config[1]}", "comment_limit": 0})
            if not isinstance(child, dict) or child.get("isError") or child.get("success") is False:
                raise RuntimeError(f"Could not verify triage ticket {key}")
            checked_child(control, key, config[0], team_field=config[1], issue=child)
            seen.add(key)
            verdict_lines.append(f"[triage-verdict] {key}: {verdict} · {reason.strip()} · {evidence.strip()}")
        body += "\n\n" + "\n".join(verdict_lines)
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
        or has_epic_questions(current_plan)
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


def resolve_collect(request: dict, config: tuple[str, str, str]) -> dict:
    """Prepare a bounded resolver manifest from the verified preflight."""
    from build_planner_context import read_project_docs, review_sources
    from planner import issue_context, load_jira_document
    from resolver_intake import epic_comments_from_preflight, resolver_context_from_preflight

    control_key = str(request.get("control_key") or "")
    request_id = str(request.get("request_comment_id") or "")
    if not ISSUE_KEY_RE.fullmatch(control_key) or not re.fullmatch(r"[1-9][0-9]*", request_id):
        raise ValueError("Resolve requires a control ticket and request comment ID")
    raw = jira_call("jira_get_issue", {"issue_key": control_key, "fields": "*all", "comment_limit": 0})
    if not isinstance(raw, dict) or raw.get("isError") or raw.get("success") is False:
        raise RuntimeError("Could not read the Coordinator control ticket")
    control = checked_control(control_key, config, allow_pending_reset=True, issue=raw)
    if is_complete(control):
        raise ValueError("A closed Coordinator control cannot start resolver intake")
    context = resolver_context_from_preflight(control_key, parent_key(control), request_id)
    epic_snapshot = epic_comments_from_preflight(control_key, parent_key(control), request_id)
    if [item["id"] for item in epic_snapshot["comments"]] != [
        item["comment_id"] for item in context["comments"] if item["ticket"] == parent_key(control)
    ]:
        raise RuntimeError("Resolver Epic comments do not match the verified intake")
    repos = load_project_repos()
    catalog = bot_registry()
    control_context = issue_context(control, config[1])
    parent_context = dict(context["epic"])
    children = [dict(child) for child in context.get("children", [])]
    for item in [parent_context, *children]:
        item["repo_labels"] = sorted(label for label in item.get("labels", []) if is_plan_repo_label(label))
    docs_request = {
        "control": control_context, "parent": parent_context, "implementation_tickets": children,
        "docs_base": (os.getenv("FABRIC_PLANNER_DOCS_BASE_URL", "").strip()
                      or os.getenv("BOT_PLANNER_DOCS_BASE_URL", "").strip()),
        "docs_glob": os.getenv("BOT_PLANNER_DOCS_GLOB", "").strip() or "*.md",
        "docs_allowed_repositories": sorted({
            entry["upstream"] for entry in repos.values() if isinstance(entry, dict) and entry.get("upstream")
        }),
    }
    labels_for_review = sorted({label for item in [control_context, parent_context, *children]
                                for label in item.get("repo_labels", [])})
    root = Path("data/resolver-context")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = Path(tempfile.mkdtemp(prefix=f"{control_key}-", dir=root)).resolve()
    project_docs, doc_warnings = read_project_docs(docs_request, directory, load_jira_document)
    checkouts, review_docs, repo_warnings = review_sources(labels_for_review, directory, project_repos=repos)
    context.update({
        "control": control_context,
        "catalog_routes": {
            name: {key: agent[key] for key in ("role", "teams", "repositories", "trigger") if key in agent}
            for name, agent in catalog.get("agents", {}).items() if isinstance(agent, dict)
        },
        "repo_checkouts": checkouts, "review_documents": review_docs, "project_documents": project_docs,
        "warnings": [*doc_warnings, *repo_warnings],
    })
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest.chmod(0o600)
    return {"status": "ready", "control_key": control_key, "manifest": str(manifest),
            "comment_count": len(context["comments"]), "warnings": context["warnings"]}


def resolve_validate(request: dict, config: tuple[str, str, str]) -> dict:
    """Validate the resolver's proposal against its authenticated input."""
    import yaml
    from resolver_intake import resolver_context_from_preflight
    from resolver_validation import validate_resolution

    root = Path("data/resolver-context").resolve()
    manifest_path = Path(str(request.get("manifest") or "")).resolve()
    resolution_path = Path(str(request.get("resolution") or "")).resolve()
    if (not manifest_path.is_relative_to(root) or manifest_path.name != "manifest.json"
            or resolution_path.parent != manifest_path.parent or resolution_path.name != "resolution.yaml"):
        raise ValueError("Resolver files must be in the collected context directory")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("control_key") != request["control_key"]:
        raise ValueError("Resolver manifest belongs to another control ticket")
    request_id = str(manifest.get("request_comment_id") or "")
    epic_key = str(manifest.get("epic_key") or "")
    trusted = resolver_context_from_preflight(request["control_key"], epic_key, request_id)
    for key in ("comments", "watermark", "next_watermark", "started_at", "planner_plan", "epic", "children",
                "external_statuses", "settings", "counts", "unprocessed_tickets", "fullsend_batches",
                "builtin_triage_verdicts", "fullsend_account_id"):
        if manifest.get(key) != trusted.get(key):
            raise ValueError(f"Resolver manifest {key} differs from the verified preflight")
    for checkout in manifest.get("repo_checkouts", []):
        path = Path(str(checkout.get("path") or "")).resolve()
        if not path.is_relative_to(manifest_path.parent / "repos"):
            raise ValueError("Resolver repository snapshot is outside its context directory")
    resolution = yaml.safe_load(resolution_path.read_text(encoding="utf-8"))
    fallback = request.get("fallback_unclassified", False)
    if not isinstance(fallback, bool):
        raise ValueError("fallback_unclassified must be a boolean")
    attempts_path = manifest_path.parent / "classification-attempts.json"
    identity = hashlib.sha256(json.dumps({"request": request_id, "comments": manifest["comments"]},
                                         sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if attempts_path.exists():
        attempts = json.loads(attempts_path.read_text(encoding="utf-8"))
        if (not isinstance(attempts, dict) or attempts.get("identity") != identity
                or type(attempts.get("failed_classifications")) is not int
                or attempts["failed_classifications"] < 0):
            raise ValueError("Invalid resolver classification attempt record")
    else:
        attempts = {"identity": identity, "failed_classifications": 0}
    if fallback and attempts["failed_classifications"] < 2:
        raise ValueError("Retry the resolver classification once before using the unclassified fallback")
    repositories = load_project_repos()
    jira_cache = {}
    pr_cache = {}

    def jira_issue(key: str) -> dict | None:
        if not ISSUE_KEY_RE.fullmatch(key):
            return None
        if key not in jira_cache:
            try:
                result = jira_call("jira_get_issue", {
                    "issue_key": key,
                    "fields": f"summary,parent,issuelinks,status,labels,description,{config[1]}", "comment_limit": 0,
                })
            except Exception:
                result = None
            jira_cache[key] = result if (isinstance(result, dict) and not result.get("isError")
                                         and result.get("success") is not False and key_of(result) == key) else None
        return jira_cache[key]

    def pull_request(repository: str, number: int) -> dict | None:
        key = (repository, number)
        if key not in pr_cache:
            try:
                upstream = github_repo(repositories[repository])
                result = json.loads(run_gh(["pr", "view", str(number), "--repo", upstream,
                                            "--json", "number,title,body,state,mergedAt"]))
            except (KeyError, ValueError, RuntimeError, json.JSONDecodeError):
                result = None
            pr_cache[key] = result if isinstance(result, dict) and result.get("number") == number else None
        return pr_cache[key]

    def direct_close_verified(action: dict) -> bool:
        ticket = action.get("ticket")
        if not isinstance(ticket, str) or not ISSUE_KEY_RE.fullmatch(ticket):
            return False
        if action.get("close_reason") == "already_done":
            for citation in action.get("citations", []):
                if citation.get("type") != "pr":
                    continue
                pr = pull_request(citation["repository"], citation["number"])
                text = f"{(pr or {}).get('title') or ''}\n{(pr or {}).get('body') or ''}"
                if pr and pr.get("state") == "MERGED" and pr.get("mergedAt") and re.search(rf"\b{re.escape(ticket)}\b", text, re.IGNORECASE):
                    return True
            return False
        duplicate = action.get("duplicate_of")
        if not isinstance(duplicate, str) or not ISSUE_KEY_RE.fullmatch(duplicate):
            return False
        issue, other = jira_issue(ticket), jira_issue(duplicate)
        if not issue or not other or parent_key(issue) != epic_key or parent_key(other) != epic_key:
            return False
        for link in value(issue, "issuelinks") or []:
            if "duplicat" not in str((link.get("type") or {}).get("name") or "").casefold():
                continue
            if key_of(link.get("inwardIssue") or link.get("inward_issue") or link.get("outwardIssue") or link.get("outward_issue")) == duplicate:
                return True
        return False

    def unpark_verified(action: dict) -> tuple[bool, str]:
        """Re-read every saved reason; a model's claim cannot clear a blocker."""
        key = action.get("ticket")
        if not isinstance(key, str) or not ISSUE_KEY_RE.fullmatch(key):
            return False, "Unpark requires an existing Jira ticket"
        issue, control = jira_issue(key), jira_issue(request["control_key"])
        if not issue or not control or parent_key(issue) != epic_key or "dev-bot-unclarified" not in labels(issue):
            return False, "Ticket is not an active parked child of this Epic"
        checked_control(request["control_key"], config, require_team=False, allow_pending_reset=True, issue=control)
        saved = read_parking(control, key)
        if saved:
            if not saved["data"]["active"]:
                return False, "The saved parking record is closed"
            reasons = saved["data"]["reasons"]
        else:
            reasons = footer_parking_reasons(managed_description(issue))
        if not isinstance(reasons, list) or not reasons:
            return False, "The ticket has no recoverable parking reasons"
        plan = manifest.get("planner_plan", {})
        resolved = {item.get("question_id") for item in plan.get("question_resolutions", []) if isinstance(item, dict)}
        open_questions = {item.get("id") for item in plan.get("questions", []) if isinstance(item, dict)}
        for reason in reasons:
            kind = reason.get("type") if isinstance(reason, dict) else None
            if kind == "question":
                ids = reason.get("question_ids")
                if (not isinstance(ids, list) or not ids
                        or any(ident not in resolved or ident in open_questions for ident in ids)):
                    return False, "A question parking reason is still unresolved"
            elif kind == "external_dependency":
                blocker = jira_issue(str(reason.get("blocker") or ""))
                if not blocker or not is_complete(blocker):
                    return False, "A Jira blocker is not complete"
            elif kind == "no_implementation_agent":
                repository, team = reason.get("repository"), reason.get("team")
                current_repos = {label[5:] for label in labels(issue) if is_plan_repo_label(label)}
                if team_id(issue, config[1]) != team or current_repos != {repository}:
                    return False, "The ticket's Team or repository changed since parking"
                implementation = implementation_bot()
                native = set(repositories) & coordinator_repositories() & {
                    repo["name"] for repo in implementation["repositories"]
                }
                native_team = bot_team_config("rbac-project-coordinator")["jira_team_id"]
                delegated = delegated_implementations().get(repository) or {}
                if not ((team == native_team and repository in native) or delegated.get("team_id") == team):
                    return False, "No verified implementation route exists for the parked ticket"
            elif kind == "dependent_of":
                ancestors = reason.get("ancestors")
                if not isinstance(ancestors, list) or not ancestors:
                    return False, "Parked ancestor information is unavailable"
                for ancestor in ancestors:
                    other = jira_issue(str(ancestor))
                    if not other or "dev-bot-unclarified" in labels(other):
                        return False, "A parked ancestor has not yet been unparked"
            elif kind != "manual":
                return False, "An unknown parking reason needs human review"
        # A manual reason is cleared only after a human accepts the proposal;
        # the application step must recheck all reasons before any Jira write.
        return True, ""

    result = validate_resolution(
        manifest, resolution, jira_exists=lambda key: jira_issue(key) is not None,
        pr_exists=lambda repo, number: pull_request(repo, number) is not None,
        direct_close_verified=direct_close_verified, unpark_verified=unpark_verified,
        allow_unclassified=fallback,
    )
    if result["status"] == "invalid":
        if result.get("unclassified"):
            attempts["failed_classifications"] += 1
            attempts_path.write_text(json.dumps(attempts, sort_keys=True), encoding="utf-8")
            attempts_path.chmod(0o600)
        return result
    output = manifest_path.parent / "validated-resolution.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    output.chmod(0o600)
    return {"status": "valid", "validated": str(output), "action_count": len(result["actions"]),
            "dropped": result["dropped"], "rejected_citations": result["rejected_citations"],
            "unclassified": result["unclassified"]}


def resolve_publish(request: dict, config: tuple[str, str, str]) -> dict:
    """Save, publish, and verify a validated resolver report idempotently."""
    from resolver_intake import RESOLVE
    from resolver_records import prepare_record, publish_record, read_record, report_hash
    from resolver_report import prepare_report

    control = checked_control(request["control_key"], config)
    if is_complete(control):
        raise ValueError("A closed Coordinator control cannot publish a resolver report")
    manifest_path = Path(str(request.get("manifest") or "")).resolve()
    root = Path("data/resolver-context").resolve()
    if not manifest_path.is_relative_to(root) or manifest_path.name != "manifest.json":
        raise ValueError("Resolver manifest must be in the collected context directory")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    request_id = str(manifest.get("request_comment_id") or "")
    commands = [item for item in comments(control) if str(item.get("id") or "") == request_id]
    request_lines = comment_body(commands[0]).strip().splitlines() if len(commands) == 1 else []
    if (len(commands) != 1 or not is_coordination_feedback(commands[0])
            or not request_lines or not RESOLVE.fullmatch(request_lines[0])):
        raise ValueError("The human resolver request is no longer available")
    saved = read_record(control, request_id)
    if saved is None:
        checked = resolve_validate(request, config)
        if checked.get("status") != "valid":
            return checked
        validation = json.loads(Path(checked["validated"]).read_text(encoding="utf-8"))
        saved = prepare_record(control, request_id, prepare_report(manifest, validation))
    data = saved["data"]
    marker = f"Resolver request: {request_id}"
    digest_marker = f"Resolver proposal: {report_hash(data)}"
    watermark_marker = data["report"]["body"].splitlines()[-1]

    def receipt(issue: dict) -> dict | None:
        matches = []
        for item in comments(issue):
            body = comment_body(item)
            lines = body.strip().splitlines()
            if not is_bot_authored(item) or not lines or lines[0].strip() != "RESOLVER:":
                continue
            if marker not in lines:
                continue
            if digest_marker not in lines or watermark_marker not in lines:
                raise RuntimeError("Resolver request has a conflicting Jira receipt")
            matches.append(item)
        if len(matches) > 1:
            raise RuntimeError("Resolver request has multiple Jira receipts")
        return matches[0] if matches else None

    existing = receipt(control)
    if not existing:
        if data["status"] == "published":
            raise RuntimeError("Published resolver receipt is missing from Jira")
        body = f"{data['report']['body']}\n{marker}\n{digest_marker}"
        try:
            call_write("jira_add_comment", {"issue_key": key_of(control), "comment": body})
        except Exception:
            # The server may have committed a comment before its reply was lost.
            # A retry may publish only after checking for this exact receipt.
            refreshed = checked_control(request["control_key"], config)
            existing = receipt(refreshed)
            if not existing:
                raise
        else:
            existing = receipt(checked_control(request["control_key"], config))
        if not existing:
            raise RuntimeError("Jira did not confirm the resolver receipt")
    comment_id = str(existing.get("id") or "")
    if data["status"] == "published" and data.get("comment_id") != comment_id:
        raise RuntimeError("Stored resolver receipt does not match Jira")
    published = publish_record(control, request_id, saved, comment_id)
    return {"status": "published", "control_key": key_of(control), "comment_id": comment_id,
            "request_comment_id": request_id, "revision": published.get("revision")}


def resolve_decide(request: dict, config: tuple[str, str, str]) -> dict:
    """Record a human acceptance or rejection against a verified report."""
    from resolver_records import read_record, record_decisions, report_hash

    control = checked_control(request["control_key"], config)
    history = comments(control)
    request_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9][0-9]*", request_id):
        raise ValueError("Resolver decision requires a Jira comment ID")
    indexes = [index for index, item in enumerate(history) if str(item.get("id") or "") == request_id]
    if len(indexes) != 1 or not is_coordination_feedback(history[indexes[0]]):
        raise ValueError("Resolver decision must be a human Jira comment")
    source = history[indexes[0]]
    lines = comment_body(source).strip().splitlines()
    command = coordinator_request_line(lines[0]) if lines else ""
    accept = re.fullmatch(r"/coord[ \t]+accept[ \t]+(all|R-[1-9][0-9]*(?:[ \t]*,[ \t]*R-[1-9][0-9]*)*)", command, re.IGNORECASE)
    reject = re.fullmatch(r"/coord[ \t]+reject[ \t]+(R-[1-9][0-9]*)[ \t]+(.{1,500})", command, re.IGNORECASE)
    if not accept and not reject:
        raise ValueError("Use /coord accept R-1,R-2, /coord accept all, or /coord reject R-1 <reason>")
    preceding = []
    for item in history[:indexes[0]]:
        report_lines = comment_body(item).strip().splitlines()
        if is_bot_authored(item) and report_lines and report_lines[0].strip() == "RESOLVER:":
            preceding.append((item, report_lines))
    if not preceding:
        raise ValueError("No published resolver report precedes this decision")
    report_comment, report_lines = preceding[-1]
    anchors = [re.fullmatch(r"Resolver request: ([1-9][0-9]*)", line.strip()) for line in report_lines]
    anchors = [match.group(1) for match in anchors if match]
    if len(anchors) != 1:
        raise ValueError("Resolver report has no unique request marker")
    resolve_request_id = anchors[0]
    saved = read_record(control, resolve_request_id)
    if (not saved or saved["data"].get("status") != "published"
            or saved["data"].get("comment_id") != str(report_comment.get("id") or "")
            or f"Resolver proposal: {report_hash(saved['data'])}" not in report_lines):
        raise ValueError("Resolver report does not match its verified record")
    options = {action["receipt_id"]: action for action in saved["data"]["report"]["actions"]
               if isinstance(action, dict) and isinstance(action.get("receipt_id"), str)}
    selected = (list(options) if accept and accept.group(1).lower() == "all" else
                [part.strip().upper() for part in accept.group(1).split(",")] if accept else
                [reject.group(1).upper()])
    if not selected or len(selected) != len(set(selected)) or any(ident not in options for ident in selected):
        raise ValueError("Resolver decision references an unknown or duplicate proposal")
    outcome = "accepted" if accept else "rejected"
    reason = "" if accept else reject.group(2).strip()
    if reject and not reason:
        raise ValueError("A rejected proposal needs a reason")
    decisions = {}
    existing = saved["data"].get("decisions", {})
    for ident in selected:
        prior = existing.get(ident)
        if prior:
            if prior.get("outcome") != outcome:
                raise ValueError(f"Resolver proposal {ident} was already {prior.get('outcome')}")
            continue
        decisions[ident] = {"outcome": outcome, "reason": reason, "author": jira_author_id(source),
                            "comment_id": request_id, "created": str(source.get("created") or "")}
    recorded = record_decisions(control, resolve_request_id, saved, decisions)
    return {"status": outcome, "control_key": key_of(control), "resolver_request_id": resolve_request_id,
            "request_comment_id": request_id, "proposals": selected,
            "application_pending": outcome == "accepted", "revision": recorded.get("revision")}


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
    if action == "resolve-collect":
        return resolve_collect(request, config)
    if action == "resolve-validate":
        return resolve_validate(request, config)
    if action == "resolve-publish":
        return resolve_publish(request, config)
    if action == "resolve-decide":
        return resolve_decide(request, config)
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
            "The stock Jira MCP integration reads only the first 100 comments."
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
