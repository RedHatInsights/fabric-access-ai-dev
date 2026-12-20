"""Validate catalog comment triggers and preserve the choices made at approval."""

from __future__ import annotations

import json
import re

from coordinator_helpers import (
    PLAN_APPLICATION_PREFIX,
    comment_body,
    comments,
    is_bot_authored,
    is_coordination_feedback,
)

DEFAULT_AGENTS = {"triage": "coordinator", "implementation": "rbac-config", "review": "rbac-config-review"}
ROUTE_ROLES = {"triage": "triage", "implementation": "implementation", "review": "reviewer"}
AGENT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
ROUTE_MARKER = "Coordinator agent selection:"
APPLYING_HEADING = "COORDINATOR: Coordinator update - Applying approved plan"

STEP_SETTINGS_MARKER = "Coordinator step settings:"
TRIAGE_MODES = ("false", "only-unclear", "always")
TRIAGE_MODE_ALIASES = {"unclear": "only-unclear", "only unclear": "only-unclear",
                       "only for unclear tickets": "only-unclear"}
STEP_AGENTS = {
    "triage": {
        "built-in": (DEFAULT_AGENTS["triage"],),
        "fullsend": ("fullsend-triage",),
    },
    "review": {
        "review": (DEFAULT_AGENTS["review"],),
        "fullsend": ("fullsend-review",),
        "both": (DEFAULT_AGENTS["review"], "fullsend-review"),
    },
    "verify": {"review-bot": (DEFAULT_AGENTS["review"],)},
}
STEP_ALIASES = {
    "triage": {"builtin": "built-in", "coordinator": "built-in", "fullsend-triage": "fullsend"},
    "review": {"review-bot": "review", "review bot": "review", "rbac-config-review": "review",
               "fullsend-review": "fullsend", "bot fullsend": "fullsend"},
    "verify": {"review": "review-bot", "review bot": "review-bot", "rbac-config-review": "review-bot"},
}
RESOLVE_SETTINGS = {
    "resolve-answers": {"auto-factual": (), "confirm-all": ()},
    "resolve-after-triage": {"false": (), "true": ()},
    "resolve-on-unblock": {"true": (), "false": ()},
    "resolve-on-comments": {"false": (), "true": ()},
    "resolve-comment-limit": {"30 20 10 5 100": ()},
}


def stage_agents(stage: str, value: str) -> list[str]:
    """Single choice for triage and implementation, a list for review."""
    agents = [name.strip().lower() for name in value.split(",")]
    if (stage != "review" and len(agents) != 1
            or len(agents) != len(set(agents))
            or any(not AGENT_NAME_RE.fullmatch(name) for name in agents)):
        if stage == "review":
            raise ValueError("Select distinct catalog reviewers separated by commas")
        raise ValueError(f"Select one catalog agent for {stage}")
    return sorted(agents)


def approval_choices(control, approval_id, plan_comment_id, approval_re, request_line) -> dict[str, str]:
    """Accumulate stage choices from the same human approvals as the diff."""
    choices: dict[str, str] = {}
    after_plan = False
    for comment in comments(control):
        ident = str(comment.get("id") or "")
        if ident == str(plan_comment_id):
            after_plan = True
        body = comment_body(comment)
        if after_plan and approval_re.fullmatch(request_line(body)) and is_coordination_feedback(comment):
            seen = set()
            for line in body.strip().splitlines()[1:]:
                stage, sep, name = line.partition(":")
                stage, name = stage.strip().lower(), name.strip().lower()
                if not sep or stage not in DEFAULT_AGENTS:
                    continue
                if stage in seen:
                    raise ValueError(f"Use one {stage} line per approval")
                seen.add(stage)
                choices[stage] = ",".join(stage_agents(stage, name))
        if ident == approval_id:
            break
    return choices


def comment_route(catalog: dict, stage: str, agent_name: str, repository: str | None = None) -> tuple[str, list[str]]:
    """Read one stage trigger and, for Jira, its repository labels."""
    agents = catalog["agents"]
    coordinator = agents.get("rbac-project-coordinator") or {}
    agent = agents.get(agent_name)
    teams = coordinator.get("teams")
    agent_teams = agent.get("teams") if isinstance(agent, dict) else None
    if (not isinstance(teams, list) or len(teams) != 1 or not isinstance(agent_teams, list)
            or teams[0] not in agent_teams or agent.get("role") != ROUTE_ROLES[stage]):
        raise ValueError(f"{agent_name} is not a {stage} agent for the Coordinator's team")
    host = "github" if stage == "review" else "jira"
    trigger = agent.get("trigger")
    section = trigger.get(host) if isinstance(trigger, dict) else None
    command = section.get("comment") if isinstance(section, dict) else None
    if not isinstance(command, str) or not re.fullmatch(r"/[a-z][a-z0-9-]*", command):
        raise ValueError(f"{agent_name} must define a {host} slash command for {stage}")
    if repository is None:
        return command, []
    entries = agent.get("repositories")
    matches = [item for item in entries if isinstance(item, dict) and item.get("name") == repository] if isinstance(entries, list) else []
    if len(matches) != 1:
        raise ValueError(f"{agent_name} does not have a unique route for {repository}")
    if host == "github":
        return command, []
    jira = matches[0].get("jira")
    if not isinstance(jira, list) or not jira:
        raise ValueError(f"{agent_name} must provide Jira repository labels for {repository}")
    trigger_labels: set[str] = set()
    for entry in jira:
        values = entry.get("labels") if isinstance(entry, dict) else None
        if not isinstance(values, list) or not values or any(
            not isinstance(value, str) or not re.fullmatch(r"repo:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value)
            for value in values
        ):
            raise ValueError(f"{agent_name} needs qualified Jira repository labels for {repository}")
        trigger_labels.update(values)
    return command, sorted(trigger_labels)


def alternative_agents(catalog: dict, stage: str, tickets: list[dict]) -> list[str]:
    """Offer catalog agents that can handle every applicable ticket in this plan."""
    repositories = {
        ticket["routing"].get("repository")
        for ticket in tickets
        if ticket.get("action") != "remove_from_epic"
        and (stage != "implementation" or (
            ticket["routing"].get("lane") == "agent" and not ticket["routing"].get("agent")
        ))
    }
    if not repositories or None in repositories:
        return []
    alternatives = []
    for name in sorted(catalog["agents"]):
        if name == DEFAULT_AGENTS[stage] or not AGENT_NAME_RE.fullmatch(name):
            continue
        try:
            for repository in sorted(repositories):
                comment_route(catalog, stage, name, repository)
        except ValueError:
            continue
        alternatives.append(name)
    return alternatives


def agent_selection_marker(plan_digest: str, choices: dict[str, str]) -> str:
    options = json.dumps(choices, sort_keys=True, separators=(",", ":"))
    return f"{ROUTE_MARKER} {plan_digest} {options}"


def stored_agent_choices(control: dict, plan_digest: str | None = None) -> dict[str, str] | None:
    """Find the latest selection recorded by the authenticated Coordinator."""
    items = comments(control)
    applicable: set[str] = {plan_digest} if plan_digest is not None else set()
    if plan_digest is None:
        for item in items:
            lines = comment_body(item).strip().splitlines()
            if not lines or lines[0] != "COORDINATOR: Coordinator update - Applied approved plan":
                continue
            for line in lines[1:]:
                match = re.fullmatch(r"Coordinator plan applied: ([0-9a-f]{64}) [0-9a-f]{64}", line)
                if match and is_bot_authored(item):
                    applicable.add(match[1])
    # Direct minor revisions retain the approved agent choices from their
    # parent digest without reopening the original plan-application comment.
    changed = True
    while changed:
        changed = False
        for item in items:
            if not is_bot_authored(item):
                continue
            for line in comment_body(item).splitlines():
                match = re.fullmatch(
                    r"Coordinator plan minor revision: ([0-9a-f]{64}) ([0-9a-f]{64})", line.strip(),
                )
                if match and match[2] in applicable and match[1] not in applicable:
                    applicable.add(match[1])
                    changed = True
    for item in reversed(items):
        lines = comment_body(item).strip().splitlines()
        if not lines or lines[0] != APPLYING_HEADING:
            continue
        for line in lines[1:]:
            if not line.startswith(ROUTE_MARKER + " "):
                continue
            digest, _, payload = line.removeprefix(ROUTE_MARKER + " ").partition(" ")
            if digest not in applicable:
                continue
            if not any(re.fullmatch(rf"{re.escape(PLAN_APPLICATION_PREFIX)} [1-9][0-9]* {re.escape(digest)}", marker)
                       for marker in lines[1:]) or not is_bot_authored(item):
                continue
            choices = json.loads(payload)
            if (not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(choices, dict)
                    or any(stage not in DEFAULT_AGENTS or not isinstance(value, str)
                           for stage, value in choices.items())):
                raise ValueError("Saved Coordinator agent selection is invalid")
            return {stage: ",".join(stage_agents(stage, value)) for stage, value in choices.items()}
    return None


def step_options(catalog: dict) -> dict[str, dict[str, tuple[str, ...]]]:
    """Resolve the command's available choices for the Coordinator's catalog Team."""
    agents = catalog["agents"]
    team = agents["rbac-project-coordinator"]["teams"][0]
    active = {DEFAULT_AGENTS["triage"]}
    review_name = DEFAULT_AGENTS["review"]
    review_bot = agents.get(review_name)
    if isinstance(review_bot, dict) and review_bot.get("role") == "reviewer" and team in (review_bot.get("teams") or []):
        trigger = (review_bot.get("trigger") or {}).get("github") or {}
        if trigger.get("labels") and review_bot.get("repositories"):
            active.add(review_name)
    for stage in ("triage", "review"):
        (name,) = STEP_AGENTS[stage]["fullsend"]
        agent = agents.get(name)
        if not isinstance(agent, dict):
            continue
        for repository in agent.get("repositories") or []:
            if not isinstance(repository, dict) or not repository.get("name"):
                continue
            try:
                comment_route(catalog, stage, name, repository["name"])
            except ValueError:
                continue
            active.add(name)
            break
    options = {
        step: {option: selected for option, selected in choices.items() if active.issuperset(selected)}
        for step, choices in STEP_AGENTS.items()
    }
    return {"triage-mode": dict.fromkeys(TRIAGE_MODES, ()), **options, **RESOLVE_SETTINGS}


def parse_step_changes(text: str, options: dict) -> dict[str, str]:
    changes = {}
    for part in text.split(","):
        fields = part.strip().lower().split()
        if fields and fields[0] == "resolve":
            if len(fields) < 3 or fields[1] not in {"answers", "after-triage", "on-unblock", "on-comments", "comment-limit"}:
                raise ValueError("Use resolve answers, after-triage, on-unblock, on-comments, or comment-limit settings")
            stage = "resolve-" + fields[1]
            value = " ".join(fields[2:])
            if stage == "resolve-comment-limit":
                numbers = value.split()
                if len(numbers) != 5 or any(not item.isdigit() for item in numbers):
                    raise ValueError("resolve comment-limit needs five integers: control epic child external total")
                caps = [int(item) for item in numbers]
                if any(item < 1 or item > 50 for item in caps[:4]) or not 1 <= caps[4] <= 100:
                    raise ValueError("Each issue limit must be 1–50 and the total limit must be 1–100")
                value = " ".join(str(item) for item in caps)
            if value not in options.get(stage, {}):
                if stage != "resolve-comment-limit":
                    available = ", ".join(options.get(stage, {})) or "none"
                    raise ValueError(f"{value} is unavailable for {stage}. Available settings are {available}.")
            if stage in changes:
                raise ValueError(f"Specify {stage} once per command")
            changes[stage] = value
            continue
        fields = part.strip().lower().split(maxsplit=1)
        if not fields or (fields[0] not in options and fields[0] != "triage-agent"):
            raise ValueError("Use a step and its setting for each change. Separate changes with commas.")
        if len(fields) == 1:
            setting = "triage" if fields[0] == "triage-agent" else fields[0]
            available = ", ".join(options[setting]) or "none"
            raise ValueError(f"Choose a value for {fields[0].capitalize()}. Available settings are {available}.")
        stage, value = fields
        if stage == "triage-agent":
            stage = "triage"
        elif stage in {"triage", "triage-mode"}:
            value = TRIAGE_MODE_ALIASES.get(value, value)
            if value in TRIAGE_MODES:
                stage = "triage-mode"
        if stage in changes:
            raise ValueError(f"Specify {stage} once per command")
        value = STEP_ALIASES.get(stage, {}).get(value, value)
        if value not in options[stage]:
            available = ", ".join(options[stage]) or "none"
            raise ValueError(f"{value} is unavailable for {stage}. Available settings are {available}.")
        changes[stage] = value
    return changes


def recorded_step_changes(control: dict, history: list[dict] | None = None) -> dict[str, tuple[int, str]]:
    """Read each step's latest authenticated receipt, ordered by the Jira request ID."""
    selections: dict[str, tuple[int, str]] = {}
    allowed_values = {**STEP_AGENTS, "triage-mode": TRIAGE_MODES, **RESOLVE_SETTINGS}
    for item in comments(control) if history is None else history:
        if not is_bot_authored(item):
            continue
        lines = comment_body(item).strip().splitlines()
        if len(lines) < 3 or not lines[0].startswith("COORDINATOR: Coordinator update - Step settings #"):
            continue
        receipt = re.fullmatch(r"Coordinator action: reply-([1-9][0-9]*)", lines[-1])
        if not receipt or not lines[-2].startswith(STEP_SETTINGS_MARKER + " "):
            continue
        changes = json.loads(lines[-2].removeprefix(STEP_SETTINGS_MARKER + " "))
        if not isinstance(changes, dict) or any(
            stage not in allowed_values or not isinstance(value, str)
            or (value not in allowed_values[stage] and not (
                stage == "resolve-comment-limit"
                and re.fullmatch(r"(?:[1-9]|[1-4][0-9]|50) (?:[1-9]|[1-4][0-9]|50) "
                                 r"(?:[1-9]|[1-4][0-9]|50) (?:[1-9]|[1-4][0-9]|50) "
                                 r"(?:[1-9]|[1-9][0-9]|100)", value)
            ))
            for stage, value in changes.items()
        ):
            raise ValueError("Stored Coordinator step settings are invalid")
        request_id = int(receipt[1])
        for stage, value in changes.items():
            if stage not in selections or request_id > selections[stage][0]:
                selections[stage] = request_id, value
    return selections


def effective_step_settings(
    control: dict, options: dict, *, changes: dict[str, str] | None = None, request_id: int = 0,
    comment_history: list[dict] | None = None,
) -> tuple[dict[str, str | None], set[str]]:
    recorded = recorded_step_changes(control, comment_history)
    legacy = stored_agent_choices(control) or {} if comment_history is None else {}
    for stage, value in (changes or {}).items():
        if stage not in recorded or request_id > recorded[stage][0]:
            recorded[stage] = request_id, value
    settings = {}
    explicit = set()
    for stage, available in options.items():
        saved = recorded.get(stage)
        selected = saved[1] if saved else None
        if not saved and stage in legacy:
            legacy_agents = set(stage_agents(stage, legacy[stage]))
            selected = next((name for name, agents in available.items() if set(agents) == legacy_agents), None)
        if stage == "resolve-comment-limit" and isinstance(selected, str) and re.fullmatch(
            r"(?:[1-9]|[1-4][0-9]|50) (?:[1-9]|[1-4][0-9]|50) "
            r"(?:[1-9]|[1-4][0-9]|50) (?:[1-9]|[1-4][0-9]|50) "
            r"(?:[1-9]|[1-9][0-9]|100)", selected,
        ):
            explicit.add(stage)
        elif selected in available:
            explicit.add(stage)
        else:
            selected = next(iter(available), None)
        settings[stage] = selected
    return settings, explicit
