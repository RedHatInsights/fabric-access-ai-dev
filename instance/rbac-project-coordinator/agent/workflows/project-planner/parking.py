"""Compute plan parking reasons from a verified Jira and catalog snapshot."""

from __future__ import annotations

from collections import defaultdict

from coordinator_helpers import COMPLETE_STATUSES


def expected_parking(plan: dict, inputs: dict) -> list[dict]:
    """Return the deterministic parking set for a plan.

    ``inputs`` must contain blocker statuses for every existing planned ticket,
    the configured Team/repository routes, and any existing manual reasons.
    Missing blocker information must not be interpreted as an unblocked ticket.
    """
    tickets = {ticket["id"]: ticket for ticket in plan.get("tickets", [])}
    blockers = inputs.get("blockers")
    routes = inputs.get("routes")
    manual = inputs.get("manual", {})
    if not isinstance(blockers, dict) or not isinstance(routes, list) or not isinstance(manual, dict):
        raise ValueError("parking requires verified blocker, route, and manual inputs")
    route_pairs = {(route["team"], route["repository"]) for route in routes}
    reasons: dict[str, list[dict]] = defaultdict(list)
    questions: dict[str, set[str]] = defaultdict(set)
    for question in plan.get("questions", []):
        if question.get("scope", "epic") == "tickets":
            for ticket_id in question.get("ticket_ids", []):
                if ticket_id in tickets:
                    questions[ticket_id].add(question["id"])
    for ticket_id, ids in questions.items():
        reasons[ticket_id].append({"type": "question", "question_ids": sorted(ids)})

    source_tickets = inputs.get("tickets", {})
    for ticket_id, ticket in tickets.items():
        if ticket.get("action") == "remove_from_epic" or (ticket.get("routing") or {}).get("lane") == "excluded":
            continue
        source = source_tickets.get(ticket_id, {})
        route = ticket.get("routing") or {}
        team = route.get("team_id") or source.get("team_id") or ""
        repository = route.get("repository") or ""
        if route.get("lane") == "agent" and not source.get("assignee") and (team, repository) not in route_pairs:
            reasons[ticket_id].append({
                "type": "no_implementation_agent", "repository": repository, "team": team,
            })
        if not ticket_id.startswith("P-"):
            if ticket_id not in blockers or not isinstance(blockers[ticket_id], list):
                raise ValueError(f"{ticket_id} has no verified blocker snapshot")
            for blocker in sorted(blockers[ticket_id], key=lambda item: item["key"]):
                status = blocker.get("status")
                if not isinstance(status, str) or not status.strip() or not isinstance(blocker.get("in_epic"), bool):
                    raise ValueError(f"{ticket_id} has a blocker without a verified status or Epic membership")
                if status.strip().casefold() not in COMPLETE_STATUSES:
                    reasons[ticket_id].append({
                        "type": "external_dependency", "blocker": blocker["key"],
                        "status": status, "in_epic": blocker["in_epic"],
                    })
        for reason in manual.get(ticket_id, []):
            reasons[ticket_id].append({**reason, "type": "manual"})

    # First collect every transitive ancestor, then mark all dependents of a
    # parked root. This also records intermediate parked ancestors as evidence.
    all_ancestors = {}
    for ticket_id, ticket in tickets.items():
        ancestors = set()
        pending = list(ticket.get("dependencies") or [])
        visited = {ticket_id}
        while pending:
            ancestor = pending.pop()
            if ancestor in visited or ancestor not in tickets:
                continue
            visited.add(ancestor)
            ancestors.add(ancestor)
            pending.extend(tickets[ancestor].get("dependencies") or [])
        all_ancestors[ticket_id] = ancestors
    roots = set(reasons)
    parked = roots | {key for key, ancestors in all_ancestors.items() if ancestors & roots}
    for ticket_id, ancestors in all_ancestors.items():
        ancestors &= parked
        if ancestors:
            reasons[ticket_id].append({"type": "dependent_of", "ancestors": sorted(ancestors)})
    return [{"key": key, "reasons": reasons[key]} for key in sorted(reasons)]
