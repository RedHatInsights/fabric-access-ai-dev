"""Built-in triage verdicts and Fullsend completion handling."""

from __future__ import annotations

from _actions_late import actions as _actions
import placement
import re




def triage_tickets(request: dict, config: tuple[str, str, str]) -> dict:
    """Collect live Jira inputs for an explicitly requested child-ticket triage."""
    control = _actions.checked_control(request["control_key"], config)
    comment_id = str(request.get("request_comment_id") or "")
    if not re.fullmatch(r"[1-9]\d*", comment_id):
        raise ValueError("A valid request_comment_id is required")
    command = _actions.request_comment(
        control, comment_id, _actions.TRIAGE_SELECTOR_RE, requirement="an explicit /coord triage request",
    )
    selection = _actions.TRIAGE_SELECTOR_RE.fullmatch(_actions.coordinator_request_line(_actions.comment_body(command)))
    verb, selector, requested_agent = selection.groups()
    parent = _actions.parent_key(control)
    siblings = _actions.search_all(f'parent = "{parent}" ORDER BY key ASC')
    children = _actions.implementation_children(siblings, control, config[1], config[0])
    by_key = {_actions.key_of(child): child for child in children}
    if selector.casefold() == "all":
        selected = sorted(by_key)
    else:
        selected = list(dict.fromkeys(key.strip().upper() for key in selector.split(",")))
        outside = sorted(set(selected) - by_key.keys())
        if outside:
            raise ValueError(f"Triage selection is outside the control ticket's scope: {', '.join(outside)}")
    pre_skipped: list[dict] = []
    if verb.casefold() != "retriage":
        # /coord triage skips tickets a configured triage route already
        # processed; /coord retriage forces a rerun regardless.
        triage_labels = _actions.configured_triage_labels()
        remaining = []
        for key in selected:
            if triage_labels & set(_actions.labels(by_key[key])):
                pre_skipped.append({"key": key, "reason": "Already triaged; /coord retriage forces a rerun"})
            else:
                remaining.append(key)
        selected = remaining
    catalog = _actions.bot_registry()
    options = _actions.step_options(catalog)
    settings, _ = _actions.effective_step_settings(control, options)
    (selected_agent,) = options["triage"][settings["triage"]]
    agent = (requested_agent or selected_agent).lower()
    result = _actions.run_ticket_triage(control, config, catalog, children, selected, agent, comment_id)
    return {
        **result,
        "request_comment_id": comment_id,
        "skipped": [*pre_skipped, *result.get("skipped", [])],
    }




def triage_planned(request: dict, config: tuple[str, str, str]) -> dict:
    """Prepare or queue advisory triage once per current plan, mode, and agent."""
    control = _actions.checked_control(request["control_key"], config)
    control_key = _actions.key_of(control)
    catalog = _actions.bot_registry()
    options = _actions.step_options(catalog)
    settings, _ = _actions.effective_step_settings(control, options)
    mode = settings["triage-mode"]
    if mode == "false" or _actions.is_complete(control):
        return {"status": "skipped", "reason": "triage_disabled_or_closed"}
    (agent,) = options["triage"][settings["triage"]]
    children, assessment = _actions.fresh_assessment(control, config)
    plan = assessment["planner_plan"]
    history = _actions.comments(control)
    latest_request = next((str(item.get("id") or "") for item in reversed(history)
                           if _actions.planner_focus(item) is not None), None)
    if not plan["current"] or (latest_request and not any(
        str(item.get("id") or "") == plan["comment_id"] and _actions.planner_receipt(item) == latest_request
        for item in history
    )):
        return {"status": "skipped", "reason": "no_current_plan"}
    action_id = f"auto-triage-{plan['comment_id']}-{mode}-{agent}"
    if any(_actions.is_own_comment(item) and f"Coordinator action: {action_id}" in _actions.comment_body(item).splitlines()
           for item in history):
        return {"status": "skipped", "reason": "triage_already_reported"}
    excluded = set(plan.get("excluded_ticket_keys", []))
    excluded.update(plan.get("deferred_placement_keys", []))
    excluded.update(ticket["id"] for ticket in plan["tickets"] if ticket.get("action") == "remove_from_epic")
    unclear = _actions.plan_question_ticket_keys(plan)
    selected = sorted(
        _actions.key_of(child) for child in children
        if _actions.key_of(child) not in excluded and not _actions.is_complete(child)
        and (mode == "always" or _actions.key_of(child) in unclear or _actions.NEEDS_INFO_LABEL in _actions.labels(child))
    )
    if not selected:
        return {"status": "skipped", "reason": "no_matching_tickets"}
    result = _actions.run_ticket_triage(control, config, catalog, children, selected, agent, action_id, plan=plan)
    return {**result, "status": "ready", "action_id": action_id, "mode": mode}




def run_ticket_triage(
    control: dict, config: tuple[str, str, str], catalog: dict, children: list[dict],
    selected: list[str], agent: str, request_id: str, *, plan: dict | None = None,
) -> dict:
    by_key = {_actions.key_of(child): child for child in children}
    result = {"control_key": _actions.key_of(control), "agent": agent}
    if agent == _actions.DEFAULT_AGENTS["triage"]:
        parent = _actions.parent_key(control)
        snapshot = _actions.planner_ticket_snapshot([by_key[key] for key in selected], config[1])
        return {
            **result,
            "parent": _actions.planner_ticket_snapshot([_actions.get_issue(parent)], config[1])[parent],
            "tickets": [
                {"key": key, **snapshot[key], "status": _actions.status_name(by_key[key]), "labels": _actions.labels(by_key[key])}
                for key in selected
            ],
        }

    _actions.comment_route(catalog, "triage", agent)
    project_repos = set(_actions.load_project_repos())
    allowed = project_repos if placement.enabled() else _actions.coordinator_repositories() & project_repos
    control_repos = set() if placement.enabled() else {label[5:] for label in _actions.labels(control) if _actions.is_plan_repo_label(label)}
    if plan is None:
        plan = _actions.current_planner_plan(control, children, config[1], project_repos)
    assignments = plan.get("assignments", {}) if plan["current"] else {}
    queued = []
    skipped = []
    for key in selected:
        try:
            live_child = _actions.checked_child(control, key, config[0], team_field=config[1])
        except ValueError as error:
            skipped.append({"key": key, "reason": str(error)})
            continue
        repos = {label[5:] for label in _actions.labels(live_child) if _actions.is_plan_repo_label(label)}
        if not repos and not placement.enabled():
            planned_repo = (assignments.get(key) or {}).get("repository")
            repos = {planned_repo} if planned_repo else control_repos
        if len(repos) != 1 or not repos <= allowed or (control_repos and not repos <= control_repos):
            skipped.append({"key": key, "reason": "A single allowed repository is required"})
            continue
        try:
            trigger, repo_labels = _actions.comment_route(catalog, "triage", agent, next(iter(repos)))
        except ValueError as error:
            skipped.append({"key": key, "reason": str(error)})
            continue
        try:
            triggered = _actions.dispatch_jira_comment(
                key, trigger, repo_labels, triage_request=f"{_actions.key_of(control)}#{request_id}",
            )
        except (OSError, RuntimeError, ValueError) as error:
            skipped.append({"key": key, "reason": str(error)})
        else:
            queued.append({"key": key, "triggered": triggered})
    return {**result, "queued": queued, "skipped": skipped}
