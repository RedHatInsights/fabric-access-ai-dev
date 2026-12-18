"""Deterministic, side-effect-free checks for direct resolver revisions."""

from __future__ import annotations

from copy import deepcopy

from parking import expected_parking


class DirectRevisionError(ValueError):
    """A proposal cannot be applied to the current plan directly."""


def _check_graph(tickets: dict[str, dict]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(key: str) -> None:
        if key in visiting:
            raise DirectRevisionError("The proposed dependency graph contains a cycle")
        if key in visited:
            return
        visiting.add(key)
        dependencies = tickets[key].get("dependencies", [])
        if (not isinstance(dependencies, list) or any(not isinstance(item, str) for item in dependencies)
                or len(dependencies) != len(set(dependencies))):
            raise DirectRevisionError(f"{key} has invalid or duplicate dependencies")
        for dependency in dependencies:
            if dependency not in tickets:
                raise DirectRevisionError(f"{key} has a dependency outside the current plan")
            visit(dependency)
        visiting.remove(key)
        visited.add(key)

    for key in tickets:
        visit(key)


def draft_direct_revision(plan: dict, parking_inputs: dict, actions: list[dict]) -> dict:
    """Derive a candidate revision; callers must re-read Jira before writing.

    The function does not trust a model-supplied plan. It applies only the
    accepted operations, recomputes parking and dependency closure from the
    supplied live inputs, and refuses changes requiring a planner review.
    """
    revised = deepcopy(plan)
    inputs = deepcopy(parking_inputs)
    tickets = {item["id"]: item for item in revised.get("tickets", []) if isinstance(item, dict) and item.get("id")}
    if len(tickets) != len(revised.get("tickets", [])):
        raise DirectRevisionError("The plan has invalid or duplicate tickets")
    if not isinstance(inputs.get("manual"), dict):
        raise DirectRevisionError("Verified manual parking reasons are required")
    action_ids = [action.get("id") for action in actions if isinstance(action, dict)]
    if len(action_ids) != len(actions) or any(not ident for ident in action_ids) or len(set(action_ids)) != len(action_ids):
        raise DirectRevisionError("Direct actions need unique identifiers")
    _check_graph(tickets)
    unpark_requested: set[str] = set()
    answer_tickets: set[str] = set()
    parking_targets: set[str] = set()
    relationship_cleared: set[str] = set()
    for action in actions:
        kind, key = action.get("type"), action.get("ticket")
        if key not in tickets:
            raise DirectRevisionError("The target is not in the current plan")
        decision = action.get("decision") or {}
        if not (action.get("acceptance") == "automatic" and kind == "answer" and action.get("kind") == "factual"):
            if not isinstance(decision, dict) or decision.get("outcome") != "accepted" or not decision.get("author") or not decision.get("comment_id"):
                raise DirectRevisionError("A human acceptance is required for this direct action")
        if kind == "answer":
            question_id = action.get("question")
            matches = [question for question in revised.get("questions", []) if question.get("id") == question_id]
            if len(matches) != 1:
                raise DirectRevisionError("The question is no longer open")
            question = matches[0]
            if question.get("scope", "epic") != "tickets":
                raise DirectRevisionError("Epic-scoped answers require the planner")
            if key not in (question.get("ticket_ids") or []):
                raise DirectRevisionError("The answer does not apply to the target ticket")
            answer_tickets.update(question.get("ticket_ids") or [])
            answer = action.get("answer_record") or {}
            comment_id = str(answer.get("source_comment_id") or decision.get("comment_id") or "")
            summary = str(action.get("proposal") or "").strip()
            if not comment_id or not summary:
                raise DirectRevisionError("The accepted answer needs a source and summary")
            resolution = {"question_id": question_id, "answer_comment_id": comment_id,
                          "decision": "clarified", "summary": summary}
            if question.get("criterion_id"):
                resolution["criterion_id"] = question["criterion_id"]
            revised["questions"] = [item for item in revised["questions"] if item is not question]
            revised.setdefault("question_resolutions", []).append(resolution)
        elif kind == "park":
            parking_targets.add(key)
            reason = str(action.get("proposal") or "").strip()
            if not reason:
                raise DirectRevisionError("Manual parking needs a reason")
            manual = inputs["manual"].setdefault(key, [])
            candidate = {"reason": reason, "author": decision["author"], "source_comment": decision["comment_id"]}
            if candidate not in manual:
                manual.append(candidate)
        elif kind == "unpark":
            unpark_requested.add(key)
            inputs["manual"].pop(key, None)
        elif kind in {"add_dependency", "remove_dependency"}:
            blocker = action.get("blocker")
            if blocker not in tickets or blocker == key:
                raise DirectRevisionError("Dependency changes outside the plan require the planner")
            dependencies = tickets[key].setdefault("dependencies", [])
            if kind == "add_dependency" and blocker not in dependencies:
                dependencies.append(blocker)
                dependencies.sort()
                parking_targets.add(key)
                status = (inputs.get("blocker_statuses") or {}).get(blocker)
                if (not isinstance(status, dict) or not isinstance(status.get("status"), str)
                        or not status["status"].strip() or type(status.get("in_epic")) is not bool):
                    raise DirectRevisionError("A new dependency needs its verified Jira status")
                source_blockers = inputs.get("blockers", {}).get(key)
                if not isinstance(source_blockers, list):
                    raise DirectRevisionError("A dependency target needs its live Jira blocker snapshot")
                if not any(item.get("key") == blocker for item in source_blockers):
                    source_blockers.append({"key": blocker, "status": status["status"], "in_epic": status["in_epic"]})
            if kind == "remove_dependency" and blocker in dependencies:
                dependencies.remove(blocker)
                source_blockers = inputs.get("blockers", {}).get(key)
                if not isinstance(source_blockers, list):
                    raise DirectRevisionError("A dependency target needs its live Jira blocker snapshot")
                inputs["blockers"][key] = [item for item in source_blockers if item.get("key") != blocker]
                relationship_cleared.add(key)
        else:
            raise DirectRevisionError("This action requires the planner or closure validation")
    _check_graph(tickets)
    try:
        parking = expected_parking(revised, inputs)
    except (KeyError, TypeError, ValueError) as error:
        raise DirectRevisionError(f"Parking could not be verified: {error}") from error
    parked = {entry["key"] for entry in parking}
    if unpark_requested & parked:
        raise DirectRevisionError("A requested ticket still has a parking reason")
    previous_entries = {entry.get("key"): entry for entry in plan.get("parking", []) if isinstance(entry, dict)}
    previous_parked = set(previous_entries)
    cleared = unpark_requested | answer_tickets | relationship_cleared
    # An unblocked ancestor may automatically clear a dependent-of reason.
    changed = True
    while changed:
        changed = False
        for key in previous_parked - parked - cleared:
            reasons = previous_entries[key].get("reasons") or []
            if reasons and all(reason.get("type") == "dependent_of" and
                               set(reason.get("ancestors") or []) <= cleared for reason in reasons):
                cleared.add(key)
                changed = True
    if previous_parked - parked - cleared:
        raise DirectRevisionError("An unrelated parked ticket changed; refresh the plan first")
    allowed_new = set(parking_targets)
    changed = True
    while changed:
        changed = False
        for key, ticket in tickets.items():
            if key not in allowed_new and set(ticket.get("dependencies", [])) & allowed_new:
                allowed_new.add(key)
                changed = True
    if parked - previous_parked - allowed_new:
        raise DirectRevisionError("An unrelated ticket gained a parking reason; refresh the plan first")
    for key, ticket in tickets.items():
        if key not in parked and any(dependency in parked for dependency in ticket.get("dependencies", [])):
            raise DirectRevisionError("Active work cannot depend on a parked ticket")
    revised["parking"] = parking
    for criterion in revised.get("criteria", []):
        covered = {key for key, ticket in tickets.items() if criterion.get("id") in ticket.get("criterion_ids", [])}
        if not covered or criterion.get("status") == "dropped":
            continue
        if covered <= parked:
            if criterion.get("status") not in {"covered", "deferred"}:
                raise DirectRevisionError("A partially covered criterion requires the planner")
            criterion["status"] = "deferred"
        elif criterion.get("status") == "deferred":
            for key in covered - parked:
                readiness = tickets[key].get("readiness") or {}
                required = {"clear_goal", "verifiable_done", "one_pr_scope", "touched_modules_known", "dependencies_known"}
                if not isinstance(readiness, dict) or any(readiness.get(field) is not True for field in required):
                    raise DirectRevisionError("Unparked work needs refinement before coverage can be restored")
            criterion["status"] = "covered"
    return {"plan": revised, "parking_inputs": inputs, "action_ids": action_ids}
