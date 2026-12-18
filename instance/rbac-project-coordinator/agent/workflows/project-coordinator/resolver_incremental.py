"""Limit an incremental planner revision to accepted work and its neighbours."""

from __future__ import annotations

from copy import deepcopy

from resolver_direct import DirectRevisionError, _check_graph


def _tickets(plan: dict) -> dict[str, dict]:
    items = plan.get("tickets")
    if not isinstance(items, list):
        raise ValueError("Plan tickets must be a list")
    result = {item.get("id"): item for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)}
    if len(result) != len(items):
        raise ValueError("Plan tickets must have unique IDs")
    return result


def affected_neighbours(plan: dict, actions: list[dict], candidate: dict | None = None) -> set[str]:
    """Find accepted targets and direct graph neighbours in both revisions."""
    targets = {action.get("ticket") for action in actions if isinstance(action, dict) and isinstance(action.get("ticket"), str)}
    allowed = set(targets)
    for source in (plan, candidate):
        if source is None:
            continue
        tickets = _tickets(source)
        for key, ticket in tickets.items():
            deps = ticket.get("dependencies") or []
            if not isinstance(deps, list) or any(not isinstance(dep, str) for dep in deps):
                raise ValueError(f"{key} has invalid dependencies")
            if key in targets:
                allowed.update(deps)
            if targets.intersection(deps):
                allowed.add(key)
    return allowed


def full_plan_reason(plan: dict, actions: list[dict], *, current: bool, completed: set[str] | None = None) -> str | None:
    """Explain whether an incremental run would be unsafe or too broad."""
    if not current:
        return "The plan is no longer current against Jira"
    if any(isinstance(question, dict) and question.get("scope", "epic") == "epic"
           for question in plan.get("questions", [])):
        return "An Epic-scoped question remains open"
    if any(action.get("epic_scope") is True for action in actions):
        return "An accepted action changes Epic scope"
    tickets = _tickets(plan)
    parked = {entry.get("key") for entry in plan.get("parking", []) if isinstance(entry, dict)}
    active = set(tickets) - parked - (completed or set())
    affected = affected_neighbours(plan, actions) & active
    if active and len(affected) * 2 > len(active):
        return "Affected work covers more than half of the active tickets"
    return None


def incremental_errors(plan: dict, candidate: dict, actions: list[dict]) -> list[str]:
    """Reject changes to unrelated tickets, except phase recomputation."""
    try:
        previous, revised = _tickets(plan), _tickets(candidate)
        allowed = affected_neighbours(plan, actions, candidate)
        _check_graph(revised)
    except (ValueError, DirectRevisionError) as error:
        return [str(error)]
    errors = []
    for key in sorted((set(previous) | set(revised)) - allowed):
        before = deepcopy(previous.get(key))
        after = deepcopy(revised.get(key))
        if isinstance(before, dict):
            before.pop("phase", None)
        if isinstance(after, dict):
            after.pop("phase", None)
        if before != after:
            errors.append(f"{key} is outside the accepted actions and their direct neighbours")
    parked = {entry.get("key") for entry in candidate.get("parking", []) if isinstance(entry, dict)}
    for key, ticket in revised.items():
        if key not in parked and any(dep in parked for dep in ticket.get("dependencies", [])):
            errors.append(f"Active ticket {key} depends on parked work")
    return errors
