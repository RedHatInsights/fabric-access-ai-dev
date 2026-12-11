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
