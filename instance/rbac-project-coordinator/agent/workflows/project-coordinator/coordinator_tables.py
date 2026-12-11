"""Build the Coordinator's on-demand Jira tables."""

import json
import re
import textwrap

from coordinator_helpers import acceptance_criteria_fields, comment_body, key_of, value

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
    """Keep Jira text on one line and escape Markdown table delimiters."""
    return re.sub(r"([\\|`*_\[\]<>])", r"\\\1", " ".join(text.split()))


def jira_field_text(field: object) -> str:
    text = comment_body({"body": field})
    # ADF without readable text can fall back to JSON in the comment parser.
    if isinstance(field, dict) and text.startswith("{") and text == json.dumps(field, sort_keys=True):
        return ""
    return text


def ticket_key_order(ticket: dict) -> tuple[str, int]:
    project, _, number = key_of(ticket).rpartition("-")
    return project, int(number) if number.isdecimal() else 0


def ticket_table(tickets: list[dict]) -> str:
    if not tickets:
        return "The Epic has no direct work tickets."
    rows = ["| Ticket | Short description | Acceptance criteria |", "| --- | --- | --- |"]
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
        rows.append(f"| {table_cell(key_of(ticket))} | {table_cell(short_description)} | {table_cell(acceptance)} |")
    return bounded_table(rows, "tickets")


def agent_table(agents: dict) -> str:
    if not agents:
        return "The shared catalog has no agents."
    rows = ["| Agent | Repositories |", "| --- | ---: |"]
    for name, agent in sorted(agents.items()):
        repositories = {
            repo["name"] for repo in agent.get("repositories") or []
            if isinstance(repo, dict) and isinstance(repo.get("name"), str) and repo["name"]
        }
        rows.append(f"| {table_cell(name)} | {len(repositories)} |")
    return bounded_table(rows, "agents")


def bounded_table(rows: list[str], item_name: str) -> str:
    size = 0
    for index, row in enumerate(rows):
        size += len(row.encode("utf-16-le")) // 2 + 1
        if size > TABLE_BODY_LIMIT - 160:
            remaining = len(rows) - index
            return "\n".join(rows[:index]) + (
                f"\n\n{remaining} more {item_name} omitted to fit this Jira comment. "
                f"Open the {'Epic' if item_name == 'tickets' else 'shared catalog'} for the full list."
            )
    return "\n".join(rows)
