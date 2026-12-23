"""Versioned planner contract and deterministic safety checks."""

from __future__ import annotations

import json
import hashlib
import re
from collections import defaultdict, deque
from pathlib import PurePosixPath

import yaml

from coordinator_helpers import is_complete, requires_placement

PLAN_ID_RE = re.compile(r"(?:[A-Z][A-Z0-9_]*-[1-9][0-9]*|P-[1-9][0-9]*)\Z")
JIRA_ID_RE = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*\Z")
PROPOSAL_ID_RE = re.compile(r"P-[1-9][0-9]*\Z")
DIFF_ID_RE = re.compile(r"D[1-9][0-9]*\Z")
QUESTION_ID_RE = re.compile(r"Q-[1-9][0-9]*\Z")
COMPLETE_STATUSES = {"done", "closed", "resolved", "release pending"}


def normalize_touched_path(value: object) -> str:
    """Normalize one repository-relative path and reject traversal."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("path must be non-empty text")
    raw = value.strip()
    if raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise ValueError("path must be repository-relative")
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise ValueError("path must not escape the repository")
    normalized = path.as_posix()
    if normalized in {"", "."}:
        raise ValueError("path must identify a file or directory")
    return normalized


def touched_resources(
    ticket: dict, errors: list[str], *, allow_unknown: bool = False,
) -> tuple[list[str], list[dict]]:
    """Read symbolic modules and typed paths while preserving legacy plans."""
    ticket_id = str(ticket.get("id") or "ticket")
    modules = ticket.get("touched_modules", [])
    if not isinstance(modules, list) or any(not isinstance(item, str) or not item.strip() for item in modules):
        errors.append(f"{ticket_id} touched_modules must be a list of non-empty names")
        modules = []
    modules = sorted({item.strip() for item in modules if isinstance(item, str) and item.strip()})

    raw_paths = ticket.get("touched_paths", [])
    if not isinstance(raw_paths, list):
        errors.append(f"{ticket_id} touched_paths must be a list")
        raw_paths = []
    paths = []
    for item in raw_paths:
        if not isinstance(item, dict) or set(item) != {"path", "scope"}:
            errors.append(f"{ticket_id} touched_paths entries need only path and scope")
            continue
        scope = item.get("scope")
        if not isinstance(scope, str) or scope not in {"file", "directory"}:
            errors.append(f"{ticket_id} touched path scope must be file or directory")
            continue
        try:
            path = normalize_touched_path(item.get("path"))
        except ValueError as error:
            errors.append(f"{ticket_id} has an invalid touched path: {error}")
            continue
        paths.append({"path": path, "scope": scope})

    if not modules and not paths and not allow_unknown:
        errors.append(f"{ticket_id} needs known touched_modules or touched_paths")
    return modules, paths


def paths_overlap(left: dict, right: dict) -> bool:
    left_path, right_path = left["path"], right["path"]
    if left_path == right_path:
        return True
    return (
        left["scope"] == "directory" and right_path.startswith(left_path + "/")
    ) or (
        right["scope"] == "directory" and left_path.startswith(right_path + "/")
    )


def load_plan(text: str) -> dict:
    try:
        plan = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ValueError(f"plan.vN.yaml is invalid YAML: {error}") from error
    if not isinstance(plan, dict):
        raise ValueError("plan.vN.yaml must be a YAML mapping")
    return plan


def excluded_from_execution(ticket: dict) -> bool:
    routing = ticket.get("routing")
    return isinstance(routing, dict) and routing.get("lane") == "excluded"


def parked_ticket_ids(plan: dict) -> set[str]:
    entries = plan.get("parking")
    if not isinstance(entries, list):
        return set()
    return {
        item["ticket_id"] for item in entries
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }


def exclusion_question_resolved(question: dict, excluded: set[str]) -> bool:
    # Recognize the legacy workflow-support blocker once its ticket can be
    # represented explicitly. Product and acceptance-criterion questions stay open.
    text = str(question.get("question") or "")
    references = set(re.findall(r"\b[A-Z][A-Z0-9_]*-[1-9][0-9]*\b", text))
    references = {key for key in references if not QUESTION_ID_RE.fullmatch(key)}
    return bool(
        references and references <= excluded and not question.get("criterion_id")
        and all(term in text.casefold() for term in ("retain", "workflow maintainer", "exclusion support"))
    )


def expected_parking(plan: dict, manifest: dict) -> list[dict]:
    """Recompute all deterministic parking reasons from the plan inputs."""
    raw_tickets = plan.get("tickets")
    tickets = {
        str(item.get("id")): item for item in raw_tickets
        if isinstance(item, dict) and item.get("id") and item.get("action") != "remove_from_epic"
    } if isinstance(raw_tickets, list) else {}
    existing = {
        str(item.get("key")): item for item in manifest.get("implementation_tickets", [])
        if isinstance(item, dict) and item.get("key")
    }
    reasons: dict[str, list[dict]] = defaultdict(list)

    def add(ticket_id: str, reason: dict) -> None:
        if ticket_id in tickets:
            reasons[ticket_id].append(reason)

    for question in plan.get("questions", []) if isinstance(plan.get("questions"), list) else []:
        if not isinstance(question, dict) or question.get("scope", "epic") != "tickets":
            continue
        question_id = str(question.get("id") or "")
        for ticket_id in question.get("ticket_ids", []) if isinstance(question.get("ticket_ids"), list) else []:
            if isinstance(ticket_id, str):
                add(ticket_id, {"type": "question", "question_ids": [question_id]})

    route_data_present = isinstance(manifest.get("agent_routes"), dict)
    routes = manifest.get("agent_routes") if route_data_present else {}
    control_team = str(manifest.get("control_team_id") or "")
    for ticket_id, ticket in tickets.items():
        routing = ticket.get("routing") if isinstance(ticket.get("routing"), dict) else {}
        if routing.get("lane") != "agent":
            continue
        live = existing.get(ticket_id, {})
        assignee = live.get("assignee") or ""
        if isinstance(assignee, dict):
            assignee = assignee.get("accountId") or assignee.get("account_id") or ""
        if str(assignee).strip():
            continue
        repository = routing.get("repository")
        route = routes.get(repository) if isinstance(repository, str) else None
        team = str(live.get("team_id") or routing.get("team_id") or control_team)
        route_team = str((route or {}).get("team_id") or control_team) if isinstance(route, dict) else ""
        if route_data_present and (not isinstance(route, dict) or (team and route_team and team != route_team)):
            add(ticket_id, {
                "type": "no_implementation_agent",
                "repository": str(repository or ""),
                "team": team,
            })

    external = manifest.get("external_dependencies")
    if isinstance(external, dict):
        for ticket_id, blockers in external.items():
            if not isinstance(blockers, list):
                continue
            for blocker in blockers:
                if not isinstance(blocker, dict):
                    continue
                status = str(blocker.get("status") or "Unknown")
                if status.casefold() in COMPLETE_STATUSES:
                    continue
                key = str(blocker.get("key") or "")
                if key:
                    add(str(ticket_id), {
                        "type": "external_dependency", "blocker_key": key,
                        "status": status, "in_epic": bool(blocker.get("in_epic")),
                    })

    manual = manifest.get("manual_parking")
    if isinstance(manual, list):
        for item in manual:
            if not isinstance(item, dict):
                continue
            ticket_id = item.get("ticket_id")
            if isinstance(ticket_id, str):
                add(ticket_id, {
                    "type": "manual", "text": str(item.get("text") or ""),
                    "author": str(item.get("author") or ""),
                    "source_comment_id": str(item.get("source_comment_id") or ""),
                })

    roots = set(reasons)
    for reason_list in reasons.values():
        merged: dict[tuple[str, str], set[str]] = {}
        for reason in reason_list:
            if reason.get("type") != "question":
                continue
            merged.setdefault(("question", ""), set()).update(reason["question_ids"])
        reason_list[:] = [reason for reason in reason_list if reason.get("type") != "question"]
        if merged:
            reason_list.append({"type": "question", "question_ids": sorted(merged[("question", "")])})

    # Park every transitive dependent and explain which independently parked
    # ancestors make it unavailable.
    roots_by_ticket = {ticket_id: {ticket_id} for ticket_id in roots}
    changed = True
    while changed:
        changed = False
        for ticket_id, ticket in tickets.items():
            dependencies = ticket.get("dependencies")
            if not isinstance(dependencies, list):
                continue
            ancestors = set()
            for dependency in dependencies:
                if isinstance(dependency, str):
                    ancestors.update(roots_by_ticket.get(dependency, set()))
            if ancestors:
                dependent_reason = next(
                    (item for item in reasons[ticket_id] if item.get("type") == "dependent_of"), None,
                )
                current_ancestors = set(dependent_reason.get("ticket_ids", [])) if dependent_reason else set()
                if not ancestors.issubset(current_ancestors):
                    merged = sorted(ancestors | current_ancestors)
                    if dependent_reason:
                        dependent_reason["ticket_ids"] = merged
                    else:
                        reasons[ticket_id].append({"type": "dependent_of", "ticket_ids": merged})
                    changed = True
                known = roots_by_ticket.setdefault(ticket_id, set())
                if not ancestors.issubset(known):
                    known.update(ancestors)
                    changed = True

    result = []
    for ticket_id in sorted(reasons):
        unique = {json.dumps(reason, sort_keys=True, separators=(",", ":")): reason for reason in reasons[ticket_id]}
        ordered = [unique[key] for key in sorted(unique)]
        result.append({"ticket_id": ticket_id, "reasons": ordered})
    return result


def incremental_plan_errors(plan: dict, guard: dict) -> list[str]:
    """Enforce the accepted action's bounded ticket and criterion revision."""
    if not isinstance(guard, dict) or guard.get("mode") != "incremental":
        return []
    errors = []
    baseline_ids = set(guard.get("baseline_ticket_ids") or [])
    allowed_ids = set(guard.get("allowed_ticket_ids") or [])
    baseline_without_phase = guard.get("baseline_ticket_hashes_without_phase") or {}
    current_tickets = {
        str(item.get("id")): item for item in plan.get("tickets", [])
        if isinstance(item, dict) and item.get("id")
    }
    current_ids = set(current_tickets)
    new_ids = current_ids - baseline_ids
    if not baseline_ids <= current_ids:
        errors.append("incremental plan must retain every existing plan ticket")
    if any(not PROPOSAL_ID_RE.fullmatch(ticket_id) for ticket_id in new_ids):
        errors.append("incremental plan may add only new P-N proposals")
    if len(new_ids) > int(guard.get("max_new_tickets") or 0):
        errors.append("incremental plan adds more proposals than the accepted actions allow")

    for ticket_id in sorted((baseline_ids & current_ids) - allowed_ids):
        ticket_without_phase = {
            key: value for key, value in current_tickets[ticket_id].items() if key != "phase"
        }
        digest = hashlib.sha256(json.dumps(
            ticket_without_phase, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        if digest != baseline_without_phase.get(ticket_id):
            errors.append(f"incremental plan changes out-of-scope ticket {ticket_id}")

    for diff in plan.get("diff", []) if isinstance(plan.get("diff"), list) else []:
        if not isinstance(diff, dict):
            continue
        ticket_id = str(diff.get("ticket_id") or "")
        if ticket_id not in allowed_ids and ticket_id not in new_ids:
            errors.append(f"incremental plan has an out-of-scope diff for {ticket_id or '<unknown>'}")

    allowed_criteria = set(guard.get("allowed_criterion_ids") or [])
    baseline_criteria = guard.get("baseline_criteria") or {}
    current_criteria = {
        str(item.get("id")): item for item in plan.get("criteria", [])
        if isinstance(item, dict) and item.get("id")
    }
    allowed_ticket_ids = allowed_ids | new_ids
    referenced_by_allowed = {
        str(criterion_id)
        for ticket_id, ticket in current_tickets.items() if ticket_id in allowed_ticket_ids
        for criterion_id in ticket.get("criterion_ids", [])
    }
    if isinstance(guard.get("actions"), list):
        for action in guard["actions"]:
            if not isinstance(action, dict):
                continue
            referenced_by_allowed.update(
                str(value) for value in action.get("criterion_ids", [])
                if isinstance(value, str)
            )
            if isinstance(action.get("criterion_id"), str):
                referenced_by_allowed.add(action["criterion_id"])

    for criterion_id, baseline in baseline_criteria.items():
        current = current_criteria.get(criterion_id)
        if current is None:
            if criterion_id not in allowed_criteria:
                errors.append(f"incremental plan removes out-of-scope criterion {criterion_id}")
            continue
        old_content = {key: value for key, value in baseline.items() if key != "status"}
        new_content = {key: value for key, value in current.items() if key != "status"}
        if criterion_id not in allowed_criteria and old_content != new_content:
            errors.append(f"incremental plan changes out-of-scope criterion {criterion_id}")
        old_status, new_status = baseline.get("status"), current.get("status")
        if old_status != new_status and {old_status, new_status} != {"covered", "deferred"}:
            errors.append(f"incremental plan changes criterion status outside covered/deferred for {criterion_id}")

    for criterion_id in current_criteria.keys() - baseline_criteria.keys():
        if criterion_id not in allowed_criteria and criterion_id not in referenced_by_allowed:
            errors.append(f"incremental plan adds unapproved criterion {criterion_id}")
    return errors


def validate_plan(plan: dict, manifest: dict) -> list[str]:
    """Return all deterministic contract errors without mutating Jira."""
    errors: list[str] = []
    if plan.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    if plan.get("plan_version") != manifest.get("plan_version"):
        errors.append("plan_version must match the version assigned in the manifest")
    if plan.get("epic_key") != manifest.get("parent", {}).get("key"):
        errors.append("epic_key must match the parent issue in the manifest")
    if plan.get("input_snapshot_hash") != manifest.get("ticket_snapshot_hash"):
        errors.append("input_snapshot_hash must match the supplied ticket snapshot")
    if not str(plan.get("project_goal") or "").strip():
        errors.append("project_goal is required")
    if not str(plan.get("technical_design") or "").strip():
        errors.append("technical_design is required")

    context_available = manifest.get("context_available", True)
    criteria = plan.get("criteria")
    if not isinstance(criteria, list) or (context_available and not criteria):
        errors.append("criteria must be a non-empty list when context is available")
        criteria = []
    elif not context_available and criteria:
        errors.append("a context-free plan must not invent acceptance criteria")
        criteria = []
    criterion_ids: set[str] = set()
    for criterion in criteria:
        if not isinstance(criterion, dict):
            errors.append("each criterion must be a mapping")
            continue
        cid = str(criterion.get("id") or "")
        if not re.fullmatch(r"AC-[1-9][0-9]*", cid) or cid in criterion_ids:
            errors.append(f"criterion id is invalid or duplicated: {cid or '<empty>'}")
        criterion_ids.add(cid)
        if not str(criterion.get("text") or "").strip():
            errors.append(f"{cid or 'criterion'} needs text")
        if not isinstance(criterion.get("origin"), str) or criterion.get("origin") not in {"explicit", "inferred"}:
            errors.append(f"{cid or 'criterion'} origin must be explicit or inferred")
        if not isinstance(criterion.get("status"), str) or criterion.get("status") not in {"covered", "partially_covered", "gap", "deferred", "dropped"}:
            errors.append(f"{cid or 'criterion'} status must be covered, partially_covered, gap, deferred, or dropped")
        if criterion.get("status", "open") == "dropped" and not criterion.get("dropped_by_human"):
            errors.append(f"{cid} can be dropped only after an explicit human decision")

    question_entries = plan.get("questions")
    question_entries = question_entries if isinstance(question_entries, list) else []
    ticket_scoped_question_ids = {
        ticket_id
        for question in question_entries
        if isinstance(question, dict) and question.get("scope", "epic") == "tickets"
        for ticket_id in (question.get("ticket_ids") if isinstance(question.get("ticket_ids"), list) else [])
        if isinstance(ticket_id, str)
    }
    tickets = plan.get("tickets")
    if not isinstance(tickets, list):
        errors.append("tickets must be a list")
        tickets = []
    if not context_available and tickets:
        errors.append("a context-free plan must be question-only and contain no tickets")
        tickets = []
    existing = {str(item.get("key")) for item in manifest.get("implementation_tickets", [])}
    split_recommendations = manifest.get("split_recommendations", {})
    tickets_by_id: dict[str, dict] = {}
    resources_by_ticket: dict[str, tuple[list[str], list[dict]]] = {}
    excluded: set[str] = set()
    for ticket in tickets:
        if not isinstance(ticket, dict):
            errors.append("each ticket must be a mapping")
            continue
        ticket_id = str(ticket.get("id") or "")
        if not PLAN_ID_RE.fullmatch(ticket_id) or ticket_id in tickets_by_id:
            errors.append(f"ticket id is invalid or duplicated: {ticket_id or '<empty>'}")
        tickets_by_id[ticket_id] = ticket
        action = ticket.get("action")
        expected_action = "create" if PROPOSAL_ID_RE.fullmatch(ticket_id) else None
        if not isinstance(action, str) or action not in {"keep", "refine", "split", "create", "remove_from_epic"}:
            errors.append(f"{ticket_id or 'ticket'} action is invalid")
        elif expected_action == "create" and action != "create":
            errors.append(f"{ticket_id} is new work and must use action: create")
        elif expected_action is None and action == "create":
            errors.append(f"{ticket_id} is an existing Jira ticket and cannot use action: create")
        if not str(ticket.get("summary") or "").strip() or not str(ticket.get("description") or "").strip():
            errors.append(f"{ticket_id or 'ticket'} needs a summary and description")
        split_recommended = ticket_id in split_recommendations
        if excluded_from_execution(ticket):
            if split_recommended:
                errors.append(f"{ticket_id} must address its repository split recommendation")
            excluded.add(ticket_id)
            routing = ticket["routing"]
            if action != "keep" or ticket_id not in existing:
                errors.append(f"{ticket_id} can only be excluded by keeping an existing Jira ticket")
            if not str(routing.get("reason") or "").strip():
                errors.append(f"{ticket_id} exclusion needs a reason")
            if routing.get("repository") is not None or routing.get("agent") is not None:
                errors.append(f"{ticket_id} exclusion cannot select a repository or agent")
            if ticket.get("criterion_ids") != [] or ticket.get("dependencies") != [] or ticket.get("parent_id"):
                errors.append(f"{ticket_id} exclusion requires empty criterion_ids and dependencies and no split parent")
            continue
        done = ticket.get("definition_of_done")
        if not isinstance(done, list) or not done or any(not str(item).strip() for item in done):
            errors.append(f"{ticket_id or 'ticket'} needs a verifiable definition_of_done")
        verify = ticket.get("verification")
        if not isinstance(verify, list) or not verify or any(not str(item).strip() for item in verify):
            errors.append(f"{ticket_id or 'ticket'} needs verification steps")
        readiness = ticket.get("readiness")
        readiness_checks = {
            "clear_goal",
            "verifiable_done",
            "one_pr_scope",
            "touched_modules_known",
            "dependencies_known",
        }
        routing = ticket.get("routing")
        if (not isinstance(routing, dict) or not isinstance(routing.get("lane"), str)
                or routing.get("lane") not in {"agent", "human"}):
            errors.append(f"{ticket_id or 'ticket'} needs routing.lane agent or human")
            routing = {}
        if routing.get("lane") == "human" and not str(routing.get("reason") or "").strip():
            errors.append(f"{ticket_id} human routing needs a reason")
        question_parked = ticket_id in ticket_scoped_question_ids
        if split_recommended and (
            (action != "split" and not (action == "keep" and question_parked))
            or routing.get("lane") != "human" or routing.get("repository") is not None
        ):
            errors.append(f"{ticket_id} must be a human-owned split parent without a repository, or raise a blocking question")
        if not isinstance(readiness, dict) or not readiness_checks.issubset(readiness):
            errors.append(f"{ticket_id or 'ticket'} needs all Definition of Ready checks")
        elif any(not isinstance(readiness.get(check), bool) for check in readiness_checks):
            errors.append(f"{ticket_id} Definition of Ready checks must be booleans")
        elif any(
            readiness.get(check) is not True
            for check in readiness_checks
            if not (ticket.get("action") == "split" and check == "one_pr_scope")
        ) and not question_parked:
            errors.append(f"{ticket_id} fails Definition of Ready; refine it or split it before publication")
        resources_by_ticket[ticket_id] = touched_resources(
            ticket, errors, allow_unknown=question_parked,
        )
        if action == "split" and routing.get("lane") != "human":
            errors.append(f"{ticket_id} is a split parent and must remain human-owned until its child work is complete")
        repository = routing.get("repository")
        existing_ticket = next((item for item in manifest.get("implementation_tickets", []) if item.get("key") == ticket_id), None)
        exempt = bool(existing_ticket and manifest.get("placement_required") and not requires_placement(existing_ticket))
        if (
            routing.get("lane") == "human"
            and question_parked
            and action != "split"
            and not split_recommended
            and not (existing_ticket and existing_ticket.get("assignee"))
            and not exempt
        ):
            errors.append(
                f"{ticket_id} human routing cannot rest on an open question; "
                "state the lane it will have after unparking"
            )
        if repository is None and (question_parked or split_recommended or (exempt and routing.get("lane") == "human")):
            pass
        elif (not isinstance(repository, str)
                or repository not in set(manifest.get("available_repositories", []))):
            errors.append(f"{ticket_id} routing needs a configured repository")
        ticket_team_id = str((existing_ticket or {}).get("team_id") or "").strip()
        placed_proposal = action == "create" and "placement_teams" in manifest
        if placed_proposal:
            ticket_team_id = routing.get("team_id")
            placement_teams = manifest["placement_teams"]
            if repository is None and question_parked and ticket_team_id is None:
                pass
            elif (not isinstance(repository, str) or not isinstance(ticket_team_id, str)
                  or ticket_team_id not in placement_teams.get(repository, {})):
                errors.append(f"{ticket_id} needs a routing.team_id supported by its Jira repository")
        if existing_ticket and manifest.get("placement_required") and not split_recommended and (
            not exempt or repository is not None
        ) and existing_ticket.get("repo_labels") != [f"repo:{repository}"]:
            errors.append(f"{ticket_id} routing must preserve its confirmed Jira repository placement")
        if existing_ticket and routing.get("lane") == "agent" and existing_ticket.get("assignee"):
            errors.append(f"{ticket_id} is assigned to a human and cannot be routed to an agent")
        delegation = (
            manifest.get("delegated_implementations", {}).get(repository)
            if isinstance(repository, str) else None
        )
        if routing.get("lane") == "agent" and (delegation or routing.get("agent")):
            if (
                not delegation or not (existing_ticket or placed_proposal) or ticket_team_id != delegation["team_id"]
                or routing.get("agent") != delegation["agent"]
            ):
                errors.append(f"{ticket_id} requires its Jira Team's configured delegation for {repository}")
        elif (placed_proposal or (existing_ticket and "team_id" in existing_ticket)) and routing.get("lane") == "agent":
            team = manifest.get("team") if isinstance(manifest.get("team"), dict) else {}
            control_team_id = str(
                manifest.get("control_team_id")
                or team.get("jira_team_id")
                or ""
            ).strip()
            if control_team_id and ticket_team_id != control_team_id:
                errors.append(
                    f"{ticket_id} has no control-Team assignment or belongs to another Team; "
                    "keep it human-routed until ownership is aligned"
                )
        covered = ticket.get("criterion_ids")
        if not isinstance(covered, list):
            errors.append(f"{ticket_id or 'ticket'} criterion_ids must be a list")
            covered = []
        for cid in covered:
            if not isinstance(cid, str) or cid not in criterion_ids:
                errors.append(f"{ticket_id} references unknown criterion {cid}")

    missing_existing = existing - set(tickets_by_id)
    unknown_existing = {
        key for key in tickets_by_id
        if JIRA_ID_RE.fullmatch(key) and not PROPOSAL_ID_RE.fullmatch(key)
    } - existing
    if missing_existing:
        errors.append("plan omits current Jira tickets: " + ", ".join(sorted(missing_existing)))
    if unknown_existing:
        errors.append("plan references Jira tickets outside the current snapshot: " + ", ".join(sorted(unknown_existing)))

    expected_parked = expected_parking(plan, manifest)
    expected_parking_by_ticket = {item["ticket_id"]: item["reasons"] for item in expected_parked}
    planned_parking = plan.get("parking", [])
    planned_parking_by_ticket = {}
    if not isinstance(planned_parking, list):
        errors.append("parking must be a list")
    else:
        for item in planned_parking:
            if not isinstance(item, dict):
                errors.append("each parking entry must be a mapping")
                continue
            ticket_id = item.get("ticket_id")
            if not isinstance(ticket_id, str) or ticket_id in planned_parking_by_ticket:
                errors.append("parking ticket IDs must be valid and unique")
                continue
            planned_parking_by_ticket[ticket_id] = item.get("reasons")
    def canonical_parking_map(mapping: dict) -> dict[str, list[str]]:
        normalized = {}
        for ticket_id, reasons_value in mapping.items():
            if not isinstance(reasons_value, list):
                normalized[ticket_id] = []
                continue
            try:
                normalized[ticket_id] = sorted(
                    json.dumps(reason, sort_keys=True, separators=(",", ":"))
                    for reason in reasons_value
                )
            except (TypeError, ValueError):
                normalized[ticket_id] = []
        return normalized

    if canonical_parking_map(planned_parking_by_ticket) != canonical_parking_map(expected_parking_by_ticket):
        errors.append("parking list does not match the deterministic reasons from questions, routes, blockers, and accepted manual parking")
    parked_ids = set(expected_parking_by_ticket)

    retained_ids = {
        ticket_id for ticket_id, ticket in tickets_by_id.items()
        if ticket.get("action") != "remove_from_epic" and ticket_id not in excluded
    }
    blockers: dict[str, set[str]] = defaultdict(set)
    dependents: dict[str, set[str]] = defaultdict(set)
    criterion_coverage: dict[str, set[str]] = defaultdict(set)
    for ticket_id, ticket in tickets_by_id.items():
        if ticket_id in retained_ids:
            for cid in ticket.get("criterion_ids") or []:
                criterion_coverage[str(cid)].add(ticket_id)
        dependencies = ticket.get("dependencies")
        if not isinstance(dependencies, list):
            errors.append(f"{ticket_id} dependencies must be a list")
            continue
        for dependency in dependencies:
            if not isinstance(dependency, str) or dependency not in tickets_by_id:
                errors.append(f"{ticket_id} references unknown dependency {dependency}")
                continue
            if ticket_id not in retained_ids:
                continue
            if dependency not in retained_ids:
                if dependency in excluded:
                    errors.append(f"{ticket_id} cannot depend on {dependency}, which is excluded from execution")
                else:
                    errors.append(f"{ticket_id} depends on {dependency}, which the plan removes from the Epic")
                continue
            if ticket_id not in parked_ids and dependency in parked_ids:
                errors.append(f"active ticket {ticket_id} cannot depend on parked ticket {dependency}")
            blockers[ticket_id].add(dependency)
            dependents[dependency].add(ticket_id)
        parent_id = ticket.get("parent_id")
        if parent_id:
            if not isinstance(parent_id, str) or parent_id not in tickets_by_id:
                errors.append(f"{ticket_id} references unknown split parent {parent_id}")
            elif ticket_id not in (tickets_by_id[parent_id].get("dependencies") or []):
                errors.append(f"split parent {parent_id} must depend on child work {ticket_id}")
        if ticket.get("action") == "split":
            children = [child_id for child_id, child in tickets_by_id.items() if child.get("parent_id") == ticket_id]
            if not children:
                errors.append(f"split parent {ticket_id} needs at least one child ticket")
            if any(child_id not in dependencies for child_id in children):
                errors.append(f"split parent {ticket_id} must depend on each child ticket")
            if ticket_id in split_recommendations:
                child_repositories = {
                    route["repository"] for child_id in children
                    if isinstance(route := tickets_by_id[child_id].get("routing"), dict)
                    and isinstance(route.get("repository"), str)
                }
                if len(child_repositories) < 2:
                    errors.append(f"{ticket_id} repository split needs child work in at least two repositories")

    questions = plan.get("questions")
    if not isinstance(questions, list):
        errors.append("questions must be a list")
        questions = []
    question_ids: set[str] = set()
    question_criteria: set[str] = set()
    for question in questions:
        if not isinstance(question, dict) or not str(question.get("question") or "").strip():
            errors.append("each question needs a question string")
            continue
        question_id = str(question.get("id") or "")
        if not QUESTION_ID_RE.fullmatch(question_id) or question_id in question_ids:
            errors.append(f"question ID is invalid or duplicated: {question_id or '<empty>'}")
        question_ids.add(question_id)
        question_scope = question.get("scope", "epic")
        if not isinstance(question_scope, str) or question_scope not in {"tickets", "epic"}:
            errors.append(f"{question_id or 'question'} scope must be tickets or epic")
        if exclusion_question_resolved(question, excluded):
            errors.append(f"{question_id} is resolved by retaining its ticket outside execution; omit the workflow-support question")
        criterion_id = question.get("criterion_id")
        if criterion_id is not None:
            if not isinstance(criterion_id, str) or criterion_id not in criterion_ids:
                errors.append(f"{question_id or 'question'} references unknown criterion {criterion_id}")
            else:
                question_criteria.add(criterion_id)
        references = question.get("ticket_ids", [])
        if not isinstance(references, list):
            errors.append("question ticket_ids must be a list")
        else:
            if question_scope == "tickets" and not references:
                errors.append(f"{question_id or 'question'} with scope tickets must name at least one ticket_id")
            if any(not isinstance(ticket_id, str) or ticket_id not in tickets_by_id for ticket_id in references):
                errors.append("question references an unknown ticket")
    if not context_available and not question_ids:
        errors.append("a context-free plan must include at least one blocking question")

    answers = {
        str(item.get("question_id")): item
        for item in manifest.get("answers", [])
        if isinstance(item, dict) and item.get("question_id")
    }
    prior_questions_by_id = {
        str(item.get("id")): item
        for item in manifest.get("prior_questions", [])
        if isinstance(item, dict) and QUESTION_ID_RE.fullmatch(str(item.get("id") or ""))
    }
    prior_question_ids = set(prior_questions_by_id)
    carried = {
        record["resolution"]["question_id"]: record
        for record in manifest.get("carried_question_resolutions", [])
    }
    resolutions = plan.get("question_resolutions", [])
    if not isinstance(resolutions, list):
        errors.append("question_resolutions must be a list")
        resolutions = []
    resolved_questions: set[str] = set()
    resolved_criteria: set[str] = set()
    dropped_criteria: set[str] = set()
    for resolution in resolutions:
        if not isinstance(resolution, dict):
            errors.append("each question resolution must be a mapping")
            continue
        question_id = str(resolution.get("question_id") or "")
        answer_comment_id = str(resolution.get("answer_comment_id") or "")
        answer = answers.get(question_id)
        previous = carried.get(question_id)
        if previous and answer is None:
            answer = previous["answer"]
            if resolution != previous["resolution"]:
                errors.append(f"{question_id} must preserve its previously cited human resolution")
        if not QUESTION_ID_RE.fullmatch(question_id) or question_id in resolved_questions:
            errors.append(f"resolved question ID is invalid or duplicated: {question_id or '<empty>'}")
        if not answer or str(answer.get("comment_id") or "") != answer_comment_id:
            errors.append(f"{question_id or 'question resolution'} does not cite the current human answer")
        if question_id not in prior_question_ids:
            errors.append(f"{question_id or 'question resolution'} is not present in the prior plan")
        if not str(resolution.get("summary") or "").strip():
            errors.append(f"{question_id or 'question resolution'} needs a decision summary")
        decision = resolution.get("decision")
        if not isinstance(decision, str) or decision not in {"confirmed", "clarified", "dropped"}:
            errors.append(f"{question_id or 'question resolution'} decision must be confirmed, clarified, or dropped")
        criterion_id = resolution.get("criterion_id")
        prior_criterion_id = prior_questions_by_id.get(question_id, {}).get("criterion_id")
        if prior_criterion_id and criterion_id != prior_criterion_id:
            errors.append(f"{question_id or 'question resolution'} must use its prior criterion_id {prior_criterion_id}")
        elif not prior_criterion_id and criterion_id:
            errors.append(f"{question_id or 'question resolution'} cannot attach a criterion that the prior question did not name")
        if criterion_id is not None:
            if not isinstance(criterion_id, str) or criterion_id not in criterion_ids:
                errors.append(f"{question_id or 'question resolution'} references unknown criterion {criterion_id}")
            else:
                resolved_criteria.add(criterion_id)
                if decision == "dropped":
                    dropped_criteria.add(criterion_id)
        resolved_questions.add(question_id)
        if question_id in question_ids:
            errors.append(f"{question_id} cannot be both open and resolved")
    for question_id in prior_question_ids:
        if (question_id not in question_ids and question_id not in resolved_questions
                and not exclusion_question_resolved(prior_questions_by_id[question_id], excluded)):
            errors.append(f"prior blocking question {question_id} must remain open or cite its human resolution")
    for question_id, record in carried.items():
        if question_id in answers:
            continue
        criterion_id = record["resolution"].get("criterion_id")
        if criterion_id and criterion_id not in criterion_ids:
            if question_id not in question_ids:
                errors.append(f"{question_id} must reopen because its prior criterion {criterion_id} is absent")
        elif question_id not in resolved_questions:
            errors.append(f"{question_id} must carry forward its previously cited human resolution")

    for criterion in criteria:
        if not isinstance(criterion, dict):
            continue
        cid = str(criterion.get("id") or "")
        covered_tickets = criterion_coverage.get(cid, set())
        active_covered_tickets = covered_tickets - parked_ids
        if criterion.get("status", "open") != "dropped" and not covered_tickets:
            errors.append(f"acceptance criterion {cid} has no covering ticket after planned removals")
        if covered_tickets and not active_covered_tickets and criterion.get("status") != "deferred":
            errors.append(f"acceptance criterion {cid} is covered only by parked tickets and must be marked deferred")
        if criterion.get("status") == "deferred" and active_covered_tickets:
            errors.append(f"acceptance criterion {cid} has active coverage and cannot be marked deferred")
        if criterion.get("status") == "deferred" and not covered_tickets:
            errors.append(f"acceptance criterion {cid} cannot be deferred without a parked covering ticket")
        if criterion.get("status") == "dropped" and cid not in dropped_criteria:
            errors.append(f"acceptance criterion {cid} can be dropped only by a cited human answer")
        if cid in dropped_criteria and criterion.get("status") != "dropped":
            errors.append(f"acceptance criterion {cid} has a drop decision but is not marked dropped")
        if criterion.get("origin") == "inferred" and cid not in question_criteria | resolved_criteria:
            errors.append(f"inferred criterion {cid} must have an open question or a cited human resolution")
        if criterion.get("status") == "partially_covered" and not any(
            tickets_by_id[ticket_id].get("action") in {"refine", "split"}
            for ticket_id in active_covered_tickets
        ):
            errors.append(f"partially covered criterion {cid} needs a ticket refinement or split")
        if criterion.get("status") == "gap" and not any(
            PROPOSAL_ID_RE.fullmatch(ticket_id)
            for ticket_id in active_covered_tickets
        ):
            errors.append(f"gap criterion {cid} needs a proposed ticket")

    if _has_cycle(set(tickets_by_id), blockers):
        errors.append("ticket dependency DAG contains a cycle")
    reachable = _reachability(set(tickets_by_id), dependents)
    module_owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    path_owners: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for ticket_id in retained_ids:
        ticket = tickets_by_id[ticket_id]
        repository = str((ticket.get("routing") or {}).get("repository") or "")
        modules, paths = resources_by_ticket.get(ticket_id, ([], []))
        for module in modules:
            module_owners[(repository, module)].add(ticket_id)
        for path in paths:
            path_owners[repository].append((ticket_id, path))

    def require_order(left: str, right: str, resource: str) -> None:
        if right not in reachable.get(left, set()) and left not in reachable.get(right, set()):
            errors.append(f"{left} and {right} both touch {resource} without a dependency ordering")

    for (repository, module), owners in module_owners.items():
        ordered = sorted(owners)
        for index, left in enumerate(ordered):
            for right in ordered[index + 1:]:
                require_order(left, right, f"{repository}:{module}")
    for repository, entries in path_owners.items():
        for index, (left, left_path) in enumerate(entries):
            for right, right_path in entries[index + 1:]:
                if left != right and paths_overlap(left_path, right_path):
                    path = left_path if len(left_path["path"]) >= len(right_path["path"]) else right_path
                    require_order(left, right, f"{repository}:{path['path']}")

    diffs = plan.get("diff")
    if not isinstance(diffs, list):
        errors.append("diff must be a list")
    else:
        seen: set[str] = set()
        diff_by_ticket: dict[str, set[str]] = defaultdict(set)
        for diff in diffs:
            if not isinstance(diff, dict):
                errors.append("each diff entry must be a mapping")
                continue
            diff_id = str(diff.get("id") or "")
            if not DIFF_ID_RE.fullmatch(diff_id) or diff_id in seen:
                errors.append(f"diff id is invalid or duplicated: {diff_id or '<empty>'}")
            seen.add(diff_id)
            if diff.get("ticket_id") not in tickets_by_id:
                errors.append(f"{diff_id or 'diff entry'} references an unknown ticket")
            if diff.get("ticket_id") in excluded and diff.get("operation") != "route":
                errors.append(f"{diff_id} cannot change a retained ticket")
            if (not isinstance(diff.get("operation"), str) or diff.get("operation")
                    not in {"create", "refine", "split", "remove_from_epic", "link", "route", "close"}):
                errors.append(f"{diff_id or 'diff entry'} has an unsupported operation")
            if not str(diff.get("summary") or "").strip():
                errors.append(f"{diff_id or 'diff entry'} needs a summary")
            if diff.get("operation") == "close":
                reason = diff.get("close_reason")
                resolution = diff.get("resolution")
                citations = diff.get("citations")
                if reason not in {"already_done", "duplicate", "obsolete"}:
                    errors.append(f"{diff_id or 'close diff'} needs an allowed close_reason")
                if resolution not in {"Done", "Duplicate"}:
                    errors.append(f"{diff_id or 'close diff'} resolution must be Done or Duplicate")
                if (reason == "already_done" and resolution != "Done") or (
                    reason == "duplicate" and resolution != "Duplicate"
                ) or (reason == "obsolete" and resolution != "Done"):
                    errors.append(f"{diff_id or 'close diff'} close_reason and resolution do not match")
                if not isinstance(citations, list) or not citations:
                    errors.append(f"{diff_id or 'close diff'} needs source citations")
                if reason == "duplicate":
                    duplicate_of = str(diff.get("duplicate_of") or "")
                    if duplicate_of not in existing:
                        errors.append(f"{diff_id or 'close diff'} duplicate_of must name an Epic child")
            if diff.get("ticket_id") in tickets_by_id:
                diff_by_ticket[str(diff.get("ticket_id"))].add(str(diff.get("operation")))
        required_operation = {
            "create": "create",
            "refine": "refine",
            "split": "split",
            "remove_from_epic": "remove_from_epic",
        }
        for ticket_id, ticket in tickets_by_id.items():
            action = ticket.get("action")
            operation = required_operation.get(action) if isinstance(action, str) else None
            if operation and operation not in diff_by_ticket.get(ticket_id, set()):
                errors.append(f"{ticket_id} action {action} needs a matching individually approvable diff line")

    if isinstance(plan.get("questions"), list):
        for ticket_id, ticket in tickets_by_id.items():
            if ticket_id not in excluded and not (ticket.get("criterion_ids") or []) and not any(
                isinstance(question, dict) and ticket_id in (question.get("ticket_ids") or [])
                for question in questions
            ):
                errors.append(f"{ticket_id} covers no acceptance criterion and needs a blocking question")
    errors.extend(incremental_plan_errors(plan, manifest.get("incremental_plan_guard")))
    return errors


def _has_cycle(nodes: set[str], blockers: dict[str, set[str]]) -> bool:
    pending = {node: len(blockers.get(node, set()) & nodes) for node in nodes}
    ready = deque(node for node, count in pending.items() if count == 0)
    visited = 0
    reverse: dict[str, set[str]] = defaultdict(set)
    for node, prerequisites in blockers.items():
        for prerequisite in prerequisites:
            reverse[prerequisite].add(node)
    while ready:
        node = ready.popleft()
        visited += 1
        for dependent in reverse.get(node, set()):
            pending[dependent] -= 1
            if pending[dependent] == 0:
                ready.append(dependent)
    return visited != len(nodes)


def _reachability(nodes: set[str], dependents: dict[str, set[str]]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for node in nodes:
        found: set[str] = set()
        todo = list(dependents.get(node, set()))
        while todo:
            child = todo.pop()
            if child in found:
                continue
            found.add(child)
            todo.extend(dependents.get(child, set()))
        result[node] = found
    return result


def compatibility_assignments(plan: dict, current_keys: set[str]) -> dict[str, dict]:
    """Derive legacy phase/repo labels from the approved DAG during migration."""
    tickets = {str(item.get("id")): item for item in plan.get("tickets", []) if isinstance(item, dict)}
    phase_cache: dict[str, int] = {}

    def phase(ticket_id: str, visiting: set[str] | None = None) -> int:
        if ticket_id in phase_cache:
            return phase_cache[ticket_id]
        visiting = visiting or set()
        if ticket_id in visiting:
            return 1
        visiting.add(ticket_id)
        deps = [str(dep) for dep in tickets[ticket_id].get("dependencies", []) if dep in tickets]
        result = 1 + max((phase(dep, visiting.copy()) for dep in deps), default=0)
        phase_cache[ticket_id] = result
        return result

    assignments = {}
    for key in sorted(current_keys - parked_ticket_ids(plan)):
        ticket = tickets.get(key)
        routing = ticket.get("routing") if ticket else None
        if not isinstance(routing, dict) or excluded_from_execution(ticket):
            continue
        assignments[key] = {
            "phase": f"phase:{phase(key):02d}",
            "repository": routing.get("repository") or "",
            "lane": routing.get("lane"),
            **({"agent": routing["agent"]} if routing.get("lane") == "agent" and routing.get("agent") else {}),
        }
    return assignments


def implementation_phases(plan: dict, manifest: dict | None = None) -> dict[tuple[str, str], list[str]]:
    completed = {
        ticket["key"] for ticket in (manifest or {}).get("implementation_tickets", [])
        if is_complete(ticket)
    }
    keys = (
        {ticket["id"] for ticket in plan["tickets"] if ticket["action"] != "remove_from_epic"}
        - completed - parked_ticket_ids(plan)
    )
    phases = defaultdict(list)
    for key, assignment in compatibility_assignments(plan, keys).items():
        if assignment["lane"] == "agent" and assignment["repository"]:
            phases[(assignment["phase"], assignment["repository"])].append(key)
    return dict(phases)


def _approval_parking_reason(reason: dict) -> str:
    """Render one stored parking reason as human-readable approval text."""
    kind = reason.get("type")
    if kind == "question":
        return "open questions " + ", ".join(reason.get("question_ids", []))
    if kind == "external_dependency":
        return f"blocked by {reason.get('blocker_key')} ({reason.get('status')})"
    if kind == "no_implementation_agent":
        return f"no implementation route for {reason.get('repository')} on Team {reason.get('team')}"
    if kind == "dependent_of":
        return "(dependent of " + ", ".join(reason.get("ticket_ids", [])) + ")"
    if kind == "manual":
        return str(reason.get("text") or "manual parking")
    return ""


def render_parking_section(plan: dict) -> list[str]:
    """Render the 'Parked on approval' lines, or [] when nothing is parked."""
    entries = plan.get("parking")
    if not isinstance(entries, list) or not entries:
        return []
    summaries = {
        str(ticket.get("id")): str(ticket.get("summary") or "")
        for ticket in plan.get("tickets", []) if isinstance(ticket, dict) and ticket.get("id")
    }
    lines = ["", "## Parked on approval", ""]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ticket_id = str(entry.get("ticket_id") or "")
        summary = summaries.get(ticket_id, "")
        reasons = entry.get("reasons") if isinstance(entry.get("reasons"), list) else []
        rendered = "; ".join(
            text for reason in reasons if isinstance(reason, dict)
            and (text := _approval_parking_reason(reason))
        )
        heading = f"- **{ticket_id}**"
        if summary:
            heading += f" — {summary}"
        lines.append(f"{heading} · {rendered}" if rendered else heading)
    return lines


def render_approval_sections(plan: dict, manifest: dict | None = None, *, jira_browse_base: str = "") -> str:
    questions = plan.get("questions") or []
    lines = ["## Questions (blocking)", ""]
    epic_key = plan.get("epic_key", "")
    project = epic_key.partition("-")[0]
    for item in questions:
        question = item["question"]
        criterion = f" · `{item['criterion_id']}`" if item.get("criterion_id") else ""
        scope = item.get("scope", "epic")
        scope_note = " · applies to named tickets" if scope == "tickets" else " · applies to the Epic"
        line = f"- **{item['id']}**{criterion}{scope_note} · {question}"
        if jira_browse_base.startswith(("https://", "http://")):
            tickets = [key for key in item.get("ticket_ids", []) if not PROPOSAL_ID_RE.fullmatch(key)]
            if project:
                tickets.extend(re.findall(rf"\b{re.escape(project)}-[1-9][0-9]*\b", question))
            if not tickets and JIRA_ID_RE.fullmatch(epic_key):
                tickets.append(epic_key)
            if tickets:
                links = ", ".join(f"[{key}]({jira_browse_base}/browse/{key})" for key in dict.fromkeys(tickets))
                line += f" · {links}"
        lines.append(line)
    if not questions:
        lines.append("- None")
    resolutions = plan.get("question_resolutions") or []
    lines += ["", "## Human answers incorporated", ""]
    if resolutions:
        lines.extend(
            f"- **{item.get('question_id')}** · {item.get('summary')} "
            f"(answer comment {item.get('answer_comment_id')})"
            for item in resolutions
        )
    else:
        lines.append("- None")
    lines += ["", "## Coverage matrix", "", "| Criterion | Origin | Coverage | Tickets |", "|---|---|---|---|"]
    for criterion in plan.get("criteria", []):
        covering = [
            str(ticket.get("id")) for ticket in plan.get("tickets", [])
            if ticket.get("action") != "remove_from_epic"
            and criterion.get("id") in (ticket.get("criterion_ids") or [])
        ]
        status = criterion.get("status", "covered" if covering else "gap")
        lines.append(f"| `{criterion.get('id')}` — {criterion.get('text')} | {criterion.get('origin')} | {status} | {', '.join(covering) or 'None'} |")
    lines += render_parking_section(plan)
    lines += ["", "## Proposed changes", ""]
    diffs = plan.get("diff") or []
    if diffs:
        lines += [
            "The plan proposes Jira changes such as updating or creating tickets, "
            "adding dependencies, and selecting agents. Use the change IDs to select what to approve.",
            "",
        ]
        proposals = {ticket["id"]: ticket["routing"] for ticket in plan.get("tickets", []) if ticket.get("action") == "create"}
        placement_teams = (manifest or {}).get("placement_teams", {})
        for item in diffs:
            line = f"- [ ] **{item.get('id')}** `{item.get('operation')}` `{item.get('ticket_id')}` — {item.get('summary')}"
            if item.get("operation") == "create":
                routing = proposals.get(item.get("ticket_id"), {})
                repository = routing.get("repository")
                team = placement_teams.get(repository, {}).get(routing.get("team_id"))
                if team:
                    line += f" · Team **{team}** · Repository `{repository}`"
            lines.append(line)
    else:
        lines.append("- No Jira changes proposed.")
    retained = [
        (ticket["id"], ticket["routing"]["reason"])
        for ticket in plan.get("tickets", [])
        if excluded_from_execution(ticket)
    ]
    if retained:
        lines += ["", "## Retained on the Epic outside execution", ""]
        lines.extend(f"- {key} · {reason}" for key, reason in retained)
    phases = implementation_phases(plan, manifest)
    if phases:
        lines += ["", "## Implementation phases", "", "| Phase | Repository | Tickets |", "| --- | --- | --- |"]
        lines.extend(f"| {phase} | {repo} | {', '.join(keys)} |" for (phase, repo), keys in sorted(phases.items()))
    design = str(plan.get("technical_design") or "").strip()
    if design and not design.startswith("- "):
        design = f"- {design}"
    lines += ["", f"Project goal: {plan.get('project_goal')}", "", "**Technical design**", "", design, "", "Assumptions:"]
    assumptions = plan.get("assumptions") or []
    lines.extend(f"- {item}" for item in assumptions) if assumptions else lines.append("- None")
    return "\n".join(lines)
