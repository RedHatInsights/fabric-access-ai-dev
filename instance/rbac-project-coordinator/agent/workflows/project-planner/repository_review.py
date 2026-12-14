"""Validate and render the planner's early Jira ticket repository review."""

from __future__ import annotations

from coordinator_helpers import requires_placement


def exempt_tickets(manifest: dict) -> set[str]:
    if not manifest.get("placement_required"):
        return set()
    return {item["key"] for item in manifest["implementation_tickets"] if not requires_placement(item)}


def unresolved_tickets(tickets: list[dict], manifest: dict, hints: set[str]) -> list[str]:
    exempt = exempt_tickets(manifest)
    return sorted(
        item["ticket_id"] for item in tickets if item["ticket_id"] not in exempt
        and (item["repository"] is None or f"repo:{item['repository']}" not in hints)
    )

def validate_review(review: dict, manifest: dict) -> list[str]:
    entries = review.get("tickets") if isinstance(review, dict) else None
    if not isinstance(entries, list):
        return ["repository review must have a tickets list"]
    expected = {item["key"]: item for item in manifest.get("implementation_tickets", [])}
    repositories = set(manifest.get("available_repositories", []))
    exempt = exempt_tickets(manifest)
    seen: set[str] = set()
    errors: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("each repository review entry must be a mapping")
            continue
        key = entry.get("ticket_id")
        if not isinstance(key, str) or key not in expected or key in seen:
            errors.append(f"unknown or duplicate ticket: {key}")
            continue
        seen.add(key)
        if "repository" not in entry:
            errors.append(f"{key} must specify a repository or null")
        repository = entry.get("repository")
        if repository is not None and (not isinstance(repository, str) or repository not in repositories):
            errors.append(f"{key} repository must be configured or null")
        if manifest.get("placement_required") and (
            key not in exempt or repository is not None
        ) and expected[key].get("repo_labels") != [f"repo:{repository}"]:
            errors.append(f"{key} repository review must preserve confirmed Jira placement")
        if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
            errors.append(f"{key} needs an evidence or clarification reason")
    if expected.keys() - seen:
        errors.append("repository review omits tickets: " + ", ".join(sorted(expected.keys() - seen)))
    return errors


def render_review(review: dict, manifest: dict) -> str:
    entries = review["tickets"]
    if not entries:
        return "## Repository mapping\n\nNo existing tickets to map. Repositories for new work are chosen during planning."
    lines = ["## Repository mapping", "", "| # | Ticket | Repository | Evidence or question |", "|---|---|---|---|"]
    exempt = exempt_tickets(manifest)
    for number, item in enumerate(entries, start=1):
        reason = item["reason"].replace("|", "\\|").replace("\n", " ")
        repository = item.get("repository") or ("No repository needed" if item["ticket_id"] in exempt else "Needs human input")
        lines.append(f"| {number} | {item['ticket_id']} | {repository} | {reason} |")
    return "\n".join(lines)


def render_team_suggestions(manifest: dict) -> str:
    """Show missing and cross-Team ownership without changing Jira fields."""
    if manifest.get("placement_required"):
        return ""
    tickets = manifest.get("implementation_tickets", [])
    team = manifest.get("team")
    if not isinstance(team, dict):
        return ""
    team_id = str(team.get("jira_team_id") or "").strip()
    team_name = str(team.get("name") or "").strip()
    if not team_id:
        return ""
    unassigned = []
    other_teams = []
    for item in tickets:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        actual_team_id = str(item.get("team_id") or "").strip()
        if not actual_team_id:
            unassigned.append(key)
        elif actual_team_id != team_id:
            other_teams.append((key, actual_team_id))
    if not unassigned and not other_teams:
        return ""
    display_team = f"{team_name} (`{team_id}`)" if team_name else f"`{team_id}`"
    lines = ["## Jira Team ownership", ""]
    if unassigned:
        lines.extend([
            f"These Epic children have no Jira Team. Suggested Team: **{display_team}**.",
            *[f"- `{key}`" for key in sorted(unassigned)],
            "",
        ])
    if other_teams:
        lines.extend([
            "Existing Team assignments are preserved for these tickets. Agent handoff requires a configured route for the existing Team and repository.",
            *[f"- `{key}` · existing Team `{other_team_id}`" for key, other_team_id in sorted(other_teams)],
            "",
        ])
    lines.append("Planning recommends ownership only; it does not change Jira Team fields.")
    return "\n".join(lines)
