"""Resolver planner-track inputs and affected-set context."""

from __future__ import annotations

import actions as _actions
import sys
from pathlib import Path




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
