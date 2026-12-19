"""Shared Jira and plan helpers for coordinator actions and the planner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from coordinator_updates import strip_coordinator_updates
from jira_mcp import jira_call
from fabric_agent_catalog import CatalogError, gitlab_location, load_catalog

DEFAULT_IMPLEMENTATION_AGENT = "rbac-config"
REPOSITORY_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
REPOSITORY_PATH_RE = re.compile(r"/(?:[A-Za-z0-9_][\w.-]*/)+[A-Za-z0-9_][\w.-]*\Z")
CATALOG_LABEL_RE = re.compile(r"[A-Za-z0-9:_-]+\Z")


def load_bot_catalog() -> dict:
    """Read the configured shared catalog."""
    try:
        return load_catalog()
    except CatalogError as error:
        raise ValueError(f"Bot catalog is unavailable or invalid: {error}") from error


def load_project_repos() -> dict:
    """Build the repo map and delegated routes from the shared agent catalog."""
    catalog = load_bot_catalog()
    definitions = catalog.get("repositories")
    if not isinstance(definitions, dict) or not definitions:
        raise ValueError("Shared agent catalog must define its repository URLs")

    configured_catalog = os.environ.get("AGENTS_CONFIG_PATH", "").strip()
    catalog_host = ""
    if "://" in configured_catalog:
        try:
            catalog_host = urlsplit(gitlab_location(configured_catalog)[0]).hostname or ""
        except CatalogError as error:
            raise ValueError("Shared agent catalog URL is invalid") from error

    repositories: dict[str, dict] = {}
    for name, raw_entry in definitions.items():
        entry = raw_entry if isinstance(raw_entry, dict) else {}
        upstream = entry.get("upstream")
        try:
            url = urlsplit(upstream) if isinstance(upstream, str) else None
            hostname = url.hostname if url else None
        except ValueError:
            url, hostname = None, None
        gitlab = bool(
            url
            and (entry.get("host") == "gitlab" or hostname in {"gitlab.com", catalog_host})
        )
        if (
            not isinstance(name, str)
            or not REPOSITORY_NAME_RE.fullmatch(name)
            or not url
            or url.scheme != "https"
            or not hostname
            or url.netloc != hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or not REPOSITORY_PATH_RE.fullmatch(url.path)
            or (not gitlab and hostname != "github.com")
        ):
            raise ValueError("Shared agent catalog contains an invalid repository name or upstream")
        repositories[name] = {
            "url": upstream,
            "upstream": upstream,
            "host": "gitlab" if gitlab else "github",
        }

    teams = catalog.get("teams") if isinstance(catalog.get("teams"), dict) else {}
    candidates: dict[str, list[dict]] = {}
    agents = catalog.get("agents") if isinstance(catalog.get("agents"), dict) else {}
    for agent_name, raw_agent in agents.items():
        agent = raw_agent if isinstance(raw_agent, dict) else {}
        if agent_name == DEFAULT_IMPLEMENTATION_AGENT or agent.get("role") != "implementation":
            continue
        trigger = agent.get("trigger") if isinstance(agent.get("trigger"), dict) else {}
        jira = trigger.get("jira") if isinstance(trigger.get("jira"), dict) else None
        labels = jira.get("labels") if isinstance(jira, dict) else None
        if (
            trigger.get("use_repository_label") is not True
            or not isinstance(jira, dict)
            or "comment" in jira
            or not isinstance(labels, list)
            or len(labels) != 1
            or not isinstance(labels[0], str)
            or not CATALOG_LABEL_RE.fullmatch(labels[0])
        ):
            continue
        agent_repositories = agent.get("repositories")
        for team_ref in (agent.get("teams") if isinstance(agent.get("teams"), list) else []):
            team = teams.get(team_ref) if isinstance(team_ref, str) else None
            if not isinstance(team, dict):
                continue
            team_id = team.get("jira_team_id")
            if not isinstance(team_id, str) or not CATALOG_LABEL_RE.fullmatch(team_id):
                continue
            team_repositories = {
                item.get("name") for item in team.get("repositories", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
            for item in (agent_repositories if isinstance(agent_repositories, list) else []):
                repository = item.get("name") if isinstance(item, dict) else None
                repo_jira = item.get("jira") if isinstance(item, dict) else None
                if (
                    not isinstance(repository, str)
                    or repository not in repositories
                    or repository not in team_repositories
                    or not isinstance(repo_jira, list)
                    or not any(
                        isinstance(config, dict)
                        and isinstance(config.get("labels"), list)
                        and f"repo:{repository}" in config["labels"]
                        for config in repo_jira
                    )
                ):
                    continue
                route = {"agent": agent_name, "team_id": team_id, "label": labels[0]}
                routes = candidates.setdefault(repository, [])
                if route not in routes:
                    routes.append(route)

    for repository, routes in candidates.items():
        if len(routes) == 1:
            repositories[repository]["delegated_implementation"] = routes[0]
    return repositories


def bot_team_config(bot_id: str) -> dict:
    """Read a bot's Jira team identity from the shared bot catalog."""
    catalog = load_bot_catalog()
    agents = catalog.get("agents") if isinstance(catalog, dict) else None
    bot = agents.get(bot_id) if isinstance(agents, dict) else None
    refs = bot.get("teams") if isinstance(bot, dict) else None
    if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], str) or not refs[0]:
        raise ValueError(f"Bot catalog must define exactly one team reference for {bot_id}")
    teams = catalog.get("teams") if isinstance(catalog, dict) else None
    team = teams.get(refs[0]) if isinstance(teams, dict) else None
    if not isinstance(team, dict):
        raise ValueError(f"Bot catalog is missing team {refs[0]} for {bot_id}")
    name = team.get("name")
    team_id = team.get("jira_team_id")
    field_id = team.get("jira_team_field_id")
    project = team.get("jira-project")
    jira_labels = team.get("jira_labels")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Bot catalog has an invalid team name for {bot_id}")
    if not isinstance(team_id, str) or not team_id.strip():
        raise ValueError(f"Bot catalog has an invalid Jira Team ID for {bot_id}")
    if not isinstance(field_id, str) or not re.fullmatch(r"customfield_\d+", field_id):
        raise ValueError(f"Bot catalog has an invalid Jira Team field ID for {bot_id}")
    if not isinstance(project, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", project):
        raise ValueError(f"Bot catalog has an invalid Jira project for {bot_id}")
    if (not isinstance(jira_labels, list)
            or any(not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9:_-]+", label) for label in jira_labels)
            or len(jira_labels) != len(set(jira_labels))):
        raise ValueError(f"Bot catalog has invalid Jira labels for {bot_id}")
    return {"name": name.strip(), "jira_team_id": team_id.strip(), "jira_team_field_id": field_id,
            "jira-project": project, "jira_labels": jira_labels}

PHASE_RE = re.compile(r"^phase:(\d{2})$")
JQL_VALUE_RE = re.compile(r"^[A-Za-z0-9:_-]+$")
COMPLETE_STATUSES = frozenset({"done", "closed", "resolved", "release pending"})
JIRA_REFERENCE_RE = re.compile(r"(?<![A-Za-z0-9_/-])([A-Z][A-Z0-9_]+-\d+(?:-\d+)*)(?![A-Za-z0-9_/-])")
REVIEW_STATUSES = frozenset({"code review", "in review", "review"})
START_STATUSES = frozenset({"new", "backlog", "refinement", "to do"})
UNASSIGNED_MARKERS = frozenset({"", "unassigned", "unassigned user"})
PLANNER_COMMAND = re.compile(
    r"(?:PLANNER:[ \t]*)?/coord[ \t]+plan(?![ \t]+(?:approve|continue)(?:[ \t]|$))(?:[ \t]+(.+))?",
    re.IGNORECASE,
)
PLANNER_ANSWER = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:PLANNER:[ \t]*)?(?:(answer)[ \t]+)?(Q-[1-9][0-9]*)[ \t]*:",
    re.IGNORECASE | re.MULTILINE,
)
PLANNER_HEADING = "PLANNER: Planner update - Technical plan"
PLANNER_RECEIPT = "Planner request comment:"
PLANNER_PUBLICATION_INPUT = "Planner publication input:"
RESET_COMMAND = re.compile(r"/coord[ \t]+reset", re.IGNORECASE)
RESET_HEADING = "COORDINATOR: Coordinator update - Reset"
RESET_RECEIPT = "Coordinator reset completed:"
COORD_STATES = frozenset(
    {
        "dev-bot-coordinator:needs-plan",
        "dev-bot-coordinator:active",
        "dev-bot-coordinator:blocked",
        "dev-bot-coordinator:complete",
    }
)
CONTROL_TICKET_LABELS = COORD_STATES | {"dev-bot-coordinator", "dev-bot-coordinator-test"}
OWN_COMMENT_PREFIX = "Coordinator update"
COORDINATOR_ROLE_PREFIX = "COORDINATOR:"
AGENT_READY_LABEL = "dev-bot-agent-ready"
HUMAN_READY_LABEL = "dev-bot-human-ready"
HUMAN_ONLY_LABEL = "dev-bot-human-only"
NEEDS_INFO_LABEL = "dev-bot-needs-info"
UNCLARIFIED_LABEL = "dev-bot-unclarified"
PAGE_SIZE = 50
PLAN_TICKET_LABEL_PREFIX = "plan-ticket:"
ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9:_-]{1,128}")
PLAN_APPLICATION_PREFIX = "Coordinator plan application:"


def jira_author_id(comment: dict) -> str:
    author = comment.get("author")
    account = (author.get("accountId") or author.get("account_id")) if isinstance(author, dict) else None
    return account if isinstance(account, str) and ACCOUNT_ID_RE.fullmatch(account) else ""


def coordinator_bot_id() -> str:
    """Use dispatcher-verified identity in sandbox; preserve legacy auth locally."""
    if os.getenv("REHOR_INPUT_SOURCE", "").strip() == "sandbox":
        return dispatcher_verified_jira_bot_id()
    return authenticated_jira_bot_id(os.getenv("JIRA_MCP_URL", "").rstrip("/"))


def dispatcher_verified_jira_bot_id() -> str:
    """Read the identity delivered in the protected dispatcher input envelope."""
    path = os.getenv("REHOR_INPUT_FILE", "/tmp/rehor-input.json").strip()
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("unsafe input file")
            raw = stream.read(1_048_577)
            if len(raw) > 1_048_576:
                raise ValueError("input too large")
        envelope = json.loads(raw)
    except Exception:
        raise RuntimeError("Could not read dispatcher-verified Coordinator Jira identity") from None
    metadata = envelope.get("metadata") if isinstance(envelope, dict) else None
    account = metadata.get("verifiedJiraAccountId") if isinstance(metadata, dict) else None
    scripts = metadata.get("scripts") if isinstance(metadata, dict) else None
    if (
        not isinstance(envelope, dict)
        or type(envelope.get("schemaVersion")) is not int
        or envelope.get("schemaVersion") != 1
        or not isinstance(metadata, dict)
        or metadata.get("action") != "start"
        or not isinstance(scripts, list)
        or not any(
            isinstance(item, dict)
            and item.get("name") == "fabric-project-state"
            and item.get("status") == "start"
            for item in scripts
        )
        or not isinstance(account, str)
        or not ACCOUNT_ID_RE.fullmatch(account)
    ):
        raise RuntimeError("Dispatcher did not supply a valid Coordinator Jira identity")
    return account


@lru_cache(maxsize=1)
def authenticated_jira_bot_id(endpoint: str) -> str:
    """Legacy-only `/myself` lookup for non-dispatcher local deployments."""
    from bot.sandbox_transport import mcp_headers, no_redirect_client

    route = urlsplit(endpoint)
    headers = mcp_headers("jira", endpoint)
    if route.scheme != "https" or route.path != "/jira/mcp" or not headers:
        raise RuntimeError("Coordinator Jira identity requires an authenticated Jira route")
    target = urlunsplit((route.scheme, route.netloc, "/jira/rest/api/2/myself", "", ""))
    try:
        with no_redirect_client(headers=headers, timeout=15) as client:
            response = client.get(target)
            response.raise_for_status()
            account = jira_author_id({"author": response.json()})
    except Exception as error:
        # Surface the failure class and HTTP status so the next occurrence is
        # diagnosable; never include headers, tokens, or the target URL in the
        # message. The chained cause keeps the full detail for tracebacks.
        kind = type(error).__name__
        status = getattr(getattr(error, "response", None), "status_code", None)
        reason = f"{kind} (HTTP {status})" if status else kind
        raise RuntimeError(
            f"Could not verify the coordinator Jira account: {reason}"
        ) from error
    if not account:
        raise RuntimeError("The Jira route returned no account ID")
    return account


def is_bot_authored(comment: dict) -> bool:
    author = jira_author_id(comment)
    return bool(author and author == coordinator_bot_id())


def fields(issue: dict) -> dict:
    nested = issue.get("fields")
    return nested if isinstance(nested, dict) else issue


def value(issue: dict, field: str):
    return fields(issue).get(field, issue.get(field))


def acceptance_criteria_fields(issue: dict) -> list[dict]:
    """Return Jira fields explicitly named Acceptance Criteria or AC."""
    issue_fields = fields(issue)
    names = issue.get("names")
    names = names if isinstance(names, dict) else {}
    result = []
    for field_key in sorted(issue_fields, key=str):
        display_name = names.get(field_key) or field_key
        normalized_name = re.sub(r"[^a-z0-9]+", "", str(display_name).casefold())
        if normalized_name != "ac" and not normalized_name.startswith("acceptancecriteria"):
            continue
        field_value = issue_fields[field_key]
        if field_value is None or field_value in ("", [], {}):
            continue
        result.append({"field": str(display_name), "value": field_value})
    return result


def is_assigned(assignee: object) -> bool:
    """Treat Jira's explicit Unassigned placeholder like an empty assignee."""
    if assignee is None:
        return False
    if isinstance(assignee, str):
        return assignee.strip().casefold() not in UNASSIGNED_MARKERS
    if isinstance(assignee, list):
        return any(is_assigned(item) for item in assignee)
    if isinstance(assignee, dict):
        for display_name_key in ("displayName", "display_name"):
            display_name = assignee.get(display_name_key)
            if (
                isinstance(display_name, str)
                and display_name.strip().casefold() in UNASSIGNED_MARKERS
            ):
                return False
        identifier_keys = ("accountId", "account_id", "name", "key", "username", "emailAddress", "id")
        identifiers = [
            assignee.get(key)
            for key in identifier_keys
            if isinstance(assignee.get(key), (str, int))
            and not isinstance(assignee.get(key), bool)
            and str(assignee.get(key)).strip()
        ]
        if identifiers:
            return any(
                str(identifier).strip().casefold() not in UNASSIGNED_MARKERS
                for identifier in identifiers
            )
        for key in ("value", "user", "assignee"):
            if assignee.get(key) is not None:
                return is_assigned(assignee[key])
        return bool(assignee)
    return bool(assignee)


def key_of(issue: dict | str | None) -> str:
    if isinstance(issue, str):
        return issue
    if isinstance(issue, dict):
        return str(issue.get("key") or issue.get("issue_key") or "")
    return ""


def team_id(issue: dict, field_id: str) -> str:
    """Read Jira Team IDs across the field shapes returned by Jira/MCP."""
    def extract(raw, *, allow_scalar: bool = True) -> str:
        if isinstance(raw, dict):
            for key in ("id", "teamId", "team_id", "teamID"):
                item = raw.get(key)
                if item is not None and not isinstance(item, (dict, list)):
                    result = str(item).strip()
                    if result:
                        return result
            for key in ("team", "option", "value", "data"):
                item = raw.get(key)
                if isinstance(item, (dict, list)):
                    result = extract(item, allow_scalar=False)
                    if result:
                        return result
                elif isinstance(item, (int, float)) and not isinstance(item, bool):
                    return str(item)
                elif isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_-]+", item.strip()):
                    return item.strip()
            return ""
        if isinstance(raw, list):
            ids = {extract(item, allow_scalar=False) for item in raw}
            ids.discard("")
            return next(iter(ids)) if len(ids) == 1 else ""
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return str(raw)
        if isinstance(raw, str):
            item = raw.strip()
            if item.startswith(("{", "[")):
                try:
                    parsed = json.loads(item)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    return extract(parsed, allow_scalar=False)
            return item if allow_scalar else ""
        return ""

    return extract(value(issue, field_id))


def labels(issue: dict) -> list[str]:
    return list(value(issue, "labels") or [])


def is_control_ticket(issue: dict, control_label: str) -> bool:
    return not (CONTROL_TICKET_LABELS | {control_label}).isdisjoint(labels(issue))


def is_plan_repo_label(label: str) -> bool:
    return label.startswith("repo:") and "/" not in label


def delegated_implementations() -> dict[str, dict]:
    """Read repository delegations derived from the shared agent catalog."""
    routes = {}
    for repository, entry in load_project_repos().items():
        route = entry.get("delegated_implementation") if isinstance(entry, dict) else None
        if route is None:
            continue
        if not isinstance(route, dict) or any(
            not isinstance(route.get(field), str) or not re.fullmatch(r"[A-Za-z0-9_-]+", route[field])
            for field in ("agent", "team_id", "label")
        ):
            raise ValueError(f"Invalid delegated implementation route for {repository}")
        routes[repository] = route
    return routes


def delegated_implementation(issue: dict, team_field_id: str, routes: dict[str, dict]) -> dict:
    repositories = {label[5:] for label in labels(issue) if is_plan_repo_label(label)}
    route = routes.get(next(iter(repositories)), {}) if len(repositories) == 1 else {}
    return route if route.get("team_id") == team_id(issue, team_field_id) else {}


def implementation_children(
    siblings: list[dict], control: dict, field_id: str, control_label: str, *, team_scoped: bool = True,
) -> list[dict]:
    """Return direct Epic work for the control Team, or all Teams when unset."""
    parent = parent_key(control)
    control_team = team_id(control, field_id) if team_scoped else ""
    return [
        issue for issue in siblings
        if key_of(issue) != key_of(control)
        and parent_key(issue) == parent
        and not is_control_ticket(issue, control_label)
        and (not control_team or team_id(issue, field_id) == control_team)
    ]


def parent_key(issue: dict) -> str:
    return (
        key_of(value(issue, "parent"))
        or key_of(value(issue, "epic_key"))
        or key_of(value(issue, "epicKey"))
    )


def status_name(issue: dict) -> str:
    status = value(issue, "status") or {}
    return str(status.get("name", "") if isinstance(status, dict) else status)


def is_complete(issue: dict) -> bool:
    return status_name(issue).lower() in COMPLETE_STATUSES


def is_planning_ticket(issue: dict) -> bool:
    """Select Jira work whose placement and plan can still be revised."""
    status = status_name(issue).strip().casefold()
    return status not in COMPLETE_STATUSES | REVIEW_STATUSES and not (
        status == "in progress" and is_assigned(value(issue, "assignee"))
    )


def requires_placement(issue: dict) -> bool:
    return not is_complete(issue) and HUMAN_ONLY_LABEL not in labels(issue)


def has_planning_placement(issue: dict, field: str, repositories: set[str], teams: dict | None) -> bool:
    if not requires_placement(issue):
        return True
    repos = {label[5:] for label in labels(issue) if is_plan_repo_label(label)}
    team = team_id(issue, field)
    if not team or len(repos) != 1:
        return False
    repository, = repos
    return repository in repositories and (teams is None or team in teams.get(repository, {}))


class IncompleteJiraHistory(RuntimeError):
    """Jira did not return all comments needed to validate this action."""


def comments(issue: dict, *, include_before_reset: bool = False) -> list[dict]:
    direct = issue.get("comments")
    if isinstance(direct, list):
        items = direct
    else:
        comment_field = value(issue, "comment") or {}
        items = (comment_field.get("comments") or []) if isinstance(comment_field, dict) else []
    comment_field = value(issue, "comment") or {}
    total = comment_field.get("total") if isinstance(comment_field, dict) else None
    if isinstance(total, int) and total > len(items):
        raise IncompleteJiraHistory(f"Jira returned only {len(items)} of {total} comments on {key_of(issue)}")
    if include_before_reset:
        return items
    cutoff = completed_reset_id(items)
    if not cutoff:
        return items
    current = []
    for item in items:
        if jira_comment_number(item) <= cutoff:
            continue
        receipt = planner_receipt(item)
        if receipt is None or int(receipt) > cutoff:
            current.append(item)
    return current


def jira_comment_number(comment: dict) -> int:
    value = str(comment.get("id") or "")
    return int(value) if re.fullmatch(r"[1-9][0-9]*", value) else 0


def completed_reset_id(items: list[dict]) -> int:
    completed = 0
    for item in items:
        lines = comment_body(item).strip().splitlines()
        if not lines or lines[0] != RESET_HEADING:
            continue
        match = re.fullmatch(rf"{re.escape(RESET_RECEIPT)} ([1-9][0-9]*)", lines[-1].strip())
        if match and int(match[1]) < jira_comment_number(item) and is_bot_authored(item):
            completed = max(completed, int(match[1]))
    return completed


def pending_reset_request(items: list[dict]) -> int:
    pending = 0
    for item in items:
        body = comment_body(item).strip()
        if (len(body.splitlines()) == 1 and RESET_COMMAND.fullmatch(coordinator_request_line(body))
                and is_coordination_feedback(item)):
            pending = max(pending, jira_comment_number(item))
    return pending


def comment_body(comment: dict, *, preserve_hard_breaks: bool = False, include_link_targets: bool = False) -> str:
    body = comment.get("body") or ""
    if isinstance(body, str):
        stripped = body.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                body = parsed
            else:
                return body
        else:
            return body

    parts: list[str] = []
    links: list[str] = []

    def collect(node) -> None:
        if isinstance(node, list):
            for item in node:
                collect(item)
            return
        if not isinstance(node, dict):
            return
        node_type = node.get("type")
        if include_link_targets:
            attrs = node.get("attrs")
            if (
                node_type in {"inlineCard", "blockCard"}
                and isinstance(attrs, dict) and isinstance(attrs.get("url"), str)
            ):
                links.append(attrs["url"])
            marks = node.get("marks")
            for mark in marks if isinstance(marks, list) else []:
                attrs = mark.get("attrs") if isinstance(mark, dict) and mark.get("type") == "link" else None
                if isinstance(attrs, dict) and isinstance(attrs.get("href"), str):
                    links.append(attrs["href"])
        if node_type == "text":
            text = node.get("text")
            if isinstance(text, str):
                parts.append(text)
            return
        if node_type == "hardBreak" and preserve_hard_breaks:
            parts.append("\n")
            return
        if node_type == "mention":
            attrs = node.get("attrs") or {}
            text = attrs.get("text") if isinstance(attrs, dict) else None
            if isinstance(text, str):
                parts.append(text)
            return
        content = node.get("content")
        if node_type == "codeBlock":
            attrs = node.get("attrs") or {}
            language = attrs.get("language") if isinstance(attrs, dict) else None
            if not isinstance(language, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", language):
                language = ""
            parts.append(f"```{language}\n")
            if isinstance(content, list):
                collect(content)
            parts.append("\n```\n")
            return
        if isinstance(content, list):
            collect(content)
        elif isinstance(node.get("text"), str):
            parts.append(node["text"])
        if node_type in {"paragraph", "heading", "listItem", "blockquote", "codeBlock"}:
            parts.append("\n")

    collect(body)
    flattened = "\n".join(["".join(parts).strip(), *links]).strip()
    return flattened if flattened else json.dumps(body, sort_keys=True)


def is_own_comment(comment: dict) -> bool:
    """Recognize coordinator comments after Jira normalizes Markdown to ADF."""
    if not is_bot_authored(comment):
        return False
    body = comment_body(comment)
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return False
    heading = lines[0].lstrip("#").strip().casefold()
    if heading.startswith(COORDINATOR_ROLE_PREFIX.casefold()):
        heading = heading[len(COORDINATOR_ROLE_PREFIX):].strip()
    prefix = OWN_COMMENT_PREFIX.casefold()
    if heading == prefix or heading.startswith(prefix + " -"):
        return True
    return any(line.startswith("Coordinator action:") for line in lines[-2:])


def planner_focus(comment: dict) -> str | None:
    """Read a first-line /coord plan request and its optional focus."""
    if not jira_author_id(comment) or is_bot_authored(comment):
        return None
    lines = comment_body(comment).strip().splitlines()
    if not lines:
        return None
    match = PLANNER_COMMAND.fullmatch(lines[0].strip())
    if match:
        return "\n".join([match[1] or "", *lines[1:]]).strip()
    return None


def planner_question_answers(comment: dict) -> list[dict]:
    """Read question-labeled answers from a comment that starts with an answer."""
    if not jira_author_id(comment) or is_bot_authored(comment):
        return []
    body = "\n".join(comment_body(comment, preserve_hard_breaks=True).strip().splitlines())
    matches = list(PLANNER_ANSWER.finditer(body))
    if not matches or matches[0].start() != 0 or not matches[0][1]:
        return []
    answers = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        answer = body[match.end():end].strip()
        if answer:
            answers.append({"question_id": match[2].upper(), "answer": answer})
    return answers


def planner_receipt(comment: dict) -> str | None:
    if not is_bot_authored(comment):
        return None
    lines = comment_body(comment).strip().splitlines()
    if not lines:
        return None
    heading = lines[0].lstrip("#").strip().casefold()
    if (
        not heading.startswith("planner: planner update -")
        or heading.startswith("planner: planner update - context required")
    ):
        return None
    marker = re.fullmatch(rf"{re.escape(PLANNER_RECEIPT)} ([1-9][0-9]*)", lines[-1].strip())
    return marker[1] if marker else None


def planner_receipt_input(comment: dict) -> str | None:
    lines = [line.strip() for line in comment_body(comment).splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    marker = re.fullmatch(rf"{re.escape(PLANNER_PUBLICATION_INPUT)} ([0-9a-f]{{64}})", lines[-2])
    return marker[1] if marker else None


def coordinator_request_line(body: str) -> str:
    lines = body.strip().splitlines()
    first = lines[0].strip() if lines else ""
    if first.casefold().startswith(COORDINATOR_ROLE_PREFIX.casefold()):
        return first[len(COORDINATOR_ROLE_PREFIX):].strip()
    return first


def is_coordination_feedback(comment: dict) -> bool:
    return bool(
        jira_author_id(comment)
        and comment_body(comment).strip()
        and not is_bot_authored(comment)
        and planner_focus(comment) is None
    )


def plan_application_marker(comment_id: str, plan_digest: str) -> str:
    return f"{PLAN_APPLICATION_PREFIX} {comment_id} {plan_digest}"


def plan_application_started(items: list[dict], comment_id: str, plan_digest: str) -> bool:
    marker = plan_application_marker(comment_id, plan_digest)
    return any(is_bot_authored(item) and marker in comment_body(item).splitlines() for item in items)


def applied_plan_hashes(items: list[dict], plan_digest: str) -> set[str]:
    marker = re.compile(rf"Coordinator plan applied: {re.escape(plan_digest)} ([0-9a-f]{{64}})")
    return {
        match[1] for item in items if is_bot_authored(item)
        for line in comment_body(item).splitlines() if (match := marker.fullmatch(line))
    }


def search_all(jql: str, requested_fields: str = "*all") -> list[dict]:
    """Walk both Jira Cloud cursor pages and Server/DC offset pages."""
    issues: list[dict] = []
    offset = 0
    token = None
    seen_tokens: set[str] = set()
    for _ in range(100):
        args = {"jql": jql, "fields": requested_fields, "limit": PAGE_SIZE}
        if token:
            args["page_token"] = token
        elif offset:
            args["start_at"] = offset
        result = jira_call("jira_search", args)
        if not isinstance(result, dict) or result.get("isError") or result.get("success") is False:
            raise RuntimeError(f"Jira search failed: {jql}")
        page = result.get("issues")
        if not isinstance(page, list):
            raise RuntimeError(f"Jira search returned no issue list: {jql}")
        issues.extend(page)
        next_token = result.get("next_page_token") or result.get("nextPageToken")
        if next_token:
            if next_token in seen_tokens:
                raise RuntimeError("Jira search repeated a page token")
            seen_tokens.add(next_token)
            token = next_token
            continue
        total = result.get("total", -1)
        if isinstance(total, int) and total >= 0 and len(issues) < total:
            offset += len(page)
            if not page:
                raise RuntimeError("Jira search stopped before total")
            continue
        return issues
    raise RuntimeError("Jira search exceeded 100 pages")


def get_issue_with_history(issue_key: str, fields: str, call) -> dict:
    comment_limit = 50
    issue = call("jira_get_issue", {"issue_key": issue_key, "fields": fields, "comment_limit": comment_limit})
    if not isinstance(issue, dict) or issue.get("isError") or issue.get("success") is False:
        raise RuntimeError(f"Jira issue unavailable: {issue_key}")
    # Stock Jira MCP does not expose a comment page offset and may omit the total.
    if len(comments(issue, include_before_reset=True)) >= comment_limit:
        raise IncompleteJiraHistory(
            f"Full Jira comment history is unavailable for {issue_key}. "
            f"Jira MCP returned the configured {comment_limit}-comment safety cap."
        )
    return issue


def get_issue(issue_key: str) -> dict:
    return get_issue_with_history(issue_key, "*all", jira_call)


def linked_issues(issue: dict) -> tuple[set[str], set[str]]:
    """Return (blockers, related) from Jira's directional issue links."""
    blockers: set[str] = set()
    related: set[str] = set()
    for link in value(issue, "issuelinks") or []:
        link_type = link.get("type") or {}
        name = str(link_type.get("name") or "").lower()
        inward = link.get("inwardIssue") or link.get("inward_issue")
        outward = link.get("outwardIssue") or link.get("outward_issue")
        other = key_of(inward or outward)
        if not other:
            continue
        if "relate" in name:
            related.add(other)
        if inward and ("block" in name or "block" in str(link_type.get("inward") or "").lower()):
            blockers.add(other)
    return blockers, related


def cyclic_dependencies(blockers_by_key: dict[str, set[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(key: str) -> bool:
        if key in visiting:
            return True
        if key in visited:
            return False
        visiting.add(key)
        for blocker in blockers_by_key.get(key, set()):
            if blocker in blockers_by_key and visit(blocker):
                return True
        visiting.remove(key)
        visited.add(key)
        return False

    return any(visit(key) for key in blockers_by_key)


def summarize_child(
    issue: dict,
    team_field_id: str | None = None,
    suggested_team_id: str = "",
) -> dict:
    blockers, _ = linked_issues(issue)
    issue_labels = labels(issue)
    assignee = value(issue, "assignee")
    return {
        "key": key_of(issue),
        "summary": value(issue, "summary") or "",
        "status": status_name(issue),
        "status_updated": str(
            value(issue, "statuscategorychangedate") or value(issue, "updated") or ""
        ),
        "phase_labels": sorted(label for label in issue_labels if PHASE_RE.fullmatch(label)),
        "repo_labels": sorted(label for label in issue_labels if is_plan_repo_label(label)),
        "implementation_labeled": False,  # filled by build_snapshot
        "blockers": sorted(blockers),
        "assignee": is_assigned(assignee),
        "assignee_id": assignee_identity(assignee),
        "team_id": team_id(issue, team_field_id) if team_field_id else "",
        "suggested_team_id": (
            suggested_team_id
            if team_field_id and not team_id(issue, team_field_id)
            else ""
        ),
        "description": strip_coordinator_updates(str(value(issue, "description") or ""))[:2000],
    }


def ticket_plan_snapshot(
    children: list[dict],
    team_field_id: str,
    implementation_label: str,
    *, planner_plan: dict | None = None, triage_labels: set[str] | None = None,
) -> dict[str, dict]:
    """Capture direct-child ticket fields that can change the approved plan."""
    routes = delegated_implementations()
    excluded_triage_labels = triage_labels if triage_labels is not None else configured_triage_labels()
    snapshot = {}
    deferred = set((planner_plan or {}).get("deferred_placement_keys", []))
    for issue in sorted(children, key=key_of):
        if key_of(issue) in deferred:
            continue
        blockers, related = linked_issues(issue)
        issue_labels = labels(issue)
        delegated_label = delegated_implementation(issue, team_field_id, routes).get("label")
        priority = value(issue, "priority") or {}
        issue_type = value(issue, "issuetype") or value(issue, "issue_type") or {}
        ticket = {
            "summary": str(value(issue, "summary") or "").strip(),
            "description": strip_coordinator_updates(str(value(issue, "description") or "")),
            "priority": str(priority.get("name") or priority.get("id") or "")
            if isinstance(priority, dict) else str(priority),
            "issue_type": str(issue_type.get("name") or "")
            if isinstance(issue_type, dict) else str(issue_type),
            "team_id": team_id(issue, team_field_id),
            "assignee": assignee_identity(value(issue, "assignee")),
            "phase_labels": sorted(label for label in issue_labels if PHASE_RE.fullmatch(label)),
            "repo_labels": sorted(label for label in issue_labels if is_plan_repo_label(label)),
            "planning_labels": sorted(
                label for label in issue_labels
                if not PHASE_RE.fullmatch(label)
                and not label.startswith("repo:")
                and not label.startswith("dev-bot-coordinator:")
                and label not in {
                    implementation_label, delegated_label, AGENT_READY_LABEL, HUMAN_READY_LABEL,
                    NEEDS_INFO_LABEL, *excluded_triage_labels,
                }
            ),
            "blockers": sorted(blockers),
            "related": sorted(related),
        }
        criteria = acceptance_criteria_fields(issue)
        if criteria:
            ticket["acceptance_criteria"] = criteria
        snapshot[key_of(issue)] = ticket
    return snapshot


def configured_triage_labels() -> set[str]:
    """Return labels emitted by configured triage routes, including completion labels."""
    output = {"triaged"}
    try:
        agents = load_bot_catalog().get("agents", {})
    except (ValueError, OSError):
        return output
    if not isinstance(agents, dict):
        return output

    def add_label(value: object) -> None:
        if isinstance(value, str) and JQL_VALUE_RE.fullmatch(value):
            output.add(value)
        elif isinstance(value, list):
            for item in value:
                add_label(item)

    for agent in agents.values():
        if not isinstance(agent, dict) or agent.get("role") != "triage":
            continue
        for key in ("completion_label", "completion_labels", "output_labels", "added_labels"):
            add_label(agent.get(key))
        trigger = agent.get("trigger")
        jira = trigger.get("jira") if isinstance(trigger, dict) else None
        add_label(jira.get("labels") if isinstance(jira, dict) else None)
        repositories = agent.get("repositories")
        for repository in repositories if isinstance(repositories, list) else []:
            routes = repository.get("jira") if isinstance(repository, dict) else None
            for route in routes if isinstance(routes, list) else []:
                add_label(route.get("labels") if isinstance(route, dict) else None)
    return output


def ticket_plan_changes(
    previous: object,
    current: dict[str, dict],
    implementation_label: str,
) -> dict:
    """Compare membership and plan inputs, ignoring ordinary execution progress."""
    if not isinstance(previous, dict):
        return {
            "baseline_missing": True,
            "added": [],
            "removed": [],
            "changed": [],
        }
    old_keys, new_keys = set(previous), set(current)
    added = [{"key": key, "ticket": current[key]} for key in sorted(new_keys - old_keys)]
    removed = [{"key": key, "ticket": previous[key]} for key in sorted(old_keys - new_keys)]
    changed = []
    plan_fields = {
        "summary",
        "description",
        "acceptance_criteria",
        "priority",
        "issue_type",
        "team_id",
        "phase_labels",
        "repo_labels",
        "planning_labels",
        "blockers",
        "related",
        "assignee",
    }
    for key in sorted(old_keys & new_keys):
        old_ticket = previous[key]
        new_ticket = current[key]
        if not isinstance(old_ticket, dict):
            changed.append({"key": key, "fields": {"ticket": {"before": old_ticket, "after": new_ticket}}})
            continue
        fields_changed = {
            field: {"before": old_ticket.get(field), "after": new_ticket.get(field)}
            for field in sorted(plan_fields)
            if old_ticket.get(field) != new_ticket.get(field)
        }
        # Older task snapshots included bot labels in planning_labels. Ignore
        # those during the one-time snapshot format transition.
        old_planning_labels = old_ticket.get("planning_labels")
        new_planning_labels = new_ticket.get("planning_labels")
        if isinstance(old_planning_labels, list) and isinstance(new_planning_labels, list):
            triage_output = configured_triage_labels()
            old_user_labels = sorted(
                label for label in old_planning_labels
                if label != implementation_label and label not in triage_output
            )
            new_user_labels = sorted(
                label for label in new_planning_labels
                if label != implementation_label and label not in triage_output
            )
            if old_user_labels == new_user_labels:
                fields_changed.pop("planning_labels", None)
        if fields_changed:
            changed.append({"key": key, "fields": fields_changed})
    return {
        "baseline_missing": False,
        "added": added,
        "removed": removed,
        "changed": changed,
    }


def ticket_plan_digest(snapshot: dict[str, dict]) -> str:
    """Bind a published plan approval to the exact ticket state it described."""
    raw = json.dumps(snapshot, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def refinement_search_text(description: str) -> str:
    """Match the Jira search projection of automatic issue links in plain text."""
    description = strip_coordinator_updates(description)
    if any(mark in description for mark in ("\n", "`", "[", "*", "_", "<")):
        return description
    return "\n".join(filter(None, JIRA_REFERENCE_RE.split(description))).strip()


def planner_ticket_snapshot(children: list[dict], team_field_id: str) -> dict[str, dict]:
    """Hash only ticket scope inputs; planner-assigned phase/repo labels are outputs."""
    snapshot = {}
    for issue in sorted(children, key=key_of):
        blockers, related = linked_issues(issue)
        priority = value(issue, "priority") or {}
        issue_type = value(issue, "issuetype") or value(issue, "issue_type") or {}
        ticket = {
            "summary": str(value(issue, "summary") or "").strip(),
            "description": strip_coordinator_updates(str(value(issue, "description") or "")),
            "priority": str(priority.get("name") or priority.get("id") or "") if isinstance(priority, dict) else str(priority),
            "issue_type": str(issue_type.get("name") or "") if isinstance(issue_type, dict) else str(issue_type),
            "team_id": team_id(issue, team_field_id),
            "assignee": assignee_identity(value(issue, "assignee")),
            "blockers": sorted(blockers),
            "related": sorted(related),
        }
        criteria = acceptance_criteria_fields(issue)
        if criteria:
            ticket["acceptance_criteria"] = criteria
        snapshot[key_of(issue)] = ticket
    return snapshot


def assignee_identity(assignee: object) -> str:
    """Return a stable Jira assignee identifier for planner routing."""
    if isinstance(assignee, dict):
        return str(assignee.get("accountId") or assignee.get("name") or assignee.get("key") or "")
    if isinstance(assignee, str):
        return assignee.strip()
    return ""


def current_planner_plan(
    control: dict, children: list[dict], team_field_id: str, repository_names: set[str],
) -> dict:
    """Read the validated planner task document and compare it with live Jira."""
    expected_tickets = {key_of(item) for item in children}
    current_hash = ticket_plan_digest(planner_ticket_snapshot(children, team_field_id))
    items = comments(control)
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from planner_task_document_state import read_state

    stored = read_state(key_of(control), parent_key(control))
    if stored is None or stored["data"].get("status") != "published":
        return {
            "comment_id": None,
            "assignments": {},
            "current": False,
            "input_snapshot_hash": None,
            "current_snapshot_hash": current_hash,
            "plan_version": None,
            "diff": [],
            "questions": [],
            "question_resolutions": [],
            "assumptions": [],
            "tickets": [],
        }
    state = stored["data"]
    placement_required = state.get("validation_manifest", {}).get("placement_required", False)
    plan = state["plan"]
    plan_comment_id = str(state.get("published_comment_id") or "")
    associated = [
        item for item in items
        if str(item.get("id") or "") == plan_comment_id
        and planner_receipt(item) == state["request_comment_id"]
    ]
    if len(associated) != 1:
        return {
            "comment_id": plan_comment_id or None,
            "assignments": {},
            "current": False,
            "input_snapshot_hash": None,
            "current_snapshot_hash": current_hash,
            "plan_version": None,
            "diff": [],
            "questions": [],
            "question_resolutions": [],
            "assumptions": [],
            "tickets": [],
        }
    plan_tickets = plan.get("tickets", [])
    plan_ids = {str(item.get("id") or "") for item in plan_tickets if isinstance(item, dict)}
    from plan_contract import compatibility_assignments, excluded_from_execution, parked_ticket_ids

    excluded = {ticket["id"] for ticket in plan_tickets if excluded_from_execution(ticket)}
    parked = parked_ticket_ids(plan)
    assignments = compatibility_assignments(plan, plan_ids - parked)
    planned_by_id = {
        str(item.get("id") or ""): item for item in plan_tickets if isinstance(item, dict)
    }
    for plan_id, assignment in assignments.items():
        ticket = planned_by_id.get(plan_id, {})
        assignment.update({
            "dependencies": ticket.get("dependencies", []),
            "criterion_ids": ticket.get("criterion_ids", []),
            "definition_of_done": ticket.get("definition_of_done", []),
            "touched_modules": ticket.get("touched_modules", []),
        })
    proposal = {
        "input_snapshot_hash": state["input_snapshot_hash"],
        "input_ticket_snapshot": state["ticket_snapshot"],
        "ticket_assignments": assignments,
        "plan_version": state["plan_version"],
        "diff": plan.get("diff", []),
        "questions": plan.get("questions", []),
        "parking": plan.get("parking", []),
        "question_resolutions": plan.get("question_resolutions", []),
        "assumptions": plan.get("assumptions", []),
        "tickets": plan_tickets,
    }
    for comment in associated:
        plan_comment_id = str(comment.get("id") or "")
        plan_digest = ticket_plan_digest(proposal)
        applying = plan_application_started(items, plan_comment_id, plan_digest)
        applied = applying and bool(applied_plan_hashes(items, plan_digest))
        assignments = proposal.get("ticket_assignments")
        plan_tickets = proposal.get("tickets") if isinstance(proposal.get("tickets"), list) else []
        proposals = {
            str(item.get("id")) for item in plan_tickets
            if isinstance(item, dict) and re.fullmatch(r"P-[1-9][0-9]*", str(item.get("id") or ""))
        }
        removed = {
            str(item.get("id")) for item in plan_tickets
            if isinstance(item, dict) and item.get("action") == "remove_from_epic"
            and re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", str(item.get("id") or ""))
        }
        source_snapshot = proposal["input_ticket_snapshot"]
        manifest = state.get("validation_manifest", {})
        placement_teams = manifest.get("placement_teams")
        split_recommendations = manifest.get("split_recommendations", {})
        deferred_at_draft = set(manifest.get("deferred_placement_keys", []))
        deferred = {
            key_of(child) for child in children
            if placement_required and key_of(child) not in source_snapshot
            and (key_of(child) in deferred_at_draft or (
                is_planning_ticket(child)
                and not has_planning_placement(child, team_field_id, repository_names, placement_teams)
            ))
        }
        generated = {}
        for child in children:
            child_key = key_of(child)
            if child_key in source_snapshot or child_key in deferred:
                continue
            for label in labels(child):
                if not label.startswith(PLAN_TICKET_LABEL_PREFIX):
                    continue
                proposal_id = label.removeprefix(PLAN_TICKET_LABEL_PREFIX)
                if proposal_id not in proposals:
                    continue
                # Older completed tickets can carry a reused P-number.
                marker = f"Coordinator proposal: {key_of(control)}#{plan_comment_id} {proposal_id}"
                if is_planning_ticket(child) or marker in str(value(child, "description") or "").splitlines():
                    generated[proposal_id] = child_key
        generated_keys = set(generated.values())
        original_children = [
            child for child in children
            if key_of(child) not in generated_keys and key_of(child) not in deferred
            and (key_of(child) in source_snapshot or is_planning_ticket(child))
        ]
        original_by_key = {key_of(item): item for item in original_children}
        original_keys = set(original_by_key)
        live_snapshot = planner_ticket_snapshot(original_children, team_field_id)
        current_hash = ticket_plan_digest(live_snapshot)
        expected_plan_ids = (original_keys | proposals | removed) - excluded - parked
        finished_keys = {key_of(child) for child in children if is_complete(child)}
        valid = (
            isinstance(assignments, dict)
            and set(assignments) == expected_plan_ids
        )
        if isinstance(source_snapshot, dict):
            valid = valid and set(source_snapshot) == original_keys | removed
            valid = valid and ticket_plan_digest(source_snapshot) == proposal.get("input_snapshot_hash")
            planned_by_id = {
                str(item.get("id")): item for item in plan_tickets if isinstance(item, dict)
            }
            for key in original_keys & set(source_snapshot):
                if applied and is_complete(original_by_key[key]):
                    continue
                source = source_snapshot[key]
                live = live_snapshot[key]
                if not isinstance(source, dict):
                    valid = False
                    continue
                assignment = assignments.get(key) if isinstance(assignments, dict) else None
                planned_dependencies = set(assignment.get("dependencies", [])) if isinstance(assignment, dict) else set()
                planned_dependencies = {generated.get(dep, dep) for dep in planned_dependencies}
                planned_dependencies &= expected_tickets
                stable_fields = {"priority", "issue_type", "team_id", "assignee", "related", "acceptance_criteria"}
                planned = planned_by_id.get(key, {})
                allowed_text = {(source.get("summary"), source.get("description"))}
                if applying and planned.get("action") in {"refine", "split"}:
                    if applied:
                        allowed_text.clear()
                    approved_summary = str(planned.get("summary") or "").strip()
                    approved_description = str(planned.get("description") or "").strip()
                    allowed_text.update({
                        (approved_summary, approved_description),
                        (approved_summary, refinement_search_text(approved_description)),
                    })
                live_text = (live.get("summary"), live.get("description"))
                if live_text not in allowed_text or any(source.get(field) != live.get(field) for field in stable_fields):
                    valid = False
                if placement_required and key not in excluded:
                    issue = original_by_key[key]
                    if key in split_recommendations:
                        expected = split_recommendations[key]["assignment"]["repos"]
                        if {label[5:] for label in labels(issue) if is_plan_repo_label(label)} != set(expected):
                            valid = False
                    elif requires_placement(issue):
                        expected_repo = (assignment or {}).get("repository")
                        if {label[5:] for label in labels(issue) if is_plan_repo_label(label)} != {expected_repo}:
                            valid = False
                original_blockers = set(source.get("blockers", []))
                actual_blockers = set(live.get("blockers", []))
                if applied and not planned_dependencies - finished_keys <= actual_blockers:
                    valid = False
                if actual_blockers != original_blockers and not (
                    applying and original_blockers <= actual_blockers <= (original_blockers | planned_dependencies)
                ):
                    valid = False
            for key in removed:
                if key in original_keys:
                    continue
                if key not in source_snapshot:
                    valid = False
        else:
            valid = valid and proposal.get("input_snapshot_hash") == current_hash
        if valid:
            for plan_id, assignment in assignments.items():
                if (not isinstance(assignment, dict)
                        or not PHASE_RE.fullmatch(str(assignment.get("phase") or ""))
                        or (assignment.get("repository") not in repository_names and not (
                            placement_required and assignment.get("lane") == "human"
                            and assignment.get("repository") == "" and plan_id in original_by_key
                            and (plan_id in split_recommendations or not requires_placement(original_by_key[plan_id]))
                        ))
                        or assignment.get("lane", "agent") not in {"agent", "human"}):
                    valid = False
                    break
        mapped_assignments = {}
        if isinstance(assignments, dict):
            for plan_id, assignment in assignments.items():
                if plan_id in removed and plan_id not in expected_tickets:
                    continue
                ticket_key = generated.get(plan_id, plan_id)
                mapped = dict(assignment) if isinstance(assignment, dict) else {}
                mapped["dependencies"] = [generated.get(dep, dep) for dep in mapped.get("dependencies", [])]
                mapped_assignments[ticket_key] = mapped
        return {
            "comment_id": str(comment.get("id") or ""),
            "plan_digest": plan_digest,
            "application_started": applying,
            "placement_required": placement_required,
            "input_ticket_snapshot": source_snapshot,
            "assignments": mapped_assignments,
            "generated_tickets": generated,
            "proposal_assignments": {key: assignments[key] for key in proposals if key in assignments},
            "excluded_ticket_keys": sorted(excluded),
            "deferred_placement_keys": sorted(deferred),
            "split_recommendations": split_recommendations,
            "current": bool(valid),
            "input_snapshot_hash": proposal.get("input_snapshot_hash"),
            "current_snapshot_hash": proposal.get("input_snapshot_hash") if isinstance(source_snapshot, dict) else current_hash,
            "plan_version": proposal.get("plan_version"),
            "minor_revision": state.get("minor_revision", 0),
            "diff": proposal.get("diff") if isinstance(proposal.get("diff"), list) else [],
            "questions": proposal.get("questions") if isinstance(proposal.get("questions"), list) else [],
        "parking": plan.get("parking") if isinstance(plan.get("parking"), list) else [],
            "question_resolutions": proposal.get("question_resolutions")
            if isinstance(proposal.get("question_resolutions"), list) else [],
            "assumptions": proposal.get("assumptions") if isinstance(proposal.get("assumptions"), list) else [],
            "tickets": proposal.get("tickets") if isinstance(proposal.get("tickets"), list) else [],
        }
    return {
        "comment_id": None,
        "assignments": {},
        "current": False,
        "input_snapshot_hash": None,
        "current_snapshot_hash": current_hash,
        "plan_version": None,
        "minor_revision": 0,
        "diff": [],
        "questions": [],
        "question_resolutions": [],
        "assumptions": [],
        "tickets": [],
    }


def evaluate(
    control: dict,
    children: list[dict],
    repo_names: set[str],
    implementation_label: str,
    team_field_id: str | None = None,
    delegated_routes: dict[str, dict] | None = None,
    *,
    placement_team_id: str | None = None,
    allow_empty_work: bool = False,
    deferred_placement_keys: frozenset[str] = frozenset(),
    parked_ticket_keys: frozenset[str] = frozenset(),
    prerequisite_children: tuple[dict, ...] = (),
) -> dict:
    """Mechanical plan checks. The agent still judges requirement quality."""
    control_labels = labels(control)
    gaps: list[str] = []
    state_labels = [label for label in control_labels if label in COORD_STATES]
    if len(state_labels) > 1:
        gaps.append("Control ticket has multiple coordinator state labels")
    if any(PHASE_RE.fullmatch(label) for label in control_labels):
        gaps.append("Phase labels belong on implementation tickets, not the control ticket")
    if implementation_label in control_labels:
        gaps.append("Control ticket has the implementation bot label")

    repo_issues = [
        issue for issue in children
        if key_of(issue) not in deferred_placement_keys and requires_placement(issue)
    ] if placement_team_id is not None else [control]
    allowed_repos = {label[5:] for issue in repo_issues for label in labels(issue) if is_plan_repo_label(label)}
    if not allowed_repos and (children or not allow_empty_work) and (placement_team_id is None or repo_issues):
        gaps.append("Control ticket needs one or more allowed repo: labels")
    unknown = allowed_repos - repo_names
    if unknown:
        gaps.append(f"Control ticket has unknown repos: {', '.join(sorted(unknown))}")

    control_team_id = placement_team_id or (team_id(control, team_field_id) if team_field_id else "")
    tickets = [summarize_child(issue, team_field_id, control_team_id) for issue in children]
    parked_keys = set(parked_ticket_keys) | {
        key_of(issue) for issue in children if UNCLARIFIED_LABEL in labels(issue)
    }
    delegated_by_key = {
        key_of(issue): delegated_implementation(issue, team_field_id, delegated_routes or {})
        for issue in children if team_field_id
    }
    for ticket, issue in zip(tickets, children):
        release_labels = {implementation_label, delegated_by_key.get(ticket["key"], {}).get("label")}
        ticket["implementation_labeled"] = bool(release_labels.intersection(labels(issue)))
    by_key = {
        key_of(issue): summarize_child(issue, team_field_id, control_team_id)
        for issue in prerequisite_children
    }
    by_key.update({ticket["key"]: ticket for ticket in tickets})
    phases: dict[str, list[dict]] = defaultdict(list)
    planning_keys = (
        {key_of(issue) for issue in children if is_planning_ticket(issue)}
        - deferred_placement_keys - parked_keys
    )
    for ticket in tickets:
        if (ticket["key"] in deferred_placement_keys or ticket["key"] in parked_keys
                or ticket["status"].lower() in COMPLETE_STATUSES):
            continue
        phase_labels = ticket["phase_labels"]
        if ticket["key"] in planning_keys:
            if not phase_labels:
                gaps.append(f"{ticket['key']} has no phase label")
            elif len(phase_labels) > 1:
                gaps.append(f"{ticket['key']} has multiple phase labels")
        if len(phase_labels) == 1:
            phases[phase_labels[0]].append(ticket)

    if (tickets or not allow_empty_work) and not phases.get("phase:01") and len(planning_keys) == len(tickets):
        gaps.append("No direct Epic child has phase:01")
    blockers_by_key = {key: set(ticket["blockers"]) for key, ticket in by_key.items()}
    if cyclic_dependencies({ticket["key"]: blockers_by_key[ticket["key"]] for ticket in tickets}):
        gaps.append("Implementation ticket dependency links form a cycle")

    def dependency_state(ticket_key: str) -> tuple[list[str], list[str]]:
        incomplete: set[str] = set()
        external: set[str] = set()
        pending = list(blockers_by_key.get(ticket_key, set()))
        visited: set[str] = set()
        while pending:
            blocker = pending.pop()
            if blocker in visited:
                continue
            visited.add(blocker)
            if blocker not in by_key:
                external.add(blocker)
                continue
            dependency = by_key[blocker]
            if dependency["status"].lower() not in COMPLETE_STATUSES:
                incomplete.add(blocker)
            pending.extend(blockers_by_key.get(blocker, set()))
        return sorted(incomplete), sorted(external)

    def prerequisite_history(ticket_key: str) -> list[dict]:
        details: dict[str, dict] = {}
        pending = list(blockers_by_key.get(ticket_key, set()))
        while pending:
            blocker = pending.pop()
            if blocker in details or blocker not in by_key:
                continue
            prerequisite = by_key[blocker]
            details[blocker] = {
                "key": blocker,
                "status": prerequisite["status"],
                "status_updated": prerequisite["status_updated"],
            }
            pending.extend(blockers_by_key.get(blocker, set()))
        return [details[key] for key in sorted(details)]

    incomplete_phases = sorted(
        phase for phase, phase_tickets in phases.items() if any(ticket["status"].lower() not in COMPLETE_STATUSES for ticket in phase_tickets)
    )
    current_phase = incomplete_phases[0] if incomplete_phases else None
    ready: list[dict] = []
    waiting: list[str] = []
    blocked_tickets: list[dict] = []
    human_ready: list[dict] = []
    waiting_reasons: dict[str, list[str]] = {}
    dependency_risks: list[dict] = []
    if not gaps:
        for ticket in tickets:
            if ticket["key"] in deferred_placement_keys or ticket["key"] in parked_keys:
                continue
            incomplete_ancestors, external_ancestors = dependency_state(ticket["key"])
            is_complete = ticket["status"].lower() in COMPLETE_STATUSES
            is_active = ticket["status"].lower() not in START_STATUSES and not is_complete
            if (
                (is_complete or is_active or ticket["implementation_labeled"])
                and (incomplete_ancestors or external_ancestors)
            ):
                prerequisite_details = [
                    {
                        "key": key,
                        "status": by_key[key]["status"],
                        "status_updated": by_key[key]["status_updated"],
                    }
                    for key in incomplete_ancestors
                ]
                dependency_risks.append({
                    "key": ticket["key"],
                    "status": ticket["status"],
                    "assignee_id": ticket["assignee_id"],
                    "status_updated": ticket["status_updated"],
                    "incomplete_prerequisites": incomplete_ancestors,
                    "prerequisite_details": prerequisite_details,
                    "external_prerequisites": external_ancestors,
                })
            if is_complete:
                continue
            if incomplete_ancestors or external_ancestors:
                waiting.append(ticket["key"])
                waiting_reasons[ticket["key"]] = sorted(incomplete_ancestors + external_ancestors)
                continue
            issue_labels = set(labels(next(item for item in children if key_of(item) == ticket["key"])))
            if NEEDS_INFO_LABEL in issue_labels:
                blocked_tickets.append({"key": ticket["key"], "reasons": ["waiting for human clarification"]})
                continue
            if HUMAN_READY_LABEL in issue_labels:
                if ticket["status"].lower() in START_STATUSES:
                    if not ticket["assignee"]:
                        blocked_tickets.append({"key": ticket["key"], "reasons": ["human-ready ticket has no owner"]})
                        continue
                    human_ready.append({
                        "key": ticket["key"],
                        "assignee": ticket["assignee"],
                        "assignee_id": ticket["assignee_id"],
                        "status": ticket["status"],
                        "status_updated": ticket["status_updated"],
                        "dependencies": ticket["blockers"],
                        "prerequisite_history": prerequisite_history(ticket["key"]),
                    })
                continue
            if AGENT_READY_LABEL not in issue_labels or ticket["implementation_labeled"]:
                continue
            child_repos = {label[5:] for label in ticket["repo_labels"]}
            blockers: list[str] = []
            if child_repos and (child_repos - allowed_repos or child_repos - repo_names):
                blockers.append("repo label is outside the control ticket's allowlist")
            if ticket["status"].lower() not in START_STATUSES:
                blockers.append(f"status {ticket['status']} is not not-started")
            if ticket["assignee"]:
                blockers.append("ticket is not unassigned")
            if team_field_id and ticket["team_id"] != control_team_id and not delegated_by_key.get(ticket["key"]):
                if ticket["team_id"]:
                    blockers.append("ticket belongs to another Jira Team and must stay human-routed")
                else:
                    blockers.append(
                        f"ticket has no Jira Team; suggested team ID is {control_team_id}"
                    )
            if blockers:
                blocked_tickets.append({"key": ticket["key"], "reasons": blockers})
                continue
            ready.append({"key": ticket["key"], "repo_candidates": sorted(child_repos or allowed_repos)})

    return {
        "state": state_labels[0] if len(state_labels) == 1 else None,
        "allowed_repos": sorted(allowed_repos),
        "current_phase": current_phase,
        "gaps": gaps,
        "ready": ready if not gaps else [],
        "human_ready": human_ready if not gaps else [],
        "waiting": waiting,
        "waiting_reasons": waiting_reasons,
        "dependency_risks": dependency_risks,
        "blocked_tickets": blocked_tickets,
        "tickets": tickets,
        "parked": sorted(parked_keys),
    }
