"""Build the Coordinator's on-demand Jira tables."""

import json
import re
import textwrap
from collections import defaultdict

from coordinator_agent_routes import DEFAULT_AGENTS
from coordinator_helpers import (
    REVIEW_STATUSES, acceptance_criteria_fields, comment_body, is_complete, key_of, status_name, summarize_child, value,
)

MARKDOWN_HEADING = re.compile(r"^(?:#{1,6}[ \t]+|h[1-6]\.[ \t]+)", re.IGNORECASE)
AC_HEADING = re.compile(r"(?:acceptance criteria|ac|definition of done)(?:\s*:\s*(.*))?", re.IGNORECASE)
NEXT_SECTION = re.compile(
    r"(?:background|context|summary|verification|testing|out of scope|dependencies|"
    r"implementation notes|references|notes)(?:\s*:.*)?",
    re.IGNORECASE,
)


# Leave room below Jira's comment limit for the heading, next steps and actions.
TABLE_BODY_LIMIT = 27_000


def table_cell(text: str) -> str:
    """Keep Jira text on one line and prevent it from adding table columns."""
    # Jira's Markdown converter splits on ASCII pipes even when escaped.
    text = " ".join(text.split()).replace("|", "｜")
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", text)


def jira_field_text(field: object, *, include_link_targets: bool = False) -> str:
    text = comment_body(
        {"body": field}, preserve_hard_breaks=include_link_targets, include_link_targets=include_link_targets,
    )
    # ADF without readable text can fall back to JSON in the comment parser.
    if isinstance(field, dict) and text.startswith("{") and text == json.dumps(field, sort_keys=True):
        return ""
    return text


def ticket_key_order(ticket: dict) -> tuple[str, int]:
    project, _, number = key_of(ticket).rpartition("-")
    return project, int(number) if number.isdecimal() else 0


def ticket_table(tickets: list[dict], *, limit: int = TABLE_BODY_LIMIT) -> str:
    if not tickets:
        return "The Epic has no direct work tickets."
    rows = ["| Ticket | Jira status | Short description | Acceptance criteria |", "| --- | --- | --- | --- |"]
    for ticket in sorted(tickets, key=ticket_key_order):
        description = jira_field_text(value(ticket, "description"))
        overview, inline_criteria = [], []
        in_criteria = False
        for line in description.splitlines():
            line = line.strip()
            heading = MARKDOWN_HEADING.sub("", line).replace("**", "").replace("__", "")
            match = AC_HEADING.fullmatch(heading)
            if match:
                in_criteria = True
                if match[1]:
                    inline_criteria.append(match[1])
                continue
            if in_criteria and (MARKDOWN_HEADING.match(line) or NEXT_SECTION.fullmatch(heading)):
                break
            (inline_criteria if in_criteria else overview).append(line)

        short_description = " ".join(overview).strip() or str(value(ticket, "summary") or "")
        short_description = textwrap.shorten(short_description, width=220, placeholder="…") or "Not specified"
        criteria = [
            jira_field_text(field["value"]) for field in acceptance_criteria_fields(ticket)
        ]
        criteria.append("\n".join(inline_criteria))
        lines = dict.fromkeys(
            criterion for text in criteria for line in text.splitlines()
            if (criterion := line.lstrip("-*• ").strip())
        )
        acceptance = " • ".join(lines) or "Not specified"
        if len(acceptance) > 800:
            acceptance = acceptance[:799].rstrip() + "…"
        rows.append(
            f"| {table_cell(key_of(ticket))} | {table_cell(status_name(ticket)) or 'Unknown'} | "
            f"{table_cell(short_description)} | {table_cell(acceptance)} |"
        )
    return bounded_table(rows, "tickets", limit=limit)


def dependency_graph(issues: list[dict], *, limit: int) -> str:
    """Render each ticket under its phase, nesting Jira prerequisites below it."""
    tickets = {ticket["key"]: ticket for issue in issues if (ticket := summarize_child(issue))["key"]}
    if not tickets:
        return "The Epic has no direct work tickets."
    phases = defaultdict(set)
    phase_by_key = {}
    for key, ticket in tickets.items():
        labels = ticket["phase_labels"]
        phase = f"Phase {int(labels[0].split(':')[1])}" if len(labels) == 1 else "Unphased"
        phase_by_key[key] = phase
        phases[labels[0] if len(labels) == 1 else ""].add(key)

    lines = ["Nested tickets are prerequisites of the ticket above them."]
    size = comment_units(lines[0])
    expanded = set()
    for phase in sorted(phases, key=lambda phase: (not phase, phase)):
        keys = phases[phase]
        prerequisites = {blocker for key in keys for blocker in tickets[key]["blockers"]}
        # Start with the tickets that no other ticket in this phase depends on.
        # Visit remaining tickets separately so circular links are visible too.
        order = sorted(keys - prerequisites, key=lambda key: ticket_key_order(tickets[key]))
        order += sorted(keys & prerequisites, key=lambda key: ticket_key_order(tickets[key]))
        heading = f"\n**{phase_by_key[order[0]]}**\n"
        size += comment_units(heading) + 1
        lines.append(heading)
        for key in order:
            if key in expanded:
                continue
            stack = [(key, ())]
            while stack:
                node, ancestors = stack.pop()
                detail = ""
                if node not in tickets:
                    detail = " (outside this Epic's work tickets)"
                elif node not in keys:
                    detail = f" ({phase_by_key[node]})"
                elif node in ancestors:
                    detail = " (circular dependency)"
                elif node in expanded:
                    detail = " (shown above)"
                else:
                    expanded.add(node)
                    blockers = sorted(
                        tickets[node]["blockers"], key=lambda blocker: ticket_key_order({"key": blocker}), reverse=True,
                    )
                    stack.extend((blocker, (*ancestors, node)) for blocker in blockers)
                # The Jira MCP Markdown converter only recognizes top-level lists.
                # Use visible indentation and a bullet for child rows in Jira.
                bullet = "\u2003\u2003" * len(ancestors) + "• " if ancestors else "- "
                line = f"{bullet}{table_cell(node)}{detail}"
                size += comment_units(line) + 1
                if size > limit - 160:
                    return "\n".join(lines).rstrip() + "\n\nMore dependencies omitted to fit this Jira comment."
                lines.append(line)
    return "\n".join(lines)


def project_status_table(
    assessment: dict,
    placement_needed: list[str],
    plan_pending: bool,
    triage_needed: list[str],
    release_pending: bool,
    *,
    placement_enabled: bool,
    draft_done: bool,
    triage_pending: bool,
    release_done: bool,
    limit: int = TABLE_BODY_LIMIT,
) -> str:
    rows = ["| Step | Phase | Tickets |", "| --- | --- | --- |"]
    jira_statuses = {ticket["key"]: table_cell(ticket["status"]) for ticket in assessment["tickets"]}

    def add_row(step, phase="", keys=(), *, active=False, done=False):
        name = step
        if done:
            name = f"**{step} · Done**"
        elif active:
            name = f"**{step} · Active**"
        ordered_keys = sorted(keys, key=lambda key: ticket_key_order({"key": key}))
        tickets = ", ".join(f"{key} ({jira_statuses.get(key) or 'Unknown status'})" for key in ordered_keys)
        rows.append(f"| {name} | {phase or '—'} | {tickets or '—'} |")

    add_row(
        "Jira ticket placement", keys=placement_needed, active=bool(placement_needed),
        done=placement_enabled and not placement_needed,
    )
    add_row("Plan draft", active=not placement_needed and not triage_pending, done=draft_done)
    add_row("Triage (partial)", keys=triage_needed, active=triage_pending, done=draft_done and not triage_pending)

    phases = defaultdict(list)
    step_tickets = {step: defaultdict(list) for step in ("Implementation", "Review", "Release pending")}
    running_phases = set()
    implementation_statuses = {"in progress", "implementing"}
    ready_keys = {ticket["key"] for section in ("ready", "human_ready") for ticket in assessment[section]}
    for ticket in assessment["tickets"]:
        phase_labels = ticket["phase_labels"]
        phase = phase_labels[0] if len(phase_labels) == 1 else ""
        phases[phase].append(ticket)
        status = ticket["status"].strip().casefold()
        if is_complete(ticket):
            step = "Release pending"
        elif status in REVIEW_STATUSES:
            step = "Review"
        elif phase or ticket["implementation_labeled"] or status in implementation_statuses:
            step = "Implementation"
            if ticket["implementation_labeled"] or status in implementation_statuses:
                running_phases.add(phase)
        else:
            continue
        step_tickets[step][phase].append(ticket["key"])

    completed_phases = {phase for phase, tickets in phases.items() if all(is_complete(ticket) for ticket in tickets)}
    implemented_phases = {
        phase for phase, tickets in phases.items()
        if all(is_complete(ticket) or ticket["status"].strip().casefold() in REVIEW_STATUSES for ticket in tickets)
    }
    done_phases = {"Implementation": implemented_phases, "Review": completed_phases}
    for step, finished in done_phases.items():
        for phase in finished:
            step_tickets[step][phase] = [ticket["key"] for ticket in phases[phase]]

    for step, groups in step_tickets.items():
        if not groups:
            if step == "Release pending":
                add_row(step, active=release_pending, done=release_done)
            else:
                add_row(step)
        for phase, keys in sorted(groups.items()):
            display_phase = phase
            done = phase in done_phases.get(step, ())
            active = step == "Review"
            if step == "Implementation":
                active = phase in running_phases or (
                    not plan_pending and not ready_keys.isdisjoint(keys)
                )
            elif step == "Release pending":
                active = release_pending
                done = release_done
                if phase and phase in completed_phases:
                    display_phase = f"{phase} (complete)"
            add_row(step, display_phase, keys, active=active, done=done)
    return bounded_table(rows, "tickets", limit=limit)


def trigger_cell(trigger: object) -> str:
    if not isinstance(trigger, dict):
        return "—"
    lines = []
    delimiters = str.maketrans({"|": "｜", "`": "′"})
    for provider, title in (("jira", "Jira"), ("github", "GitHub"), ("gitlab", "GitLab")):
        config = trigger.get(provider)
        if not isinstance(config, dict):
            continue
        for key, label in (("labels", "labels"), ("comment", "comment"), ("eligible_authors", "authors")):
            values = config.get(key)
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list):
                continue
            delimiter = "" if key == "comment" else "`"
            text = ", ".join(
                f"{delimiter}{' '.join(value.split()).translate(delimiters)}{delimiter}"
                for value in values if isinstance(value, str) and value.strip()
            )
            if text:
                repository_label = (
                    " + repository label"
                    if provider == "jira" and key == "labels" and trigger.get("use_repository_label") is True
                    else ""
                )
                lines.append(f"{title} {label} {text}{repository_label}")
    return " · ".join(lines) or "—"


def render_agent_catalog(catalog: dict) -> str:
    agents = catalog["agents"]
    if not agents:
        return "The shared catalog has no agents."
    teams = catalog.get("teams", {})
    rows = ["| Agent | Team | Role | Trigger | Repositories |", "| --- | --- | --- | --- | --- |"]
    for name, entry in sorted(agents.items()):
        agent = entry if isinstance(entry, dict) else {}
        team_names = []
        refs = agent.get("teams")
        for ref in refs if isinstance(refs, list) else []:
            team = teams.get(ref) if isinstance(teams, dict) and isinstance(ref, str) else None
            if isinstance(team, dict) and isinstance(team.get("name"), str):
                team_names.append(table_cell(team["name"]))
        role = table_cell(agent["role"]) if isinstance(agent.get("role"), str) else "—"
        configured_repos = agent.get("repositories")
        repositories = sorted({
            repo["name"] for repo in configured_repos
            if isinstance(repo, dict) and isinstance(repo.get("name"), str) and repo["name"]
        }) if isinstance(configured_repos, list) else []
        repository_names = ", ".join(table_cell(repo) for repo in repositories)
        trigger = trigger_cell(agent.get("trigger"))
        rows.append(f"| {table_cell(name)} | {', '.join(team_names) or '—'} | {role} | {trigger} | {repository_names or '—'} |")
    return bounded_table(rows, "agents")


def catalog_team_step_rows(catalog: dict, control_team: str) -> list[str]:
    """Show the other Teams' available routes without a control-ticket setting."""
    rows = []
    for team_ref, team in sorted(catalog["teams"].items(), key=lambda item: item[1]["name"]):
        if team_ref == control_team:
            continue
        providers = {"Triage agent": ("triage", "jira"), "Review": ("reviewer", "github")}
        step_choices = {"Triage agent": ["built-in"], "Review": [], "Verify": []}
        step_triggers = {"Triage agent": ["/coord triage"], "Review": [], "Verify": []}
        for name, agent in sorted(catalog["agents"].items()):
            if team_ref not in agent["teams"]:
                continue
            for step, (role, provider) in providers.items():
                trigger = agent.get("trigger", {}).get(provider, {})
                if agent["role"] != role or not (trigger.get("labels") or trigger.get("comment")):
                    continue
                step_choices[step].append(table_cell(name))
                step_triggers[step].append(trigger_cell({provider: trigger}))
                if step == "Review" and name == DEFAULT_AGENTS["review"] and trigger.get("labels"):
                    step_choices["Verify"].append("review-bot")
                    step_triggers["Verify"].append("/review-bot verify on the PR")
        for step, choices in step_choices.items():
            rows.append(
                f"| {step} | {table_cell(team['name'])} | — | "
                f"{', '.join(choices) or '—'} | {' · '.join(step_triggers[step]) or '—'} |"
            )
    return rows


def comment_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def bounded_table(rows: list[str], item_name: str, *, limit: int = TABLE_BODY_LIMIT) -> str:
    size = 0
    for index, row in enumerate(rows):
        size += comment_units(row) + 1
        if size > limit - 160:
            remaining = len(rows) - index
            return "\n".join(rows[:index]) + (
                f"\n\n{remaining} more {item_name} omitted to fit this Jira comment. "
                f"Open the {'Epic' if item_name == 'tickets' else 'shared catalog'} for the full list."
            )
    return "\n".join(rows)
