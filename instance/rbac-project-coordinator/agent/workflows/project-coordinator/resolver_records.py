"""Resolver Bot Memory run state: accept/reject decisions."""

from __future__ import annotations

from _actions_late import actions as _actions
import re
import resolver_state
from datetime import datetime, timezone




def resolve_decision(request: dict, config: tuple[str, str, str]) -> dict:
    """Record an authenticated human accept/reject decision for the latest Resolver run."""
    control = _actions.checked_resolver_control(request["control_key"], config)
    control_key = _actions.key_of(control)
    context = request.get("resolver_decision")
    if not isinstance(context, dict):
        raise ValueError("resolve-decision requires the Rehor resolver_decision context")
    request_id = str(context.get("request_comment_id") or "")
    run_hash = str(context.get("latest_resolver_run_hash") or "")
    command = context.get("command")
    if (
        context.get("control_key") != control_key or context.get("parent_key") != _actions.parent_key(control)
        or not re.fullmatch(r"[1-9][0-9]*", request_id)
        or not re.fullmatch(r"[0-9a-f]{64}", run_hash)
        or not isinstance(context.get("author_id"), str) or not context["author_id"].strip()
        or str(context.get("author_type") or "").casefold() in {"app", "bot", "addon"}
    ):
        raise ValueError("Resolver decision context is incomplete or does not identify a human control-ticket comment")
    if not isinstance(command, dict) or command.get("kind") not in {"accept", "reject"}:
        raise ValueError("Resolver decision command is invalid")
    recent_control, decision_comment = _actions.verified_human_control_comment(
        control_key, request_id, context["author_id"], str(context.get("author_type") or ""),
    )
    recent_comments = _actions.resolve_issue_comments(recent_control)
    decision_line = _actions.coordinator_request_line(_actions.comment_body(decision_comment))
    if command.get("kind") == "accept":
        match = _actions.ACCEPT_COMMAND_RE.fullmatch(decision_line)
        supplied = match[1] if match else None
        expected_ids = "all" if supplied and supplied.casefold() == "all" else (
            [item.strip().upper() for item in supplied.split(",")] if supplied else None
        )
        if expected_ids != command.get("action_ids"):
            raise ValueError("Resolver accept context does not match the human Jira command")
    else:
        match = _actions.REJECT_COMMAND_RE.fullmatch(decision_line)
        if not match or match[1].upper() != command.get("action_id") or match[2].strip() != command.get("reason"):
            raise ValueError("Resolver reject context does not match the human Jira command")
    latest_run_hash = next((
        match[1]
        for item in reversed(recent_comments)
        if _actions.is_bot_authored(item) and _actions.comment_body(item).strip().startswith("RESOLVER:")
        for match in [re.search(r"(?m)^Resolver run: [A-Za-z0-9-]+ ([0-9a-f]{64})$", _actions.comment_body(item))]
        if match
    ), None)
    if latest_run_hash != run_hash:
        raise ValueError("Resolver decisions can apply only to the latest published run")

    data = resolver_state.read(control_key)
    runs = dict(data.get("runs") or {})
    run = runs.get(run_hash)
    if not isinstance(run, dict) or run.get("status") != "published":
        raise ValueError("The latest published Resolver run is unavailable; run /coord resolve again")
    actions = dict(run.get("actions") or {})
    kind = command["kind"]
    if kind == "accept":
        requested = command.get("action_ids")
        if requested == "all":
            selected_ids = sorted(
                action_id for action_id, action in actions.items()
                if isinstance(action, dict) and (
                    action.get("status") == "proposed"
                    or action.get("status") == "accepted" and action.get("application_status") != "applied"
                )
            )
        elif isinstance(requested, list) and requested and all(
            isinstance(item, str) and re.fullmatch(r"R-[1-9][0-9]*", item) for item in requested
        ):
            selected_ids = sorted(set(requested))
        else:
            raise ValueError("Accept must name one or more valid Resolver action IDs, or all")
        reason = None
    else:
        action_id = str(command.get("action_id") or "")
        reason = str(command.get("reason") or "").strip()
        if not re.fullmatch(r"R-[1-9][0-9]*", action_id) or not reason or len(reason) > 500:
            raise ValueError("Reject needs one valid Resolver action ID and a reason")
        selected_ids = [action_id]

    if not selected_ids:
        raise ValueError("There are no proposed Resolver actions to accept")
    before_plan_state = _actions._read_coordinator_plan_state(control) if kind == "accept" else None
    previously_parked = (
        _actions.plan_parked_ticket_ids(before_plan_state.get("plan", {}))
        if isinstance(before_plan_state, dict) else set()
    )
    decision_time = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    changed = []
    for action_id in selected_ids:
        action = actions.get(action_id)
        if not isinstance(action, dict):
            raise ValueError(f"Resolver action {action_id} does not exist in the latest published run")
        decision_status = "accepted" if kind == "accept" else "rejected"
        if action.get("status") == decision_status and action.get("decision_comment_id") == request_id:
            changed.append(action_id)
            continue
        if kind == "accept" and action.get("status") == "accepted" and action.get("application_status") != "applied":
            changed.append(action_id)
            continue
        if action.get("status") != "proposed":
            raise ValueError(f"Resolver action {action_id} was already {action.get('status')}")
        actions[action_id] = {
            **action,
            "status": decision_status,
            "decision_comment_id": request_id,
            "decision_author_id": context["author_id"],
            "decision_author": str(context.get("author_name") or context["author_id"])[:200],
            "decision_created": context.get("created"),
            "decision_recorded_at": decision_time,
            **({"accepted_by": str(context.get("author_name") or context["author_id"])[:200],
                "accepted_at": decision_time} if decision_status == "accepted" else {}),
            **({"rejection_reason": reason} if reason else {}),
        }
        changed.append(action_id)

    runs[run_hash] = {**run, "actions": actions}
    resolver_state.write(
        control_key, _actions.parent_key(control), str(_actions.value(control, "summary") or control_key),
        {"control_key": control_key, "runs": runs},
    )

    selected_actions = [actions[action_id] for action_id in changed]
    direct_types = {"answer", "unpark", "park", "add_dependency", "remove_dependency"}
    direct_actions = []
    planner_actions = []
    for action in selected_actions:
        action_type = action.get("type")
        is_direct_close = action_type == "close" and action.get("close_reason") in {"already_done", "duplicate"}
        (direct_actions if action_type in direct_types or is_direct_close else planner_actions).append(action)

    application_warning = None
    if kind == "accept" and direct_actions:
        actions, application_warning = _actions.apply_direct_resolver_answers(
            control, run_hash, run, actions, changed, config,
        )
        actions, parking_warning = _actions.apply_direct_resolver_parking(
            control, run, actions, changed, config,
        )
        if parking_warning:
            application_warning = "; ".join(filter(None, (application_warning, parking_warning)))
        actions, dependency_warning = _actions.apply_direct_resolver_dependencies(
            control, run, actions, changed, config,
        )
        if dependency_warning:
            application_warning = "; ".join(filter(None, (application_warning, dependency_warning)))
        actions, closure_warning = _actions.apply_direct_resolver_closures(
            control, run, actions, changed, config,
        )
        if closure_warning:
            application_warning = "; ".join(filter(None, (application_warning, closure_warning)))
        runs[run_hash] = {**run, "actions": actions}
        resolver_state.write(
            control_key, _actions.parent_key(control), str(_actions.value(control, "summary") or control_key),
            {"control_key": control_key, "runs": runs},
        )
        selected_actions = [actions[action_id] for action_id in changed]
        direct_actions = [action for action in selected_actions if action.get("application_track") == "direct"]
        planner_actions = [action for action in selected_actions if action.get("application_track") == "planner"]

    planner_context = None
    if kind == "accept" and planner_actions:
        planner_context = _actions.incremental_resolver_plan_context(
            control_key, run, planner_actions, plan_current=context.get("plan_current") is True,
        )

    handoff_result = {"handed_off": [], "failures": [], "skipped": []}
    if kind == "accept" and run.get("plan_applied"):
        after_plan_state = _actions._read_coordinator_plan_state(control)
        currently_parked = (
            _actions.plan_parked_ticket_ids(after_plan_state.get("plan", {}))
            if isinstance(after_plan_state, dict) else previously_parked
        )
        newly_unparked = _actions.unpark_handoff_candidates(
            previously_parked, currently_parked, run, selected_actions,
        )
        excluded_from_handoff = set()
        if isinstance(planner_context, dict):
            if planner_context.get("mode") == "full":
                excluded_from_handoff = {
                    str(item.get("id")) for item in (planner_context.get("current_plan") or {}).get("tickets", [])
                    if isinstance(item, dict) and item.get("id")
                }
            else:
                excluded_from_handoff = set(planner_context.get("allowed_ticket_ids", []))
        if newly_unparked:
            handoff_result = _actions._handoff_newly_unparked(
                control, config, newly_unparked, excluded_ticket_keys=excluded_from_handoff,
            )

    source_author = str(context.get("author_name") or context["author_id"]).replace("\n", " ")[:200]
    if kind == "accept":
        body = (
            "RESOLVER: Coordinator update - Human decision\n\n"
            f"{source_author} accepted {', '.join(changed)} from Resolver run {run_hash[:12]}.\n"
            f"Direct actions applied: {sum(item.get('application_status') == 'applied' for item in direct_actions)}; "
            f"direct actions pending: {sum(item.get('application_status') != 'applied' for item in direct_actions)}; "
            f"planner actions pending: {len(planner_actions)}.\n"
            f"Same-cycle handoffs: {', '.join(handoff_result['handed_off']) or 'none'}.\n"
            f"{application_warning or ''}\n\n"
            f"Resolver decision: {request_id}"
        )
    else:
        body = (
            "RESOLVER: Coordinator update - Human decision\n\n"
            f"{source_author} rejected {', '.join(changed)}: {reason}\n\n"
            f"Resolver decision: {request_id}"
        )
    receipt = _actions.call_write("jira_add_comment", {"issue_key": control_key, "comment": body})
    receipt_id = str(receipt.get("id") or "")
    if not receipt_id.isdigit():
        raise RuntimeError("Jira did not confirm the Resolver decision receipt")
    return {
        "status": "accepted_pending_application" if kind == "accept" and (
            planner_actions or any(item.get("application_status") != "applied" for item in direct_actions)
        ) else "accepted" if kind == "accept" else "rejected",
        "control_key": control_key,
        "request_comment_id": request_id,
        "receipt_comment_id": receipt_id,
        "action_ids": changed,
        "direct_actions": direct_actions,
        "planner_actions": planner_actions,
        "planner_context": planner_context,
        "application_warning": application_warning,
        "handoff_result": handoff_result,
        "message": "Human decision recorded; pending actions are returned for their required application track.",
    }
