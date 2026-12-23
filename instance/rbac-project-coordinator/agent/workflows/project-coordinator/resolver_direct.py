"""Resolver direct-track writes and minor plan revisions."""

from __future__ import annotations

from _actions_late import actions as _actions
import hashlib
import json
import parking as parking_state
import placement
import re
import sys
from coordinator_helpers import value
from pathlib import Path




def _unparked_ticket_labels(
    issue: dict, ticket_key: str, plan: dict, team_field_id: str,
) -> list[str]:
    """Restore the approved execution labels when direct resolution unparks a ticket."""
    from plan_contract import compatibility_assignments

    tickets = {
        str(item.get("id")): item for item in plan.get("tickets", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    assignments = compatibility_assignments(plan, set(tickets))
    assignment = assignments.get(ticket_key)
    if not isinstance(assignment, dict):
        raise ValueError(f"{ticket_key} has no active approved assignment after unpark")
    lane = assignment.get("lane")
    repository = assignment.get("repository")
    phase = assignment.get("phase")
    if lane not in {"agent", "human"} or not isinstance(phase, str) or not _actions.PHASE_RE.fullmatch(phase):
        raise ValueError(f"{ticket_key} has invalid approved phase or lane after unpark")
    if lane == "agent" and _actions.is_assigned(_actions.value(issue, "assignee")):
        raise ValueError(f"{ticket_key} is assigned to a person and cannot be handed to an agent")
    repo_labels = {label[5:] for label in _actions.labels(issue) if _actions.is_plan_repo_label(label)}
    if placement.enabled():
        if _actions.requires_placement(issue) and repo_labels != {repository}:
            raise ValueError(f"{ticket_key} no longer matches its approved repository placement")
    elif repository:
        if repo_labels and repo_labels != {repository}:
            raise ValueError(f"{ticket_key} has a repository label that differs from the approved plan")
        repo_labels.add(str(repository))

    updated = {
        label for label in _actions.labels(issue)
        if not _actions.PHASE_RE.fullmatch(label)
        and label not in {_actions.AGENT_READY_LABEL, _actions.HUMAN_READY_LABEL, _actions.UNCLARIFIED_LABEL}
        and not (not placement.enabled() and _actions.is_plan_repo_label(label))
    }
    updated.add(phase)
    updated.add(_actions.AGENT_READY_LABEL if lane == "agent" else _actions.HUMAN_READY_LABEL)
    updated.update(f"repo:{repository_name}" for repository_name in repo_labels)
    if tickets[ticket_key].get("action") == "split":
        updated.add(_actions.HUMAN_ONLY_LABEL)
    return sorted(updated)




def _direct_approved_snapshot_hash(control: dict, config: tuple[str, str, str], state: dict) -> str:
    """Hash the live Coordinator snapshot used by handoff approval markers."""
    control_key = _actions.key_of(control)
    fresh_control = _actions.get_resolver_issue(control_key, fields=f"parent,labels,status,{config[1]}")
    if _actions.parent_key(fresh_control) != _actions.parent_key(control):
        raise ValueError("The control ticket parent changed during the direct plan update")
    siblings = _actions.search_all(f'parent = "{_actions.parent_key(fresh_control)}" ORDER BY key ASC')
    children = _actions.implementation_children(siblings, fresh_control, config[1], config[0])
    validation_manifest = state.get("validation_manifest")
    deferred = validation_manifest.get("deferred_placement_keys", []) if isinstance(validation_manifest, dict) else []
    snapshot = _actions.ticket_plan_snapshot(
        children, config[1], config[2], planner_plan={"deferred_placement_keys": deferred},
    )
    return _actions.ticket_plan_digest(snapshot)




def stored_coordinator_plan_digest(state: dict) -> str:
    """Rebuild the applied-plan digest from a validated planner task document."""
    from plan_contract import compatibility_assignments, parked_ticket_ids

    plan = state["plan"]
    tickets = plan.get("tickets", [])
    plan_ids = {str(item.get("id") or "") for item in tickets if isinstance(item, dict)}
    assignments = compatibility_assignments(plan, plan_ids - parked_ticket_ids(plan))
    by_id = {str(item.get("id") or ""): item for item in tickets if isinstance(item, dict)}
    for plan_id, assignment in assignments.items():
        ticket = by_id.get(plan_id, {})
        assignment.update({
            "dependencies": ticket.get("dependencies", []),
            "criterion_ids": ticket.get("criterion_ids", []),
            "definition_of_done": ticket.get("definition_of_done", []),
            "touched_modules": ticket.get("touched_modules", []),
        })
    return _actions.ticket_plan_digest({
        "input_snapshot_hash": state["input_snapshot_hash"],
        "input_ticket_snapshot": state["ticket_snapshot"],
        "ticket_assignments": assignments,
        "plan_version": state["plan_version"],
        "diff": plan.get("diff", []),
        "questions": plan.get("questions", []),
        "parking": plan.get("parking", []),
        "question_resolutions": plan.get("question_resolutions", []),
        "assumptions": plan.get("assumptions", []),
        "tickets": tickets,
    })




def apply_direct_resolver_answers(
    control: dict, run_hash: str, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Apply accepted ticket-scoped answers as a validated minor plan revision."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") == "answer"
    ]
    if not selected:
        return actions, None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import expected_parking, validate_plan
    from planner_task_document_state import read_state, store_state

    control_key = _actions.key_of(control)
    saved = read_state(control_key, _actions.parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        return actions, "The current published Planner state is unavailable; accepted answers remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; accepted answers remain pending for review."
    previous_plan_digest = _actions.stored_coordinator_plan_digest(state)

    updated = json.loads(json.dumps(state))
    plan = updated["plan"]
    manifest = updated["validation_manifest"]
    old_parked_ids = {
        str(item.get("ticket_id")) for item in plan.get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    applied = []
    already_applied = []
    ticket_entries = []
    for action_id, action in selected:
        answer = action.get("answer_record")
        if not isinstance(answer, dict) or answer.get("scope") != "tickets":
            continue
        question_id = str(answer.get("question_id") or "")
        comment_id = str(answer.get("comment_id") or "")
        answer_text = str(answer.get("answer") or "").strip()
        ticket_ids = sorted({
            item for item in answer.get("ticket_ids", [])
            if isinstance(item, str) and (
                _actions.ISSUE_KEY_RE.fullmatch(item) or re.fullmatch(r"P-[1-9][0-9]*", item)
            )
        }) if isinstance(answer.get("ticket_ids"), list) else []
        if (
            not re.fullmatch(r"Q-[1-9][0-9]*", question_id)
            or not re.fullmatch(r"[1-9][0-9]*", comment_id)
            or not answer_text or not ticket_ids
        ):
            continue
        question = next((item for item in plan.get("questions", []) if item.get("id") == question_id), None)
        existing_resolution = next((
            item for item in plan.get("question_resolutions", [])
            if item.get("question_id") == question_id and str(item.get("answer_comment_id")) == comment_id
        ), None)
        if question is None and existing_resolution is not None:
            already_applied.append(action_id)
            continue
        if question is None or question.get("scope", "epic") != "tickets":
            continue
        if sorted(question.get("ticket_ids") or []) != ticket_ids:
            continue
        prior = next((
            item for item in manifest.get("prior_questions", [])
            if isinstance(item, dict) and item.get("id") == question_id
        ), None)
        criterion_id = question.get("criterion_id")
        if prior is None:
            continue
        answer_record = {
            "question_id": question_id,
            "answer": answer_text,
            "comment_id": comment_id,
            "source": answer.get("source"),
            "source_ticket": answer.get("ticket"),
        }
        answers = [
            item for item in manifest.get("answers", [])
            if not (isinstance(item, dict) and item.get("question_id") == question_id)
        ]
        answers.append(answer_record)
        manifest["answers"] = answers
        resolution = {
            "question_id": question_id,
            "answer_comment_id": comment_id,
            "summary": answer_text,
            "decision": "confirmed" if action.get("kind") == "factual" else "clarified",
            "ticket_ids": ticket_ids,
            "source_author": answer.get("source_author"),
        }
        if criterion_id:
            resolution["criterion_id"] = criterion_id
        plan["question_resolutions"] = [
            item for item in plan.get("question_resolutions", [])
            if not (isinstance(item, dict) and item.get("question_id") == question_id)
        ] + [resolution]
        plan["questions"] = [item for item in plan.get("questions", []) if item.get("id") != question_id]
        applied.append((action_id, answer, resolution))
        for ticket_key in (item for item in ticket_ids if _actions.ISSUE_KEY_RE.fullmatch(item)):
            ticket_entries.append((ticket_key, action_id, answer, resolution))

    if applied:
        plan["parking"] = expected_parking(plan, manifest)
        new_parked_ids = {
            str(item.get("ticket_id")) for item in plan["parking"]
            if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
        }
        for criterion in plan.get("criteria", []):
            if not isinstance(criterion, dict) or criterion.get("status") == "dropped":
                continue
            covered = {
                str(ticket.get("id")) for ticket in plan.get("tickets", [])
                if isinstance(ticket, dict) and criterion.get("id") in (ticket.get("criterion_ids") or [])
            }
            if covered and covered <= new_parked_ids:
                criterion["status"] = "deferred"
            elif covered - new_parked_ids and criterion.get("status") == "deferred":
                criterion["status"] = "covered"

    if not applied:
        for action_id in already_applied:
            actions[action_id] = {**actions[action_id], "application_status": "applied"}
        return actions, None

    errors = validate_plan(plan, manifest)
    if errors:
        for action_id, _answer, _resolution in applied:
            actions[action_id] = {
                **actions[action_id], "application_track": "planner",
                "application_status": "needs_planner",
                "application_note": "Direct answer validation failed: " + "; ".join(errors[:5]),
            }
        return actions, "Accepted answer(s) need the Planner track: " + "; ".join(errors[:5])

    # Persist ticket-local evidence first. Marker refs make interrupted writes safe to retry.
    checked_control = _actions.get_resolver_issue(
        control_key, fields=f"parent,labels,status,{config[1]}",
    )
    if (
        config[0] not in _actions.labels(checked_control)
        or _actions.parent_key(checked_control) != _actions.parent_key(control)
        or _actions.team_id(checked_control, config[1]) != _actions.team_id(control, config[1])
    ):
        return actions, "The control ticket scope changed; accepted answers remain pending."
    unpark_ids = {
        ticket_key for ticket_key in old_parked_ids - new_parked_ids
        if _actions.ISSUE_KEY_RE.fullmatch(ticket_key)
    }
    entries_by_ticket: dict[str, list[dict]] = {}
    for ticket_key, action_id, answer, resolution in ticket_entries:
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": "decision", "subject": resolution["question_id"],
            "comment_id": str(answer["comment_id"]), "author": str(answer.get("source_author") or "unknown"),
            "decision": str(resolution["summary"])[:300],
            "impact": f"Resolved {resolution['question_id']} for this ticket; approved plan scope is unchanged.",
            "ref": f"plan-v{state['plan_version']}/{resolution['question_id']}",
        })
    source_action = next((action for _action_id, action in selected if action.get("type") == "answer"), {})
    answer_evidence = source_action.get("answer_record") if isinstance(source_action, dict) else {}
    source_comment_id = str(answer_evidence.get("comment_id") or "") if isinstance(answer_evidence, dict) else ""
    author = str(source_action.get("decision_author") or source_action.get("accepted_by") or "Coordinator")
    for ticket_key in unpark_ids:
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": "unparked", "subject": ticket_key,
            "comment_id": source_comment_id or str(source_action.get("decision_comment_id") or "1"),
            "author": author,
            "decision": "Unparked after its blocking question was resolved.",
            "impact": "The ticket is eligible for readiness checks if no other blocker remains.",
            "ref": f"plan-v{state['plan_version']}/unpark-{source_action.get('question', 'resolved')}-{ticket_key}",
        })

    live_issues: dict[str, dict] = {}
    for ticket_key, entries in entries_by_ticket.items():
        child = _actions.get_resolver_issue(
            ticket_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if (
            _actions.parent_key(child) != _actions.parent_key(control) or ticket_key == control_key
            or _actions.is_control_ticket(child, config[0])
            or _actions.team_id(child, config[1]) != _actions.team_id(control, config[1])
        ):
            # P-N proposals and tickets outside this Control's Team wait for the Planner track.
            continue
        current_snapshot = _actions.planner_ticket_snapshot([child], config[1]).get(ticket_key)
        expected_snapshot = state.get("ticket_snapshot", {}).get(ticket_key)
        if current_snapshot != expected_snapshot:
            return actions, f"{ticket_key} changed since the approved plan; its answer remains pending."
        live_issues[ticket_key] = child
        issue_description = _actions.comment_body({"body": _actions.value(child, "description") or ""})
        target_description = _actions.append_coordinator_updates(
            issue_description, entries, plan_version=state["plan_version"],
        )
        child_labels = _actions.labels(child)
        target_labels = (
            _actions._unparked_ticket_labels(child, ticket_key, plan, config[1])
            if ticket_key in unpark_ids else sorted(set(child_labels))
        )
        fields = {}
        if target_description != issue_description:
            fields["description"] = target_description
        if target_labels != sorted(child_labels):
            fields["labels"] = target_labels
        if fields:
            _actions.call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = _actions.get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        verified_description = _actions.comment_body({"body": _actions.value(verified, "description") or ""})
        if any(entry["ref"] not in verified_description for entry in entries):
            raise RuntimeError(f"Coordinator update block was not verified on {ticket_key}")
        if ticket_key in unpark_ids and _actions.UNCLARIFIED_LABEL in _actions.labels(verified):
            raise RuntimeError(f"Unparked label was not removed from {ticket_key}")

    if unpark_ids:
        parking_data = parking_state.read(control_key)
        records = dict(parking_data.get("records") or {})
        for ticket_key in unpark_ids:
            issue = live_issues.get(ticket_key)
            if issue is None:
                continue
            record = records.get(ticket_key)
            if not isinstance(record, dict):
                recovered = parking_state.footer_reasons(
                    _actions.comment_body({"body": _actions.value(issue, "description") or ""}),
                )
                if not recovered:
                    continue
                record = {"status": "parked", "reasons": recovered, "plan_version": state["plan_version"]}
            records[ticket_key] = parking_state.close_record(
                record, author=author,
                source_comment_id=str(source_action.get("decision_comment_id") or source_comment_id or "1"),
            )
        if records:
            parking_state.write(
                control_key, _actions.parent_key(control), str(_actions.value(control, "summary") or control_key), records,
            )

    revision = state.get("minor_revision", 0) + 1
    change_log = list(state.get("change_log", []))
    change_log.extend({
        "minor_revision": revision,
        "action_id": action_id,
        "type": "answer",
        "question_id": resolution["question_id"],
        "source_comment_id": str(answer["comment_id"]),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id, answer, resolution in applied)
    updated["minor_revision"] = revision
    updated["change_log"] = change_log[-50:]
    if run.get("plan_applied"):
        new_plan_digest = _actions.stored_coordinator_plan_digest(updated)
        application_marker = _actions.plan_application_marker(str(state["published_comment_id"]), new_plan_digest)
        approved_snapshot_hash = _actions._direct_approved_snapshot_hash(control, config, updated)
        applied_marker = f"Coordinator plan applied: {new_plan_digest} {approved_snapshot_hash}"
        receipt = _actions.call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Applied direct plan revision\n\n"
                f"Plan revision: v{state['plan_version']}.{revision}\n"
                f"Coordinator plan minor revision: {previous_plan_digest} {new_plan_digest}\n"
                f"{application_marker}\n{applied_marker}"
            ),
        })
        if not str(receipt.get("id") or "").isdigit():
            raise RuntimeError("Jira did not confirm the direct plan revision receipt")
    store_state(control_key, updated)
    for action_id, _answer, _resolution in applied:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
        }
    for action_id in already_applied:
        actions[action_id] = {**actions[action_id], "application_status": "applied"}
    return actions, None




def apply_direct_resolver_parking(
    control: dict, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Apply accepted park/unpark actions without asking the Planner to rerun."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") in {"park", "unpark"}
        and actions[action_id].get("application_status") != "applied"
    ]
    if not selected:
        return actions, None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import expected_parking, validate_plan
    from planner_task_document_state import read_state, store_state

    control_key = _actions.key_of(control)
    saved = read_state(control_key, _actions.parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        return actions, "The current published Planner state is unavailable; accepted parking actions remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; accepted parking actions remain pending."
    previous_plan_digest = _actions.stored_coordinator_plan_digest(state)

    updated = json.loads(json.dumps(state))
    plan = updated["plan"]
    manifest = updated["validation_manifest"]
    plan_tickets = {
        str(item.get("id")): item for item in plan.get("tickets", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    manual = list(manifest.get("manual_parking") or [])
    accepted = []
    blocked = []

    for action_id, action in selected:
        ticket_key = str(action.get("ticket") or "")
        if not _actions.ISSUE_KEY_RE.fullmatch(ticket_key) or ticket_key not in plan_tickets:
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Direct parking only applies to an existing Jira ticket in the current plan.",
            }
            continue
        if action.get("type") == "park":
            reason_text = str(action.get("proposal") or action.get("summary") or action.get("reason") or "").strip()
            if not reason_text:
                actions[action_id] = {
                    **action, "application_status": "needs_human_review",
                    "application_note": "Parking needs a recorded reason.",
                }
                continue
            author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200]
            comment_id = str(action.get("decision_comment_id") or "")
            if not comment_id.isdigit():
                comment_id = next((
                    str(item.get("comment_id")) for item in action.get("citations", [])
                    if isinstance(item, dict) and item.get("type") == "comment"
                    and str(item.get("comment_id") or "").isdigit()
                ), "")
            if not comment_id:
                actions[action_id] = {
                    **action, "application_status": "needs_human_review",
                    "application_note": "Parking needs a source Jira comment ID.",
                }
                continue
            if not any(
                isinstance(item, dict) and item.get("ticket_id") == ticket_key
                and item.get("source_comment_id") == comment_id for item in manual
            ):
                manual.append({
                    "ticket_id": ticket_key, "text": reason_text[:500],
                    "author": author, "source_comment_id": comment_id,
                })
            accepted.append(action_id)
        else:
            # Refresh external blocker states before deciding whether every
            # parking reason has cleared. A human acceptance alone cannot
            # override an open question or an incomplete Jira blocker.
            external = manifest.get("external_dependencies")
            if isinstance(external, dict):
                for dependency in external.get(ticket_key, []):
                    if not isinstance(dependency, dict) or not _actions.ISSUE_KEY_RE.fullmatch(str(dependency.get("key") or "")):
                        continue
                    blocker = _actions.get_resolver_issue(str(dependency["key"]), fields="status")
                    dependency["status"] = _actions.status_name(blocker) or "Unknown"
            # A catalog change can resolve the no-route reason. Recompute
            # current Team-specific routes instead of trusting the old plan's
            # route snapshot for this decision.
            if any(
                isinstance(reason, dict) and reason.get("type") == "no_implementation_agent"
                for item in plan.get("parking", []) if isinstance(item, dict) and item.get("ticket_id") == ticket_key
                for reason in item.get("reasons", [])
            ):
                catalog = _actions.bot_registry()
                route_map = dict(manifest.get("agent_routes") or {})
                available = set(manifest.get("available_repositories") or [])
                coordinator_team = str(manifest.get("control_team_id") or "")
                native_repositories = _actions.coordinator_repositories()
                native_agent = _actions.implementation_bot()
                native_name = next((name for name, item in catalog["agents"].items() if item == native_agent), "")
                for planned_key, planned_ticket in plan_tickets.items():
                    routing = planned_ticket.get("routing") if isinstance(planned_ticket.get("routing"), dict) else {}
                    repository = routing.get("repository")
                    if not isinstance(repository, str):
                        continue
                    live = next((
                        item for item in manifest.get("implementation_tickets", [])
                        if isinstance(item, dict) and item.get("key") == planned_key
                    ), {})
                    owner_team = str(live.get("team_id") or routing.get("team_id") or coordinator_team)
                    delegated = _actions.delegated_implementations().get(repository)
                    if isinstance(delegated, dict) and str(delegated.get("team_id") or "") == owner_team:
                        agent_name = str(delegated.get("agent") or "")
                        agent = catalog["agents"].get(agent_name)
                        if isinstance(agent, dict):
                            route_map[repository] = {
                                **delegated, "config_path": agent.get("config_path"),
                                "trigger": agent.get("trigger"),
                            }
                            available.add(repository)
                    elif repository in native_repositories and owner_team == coordinator_team and native_name:
                        route_map[repository] = {
                            "agent": native_name, "config_path": native_agent.get("config_path"),
                            "trigger": native_agent.get("trigger"),
                        }
                        available.add(repository)
                manifest["agent_routes"] = route_map
                manifest["available_repositories"] = sorted(available)
            # Manual reasons can be cleared by an accepted human unpark action.
            before_unpark_manual = manual
            manual = [item for item in manual if not (isinstance(item, dict) and item.get("ticket_id") == ticket_key)]
            plan["parking"] = expected_parking(plan, {**manifest, "manual_parking": manual})
            remains = next((
                item for item in plan["parking"] if item.get("ticket_id") == ticket_key
            ), None)
            if remains:
                blocked.append((action_id, ticket_key, remains.get("reasons", [])))
                # Preserve its manual reason if another reason still blocks it.
                manual = before_unpark_manual
                continue
            accepted.append(action_id)

    if not accepted:
        for action_id, ticket_key, reasons in blocked:
            actions[action_id] = {
                **actions[action_id], "application_status": "blocked",
                "application_note": f"{ticket_key} still has unresolved parking reasons: {_actions._parking_reason_text(reasons)}",
            }
        return actions, None

    manifest["manual_parking"] = manual
    plan["parking"] = expected_parking(plan, manifest)
    old_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in state["plan"].get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    new_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in plan.get("parking", [])
        if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    old_parked = set(old_parking_by_ticket)
    new_parked = set(new_parking_by_ticket)
    existing_plan_keys = {ticket_key for ticket_key in plan_tickets if _actions.ISSUE_KEY_RE.fullmatch(ticket_key)}
    changed_keys = (
        (old_parked ^ new_parked)
        | {ticket_key for ticket_key in old_parked & new_parked
           if old_parking_by_ticket.get(ticket_key) != new_parking_by_ticket.get(ticket_key)}
    ) & existing_plan_keys
    if not changed_keys:
        for action_id in accepted:
            actions[action_id] = {**actions[action_id], "application_status": "applied"}
        return actions, None

    for criterion in plan.get("criteria", []):
        if not isinstance(criterion, dict) or criterion.get("status") == "dropped":
            continue
        covered = {
            str(ticket.get("id")) for ticket in plan.get("tickets", [])
            if isinstance(ticket, dict) and criterion.get("id") in (ticket.get("criterion_ids") or [])
        }
        if covered and covered <= new_parked:
            criterion["status"] = "deferred"
        elif covered - new_parked and criterion.get("status") == "deferred":
            criterion["status"] = "covered"

    errors = validate_plan(plan, manifest)
    if errors:
        for action_id in accepted:
            actions[action_id] = {
                **actions[action_id], "application_status": "needs_planner",
                "application_note": "Parking change failed plan validation: " + "; ".join(errors[:5]),
            }
        return actions, "Accepted parking action(s) need Planner review: " + "; ".join(errors[:5])

    checked_control = _actions.get_resolver_issue(control_key, fields=f"parent,labels,status,{config[1]}")
    if (
        config[0] not in _actions.labels(checked_control)
        or _actions.parent_key(checked_control) != _actions.parent_key(control)
        or _actions.team_id(checked_control, config[1]) != _actions.team_id(control, config[1])
    ):
        return actions, "The control ticket scope changed; accepted parking actions remain pending."

    parking_data = parking_state.read(control_key)
    records = dict(parking_data.get("records") or {})
    entries_by_ticket: dict[str, list[dict]] = {}
    for action_id in accepted:
        action = actions[action_id]
        ticket_key = str(action.get("ticket") or "")
        source_comment_id = str(action.get("decision_comment_id") or "")
        if not source_comment_id.isdigit():
            source_comment_id = next((
                str(item.get("comment_id")) for item in action.get("citations", [])
                if isinstance(item, dict) and item.get("type") == "comment"
                and str(item.get("comment_id") or "").isdigit()
            ), "")
        if not source_comment_id:
            source_comment_id = "1"
        author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200]
        kind = "parked" if action.get("type") == "park" else "unparked"
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": kind, "subject": ticket_key,
            "comment_id": source_comment_id, "author": author,
            "decision": (
                "Parked: " + _actions._parking_reason_text(next(
                    (item.get("reasons", []) for item in plan["parking"] if item.get("ticket_id") == ticket_key), []
                )) if kind == "parked" else "Unparked after all recorded reasons were resolved."
            ),
            "impact": "Excluded from implementation readiness until reasons clear." if kind == "parked"
            else "Eligible for readiness checks if no other blocker remains.",
            "machine": _actions._parking_machine_line(next(
                (item.get("reasons", []) for item in plan["parking"] if item.get("ticket_id") == ticket_key), []
            )) if kind == "parked" else None,
            "ref": f"plan-v{state['plan_version']}/{kind}-{ticket_key}-{action_id}",
        })

    # Parking cascades through the dependency DAG. Give every ticket whose
    # parked state changed its own visible, idempotent footer entry.
    fallback_action_id = accepted[0]
    fallback_action = actions[fallback_action_id]
    fallback_comment_id = str(fallback_action.get("decision_comment_id") or "")
    if not fallback_comment_id.isdigit():
        fallback_comment_id = next((
            str(item.get("comment_id")) for item in fallback_action.get("citations", [])
            if isinstance(item, dict) and item.get("type") == "comment"
            and str(item.get("comment_id") or "").isdigit()
        ), "1")
    fallback_author = str(
        fallback_action.get("decision_author") or fallback_action.get("accepted_by") or "human reviewer"
    )[:200]
    for ticket_key in sorted(changed_keys):
        if ticket_key in entries_by_ticket:
            continue
        parked_now = ticket_key in new_parked
        reasons = new_parking_by_ticket.get(ticket_key, [])
        kind = "parked" if parked_now else "unparked"
        entries_by_ticket[ticket_key] = [{
            "plan_version": state["plan_version"], "type": kind, "subject": ticket_key,
            "comment_id": fallback_comment_id, "author": fallback_author,
            "decision": "Parked: " + _actions._parking_reason_text(reasons) if parked_now
            else "Unparked after all recorded reasons were resolved.",
            "impact": "Excluded from implementation readiness until reasons clear." if parked_now
            else "Eligible for readiness checks if no other blocker remains.",
            "machine": _actions._parking_machine_line(reasons) if parked_now else None,
            "ref": f"plan-v{state['plan_version']}/{kind}-cascade-{ticket_key}-{fallback_action_id}",
        }]

    live_issues = {}
    for ticket_key in sorted(changed_keys):
        child = _actions.get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if (
            _actions.parent_key(child) != _actions.parent_key(control) or _actions.is_control_ticket(child, config[0])
            or _actions.team_id(child, config[1]) != _actions.team_id(control, config[1])
        ):
            return actions, f"{ticket_key} changed its parent or Team; accepted parking actions remain pending."
        if _actions.planner_ticket_snapshot([child], config[1]).get(ticket_key) != state.get("ticket_snapshot", {}).get(ticket_key):
            return actions, f"{ticket_key} changed since the approved plan; accepted parking actions remain pending."
        live_issues[ticket_key] = child

    for ticket_key in sorted(changed_keys):
        child = live_issues[ticket_key]
        entries = entries_by_ticket.get(ticket_key, [])
        description = _actions.comment_body({"body": _actions.value(child, "description") or ""})
        target_description = _actions.append_coordinator_updates(description, entries, plan_version=state["plan_version"])
        old_labels = set(_actions.labels(child))
        target_labels = (
            sorted(old_labels | {_actions.UNCLARIFIED_LABEL}) if ticket_key in new_parked
            else _actions._unparked_ticket_labels(child, ticket_key, plan, config[1])
        )
        fields = {}
        if target_description != description:
            fields["description"] = target_description
        if set(target_labels) != old_labels:
            fields["labels"] = sorted(target_labels)
        if fields:
            _actions.call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = _actions.get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        verified_description = _actions.comment_body({"body": _actions.value(verified, "description") or ""})
        if any(entry["ref"] not in verified_description for entry in entries):
            raise RuntimeError(f"Coordinator parking entry was not verified for {ticket_key}")
        if (ticket_key in new_parked) != (_actions.UNCLARIFIED_LABEL in _actions.labels(verified)):
            raise RuntimeError(f"Coordinator parking label was not verified for {ticket_key}")

    for ticket_key in sorted(changed_keys):
        if ticket_key in new_parked:
            reasons = new_parking_by_ticket[ticket_key]
            record = parking_state.record(
                ticket_key, reasons=reasons, plan_version=state["plan_version"],
                author=str(entries_by_ticket[ticket_key][-1]["author"]),
                source_comment_id=str(entries_by_ticket[ticket_key][-1]["comment_id"]),
                existing=records.get(ticket_key),
            )
            records[ticket_key] = record
        else:
            record = records.get(ticket_key)
            if not isinstance(record, dict):
                description = _actions.comment_body({"body": _actions.value(live_issues[ticket_key], "description") or ""})
                recovered = parking_state.footer_reasons(description)
                record = {"status": "parked", "reasons": recovered, "plan_version": state["plan_version"]}
            records[ticket_key] = parking_state.close_record(
                record, author=str(entries_by_ticket[ticket_key][-1]["author"]),
                source_comment_id=str(entries_by_ticket[ticket_key][-1]["comment_id"]),
            )
    parking_state.write(control_key, _actions.parent_key(control), str(_actions.value(control, "summary") or control_key), records)

    revision = state.get("minor_revision", 0) + 1
    updated["minor_revision"] = revision
    change_log = list(state.get("change_log", []))
    change_log.extend({
        "minor_revision": revision, "action_id": action_id,
        "type": actions[action_id].get("type"), "ticket": actions[action_id].get("ticket"),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id in accepted)
    updated["change_log"] = change_log[-50:]
    if run.get("plan_applied"):
        new_plan_digest = _actions.stored_coordinator_plan_digest(updated)
        application_marker = _actions.plan_application_marker(str(state["published_comment_id"]), new_plan_digest)
        approved_snapshot_hash = _actions._direct_approved_snapshot_hash(control, config, updated)
        applied_marker = f"Coordinator plan applied: {new_plan_digest} {approved_snapshot_hash}"
        receipt = _actions.call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Applied direct plan revision\n\n"
                f"Plan revision: v{state['plan_version']}.{revision}\n"
                f"Coordinator plan minor revision: {previous_plan_digest} {new_plan_digest}\n"
                f"{application_marker}\n{applied_marker}"
            ),
        })
        if not str(receipt.get("id") or "").isdigit():
            raise RuntimeError("Jira did not confirm the direct parking revision receipt")
    store_state(control_key, updated)
    for action_id in accepted:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
        }
    for action_id, ticket_key, reasons in blocked:
        actions[action_id] = {
            **actions[action_id], "application_status": "blocked",
            "application_note": f"{ticket_key} still has unresolved parking reasons: {_actions._parking_reason_text(reasons)}",
        }
    return actions, None




def apply_direct_resolver_dependencies(
    control: dict, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Apply accepted dependency edits as a validated, minor plan revision."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") in {"add_dependency", "remove_dependency"}
        and actions[action_id].get("application_status") != "applied"
    ]
    if not selected:
        return actions, None
    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from plan_contract import expected_parking, validate_plan
    from planner_task_document_state import read_state, store_state

    control_key = _actions.key_of(control)
    saved = read_state(control_key, _actions.parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        return actions, "The current published Planner state is unavailable; dependency edits remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; dependency edits remain pending."
    previous_plan_digest = _actions.stored_coordinator_plan_digest(state)
    updated = json.loads(json.dumps(state))
    plan = updated["plan"]
    manifest = updated["validation_manifest"]
    tickets = {
        str(item.get("id")): item for item in plan.get("tickets", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    original_parking = plan.get("parking", [])
    modified: dict[str, dict] = {}
    ready: list[str] = []

    for action_id, action in selected:
        ticket_key = str(action.get("ticket") or "")
        blocker_key = str(action.get("blocker") or "")
        if ticket_key not in tickets or blocker_key not in tickets or ticket_key == blocker_key:
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Direct dependency edits require two distinct tickets in the published plan.",
            }
            continue
        ticket = tickets[ticket_key]
        dependencies = ticket.get("dependencies") if isinstance(ticket.get("dependencies"), list) else []
        dependencies = sorted({item for item in dependencies if isinstance(item, str)})
        if action.get("type") == "add_dependency":
            if blocker_key not in dependencies:
                ticket["dependencies"] = sorted([*dependencies, blocker_key])
        else:
            ticket["dependencies"] = [item for item in dependencies if item != blocker_key]
        modified[ticket_key] = action
        ready.append(action_id)

    if not ready:
        return actions, None
    dependency_intents: dict[tuple[str, str], bool] = {}
    conflicting_edges = set()
    for action_id in ready:
        action = actions[action_id]
        edge = (str(action.get("ticket") or ""), str(action.get("blocker") or ""))
        should_exist = action.get("type") == "add_dependency"
        if edge in dependency_intents and dependency_intents[edge] != should_exist:
            conflicting_edges.add(edge)
        dependency_intents[edge] = should_exist
    if conflicting_edges:
        for action_id in ready:
            action = actions[action_id]
            edge = (str(action.get("ticket") or ""), str(action.get("blocker") or ""))
            if edge in conflicting_edges:
                actions[action_id] = {
                    **action, "application_status": "needs_human_review",
                    "application_note": "Accepted actions both add and remove the same dependency.",
                }
        return actions, "Conflicting dependency actions need human review before application."
    plan["parking"] = expected_parking(plan, manifest)
    original_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in original_parking if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    new_parking_by_ticket = {
        str(item.get("ticket_id")): item.get("reasons", [])
        for item in plan["parking"] if isinstance(item, dict) and isinstance(item.get("ticket_id"), str)
    }
    original_parked = set(original_parking_by_ticket)
    new_parked = set(new_parking_by_ticket)
    planned_issue_keys = {key for key in tickets if _actions.ISSUE_KEY_RE.fullmatch(key)}
    changed_parking_keys = (
        (original_parked ^ new_parked)
        | {key for key in original_parked & new_parked
           if original_parking_by_ticket.get(key) != new_parking_by_ticket.get(key)}
    ) & planned_issue_keys
    for criterion in plan.get("criteria", []):
        if not isinstance(criterion, dict) or criterion.get("status") == "dropped":
            continue
        covered = {
            str(ticket.get("id")) for ticket in plan.get("tickets", [])
            if isinstance(ticket, dict) and criterion.get("id") in (ticket.get("criterion_ids") or [])
        }
        if covered and covered <= new_parked:
            criterion["status"] = "deferred"
        elif covered - new_parked and criterion.get("status") == "deferred":
            criterion["status"] = "covered"
    errors = validate_plan(plan, manifest)
    if errors:
        for action_id in ready:
            actions[action_id] = {
                **actions[action_id], "application_status": "needs_planner",
                "application_note": "Dependency change failed plan validation: " + "; ".join(errors[:5]),
            }
        return actions, "Accepted dependency change needs Planner review: " + "; ".join(errors[:5])

    checked_control = _actions.get_resolver_issue(control_key, fields=f"parent,labels,status,{config[1]}")
    if (
        config[0] not in _actions.labels(checked_control)
        or _actions.parent_key(checked_control) != _actions.parent_key(control)
        or _actions.team_id(checked_control, config[1]) != _actions.team_id(control, config[1])
    ):
        return actions, "The control ticket scope changed; accepted dependency edits remain pending."

    live: dict[str, dict] = {}
    original_snapshots = state.get("ticket_snapshot", {})
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        for issue_key in (ticket_key, blocker_key):
            if issue_key in live:
                continue
            issue = _actions.get_resolver_issue(
                issue_key,
                fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
            )
            if _actions.parent_key(issue) != _actions.parent_key(control) or _actions.team_id(issue, config[1]) != _actions.team_id(control, config[1]):
                return actions, f"{issue_key} is no longer in the control ticket's Epic and Team."
            expected = original_snapshots.get(issue_key)
            current = _actions.planner_ticket_snapshot([issue], config[1]).get(issue_key)
            if not isinstance(expected, dict) or not isinstance(current, dict):
                return actions, f"{issue_key} is missing from the approved plan snapshot."
            # A retry after a successful Jira link write is safe: tolerate only
            # the requested blocker set on the blocked ticket. All other inputs
            # remain protected by the original plan snapshot.
            current_without_links = {key: value for key, value in current.items() if key != "blockers"}
            expected_without_links = {key: value for key, value in expected.items() if key != "blockers"}
            if current_without_links != expected_without_links:
                return actions, f"{issue_key} changed since the approved plan; dependency edits remain pending."
            expected_blockers = {
                item for item in expected.get("blockers", []) if isinstance(item, str)
            }
            current_blockers = {
                item for item in current.get("blockers", []) if isinstance(item, str)
            }
            targeted_blockers = {
                blocker for (blocked, blocker) in dependency_intents if blocked == issue_key
            }
            if (current_blockers - targeted_blockers) != (expected_blockers - targeted_blockers):
                return actions, f"{issue_key} has an unrelated dependency change; refresh the plan before applying edits."
            for blocker in targeted_blockers:
                expected_value = blocker in expected_blockers
                desired_value = dependency_intents[(issue_key, blocker)]
                if (blocker in current_blockers) not in {expected_value, desired_value}:
                    return actions, f"{issue_key} has a conflicting dependency change; refresh the plan before applying edits."
            live[issue_key] = issue

    for issue_key in sorted(changed_parking_keys):
        if issue_key in live:
            continue
        issue = _actions.get_resolver_issue(
            issue_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if _actions.parent_key(issue) != _actions.parent_key(control) or _actions.team_id(issue, config[1]) != _actions.team_id(control, config[1]):
            return actions, f"{issue_key} is no longer in the control ticket's Epic and Team."
        expected = original_snapshots.get(issue_key)
        current = _actions.planner_ticket_snapshot([issue], config[1]).get(issue_key)
        if not isinstance(expected, dict) or current != expected:
            return actions, f"{issue_key} changed since the approved plan; dependent parking remains pending."
        live[issue_key] = issue

    # All ticket scope and DAG checks pass before the first Jira mutation.
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        if action.get("type") == "add_dependency":
            _actions.ensure_block_link(ticket_key, blocker_key)
        else:
            _actions.remove_block_link(ticket_key, blocker_key)

    refreshed = {}
    for issue_key in live:
        refreshed[issue_key] = _actions.get_resolver_issue(
            issue_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        blockers, _related = _actions.linked_issues(refreshed[ticket_key])
        should_exist = action.get("type") == "add_dependency"
        if (blocker_key in blockers) != should_exist:
            raise RuntimeError(f"Jira dependency {blocker_key} -> {ticket_key} did not match the accepted action")

    # Bring the stored plan snapshot and repository review forward with the
    # verified link changes, keeping the original major plan version intact.
    for issue_key, issue in refreshed.items():
        snapshot = _actions.planner_ticket_snapshot([issue], config[1]).get(issue_key)
        if snapshot is not None:
            updated["ticket_snapshot"][issue_key] = snapshot
        live_context = next((item for item in manifest.get("implementation_tickets", [])
                             if isinstance(item, dict) and item.get("key") == issue_key), None)
        if live_context is not None:
            live_context["blockers"] = sorted(_actions.linked_issues(issue)[0])
            live_context["related"] = sorted(_actions.linked_issues(issue)[1])
    manifest["ticket_snapshot"] = updated["ticket_snapshot"]
    snapshot_hash = _actions.ticket_plan_digest(updated["ticket_snapshot"])
    manifest["ticket_snapshot_hash"] = snapshot_hash
    updated["input_snapshot_hash"] = snapshot_hash
    plan["input_snapshot_hash"] = snapshot_hash
    review = updated.get("repository_review")
    if isinstance(review, dict):
        review["ticket_snapshot"] = updated["ticket_snapshot"]
        review["ticket_snapshot_hash"] = snapshot_hash
        review["validation_manifest"] = json.loads(json.dumps(manifest))
        review["request_id"] = hashlib.sha256(
            (str(review.get("request_id") or "") + snapshot_hash).encode("utf-8")
        ).hexdigest()

    revision = state.get("minor_revision", 0) + 1
    updated["minor_revision"] = revision
    dependency_change_log = [{
        "minor_revision": revision, "action_id": action_id,
        "type": actions[action_id].get("type"), "ticket": actions[action_id].get("ticket"),
        "blocker": actions[action_id].get("blocker"),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id in ready]
    for ticket_key in sorted(changed_parking_keys):
        source_action_id = next((
            action_id for action_id in ready
            if actions[action_id].get("ticket") == ticket_key or actions[action_id].get("blocker") == ticket_key
        ), ready[0])
        dependency_change_log.append({
            "minor_revision": revision,
            "action_id": f"{source_action_id}/parking/{ticket_key}",
            "type": "park" if ticket_key in new_parked else "unpark",
            "ticket": ticket_key,
            "cause_action_id": source_action_id,
            "decision_comment_id": actions[source_action_id].get("decision_comment_id"),
            "reasons": new_parking_by_ticket.get(ticket_key, []),
        })
    updated["change_log"] = [*(state.get("change_log") or []), *dependency_change_log][-50:]

    entries_by_ticket: dict[str, list[dict]] = {}
    for action_id in ready:
        action = actions[action_id]
        ticket_key = str(action.get("ticket"))
        blocker_key = str(action.get("blocker"))
        citations = action.get("citations", [])
        source = next((item for item in citations if isinstance(item, dict) and item.get("type") == "comment"), {})
        source_id = str(source.get("comment_id") or action.get("decision_comment_id") or "1")
        author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")
        entry_type = "new_dependency" if action.get("type") == "add_dependency" else "dependency_removed"
        ref_action = re.sub(r"[^A-Za-z0-9_.:-]", "-", action_id)
        entry = {
            "plan_version": state["plan_version"], "type": entry_type,
            "subject": f"{blocker_key} → {ticket_key}", "comment_id": source_id,
            "author": author[:200],
            "decision": f"{blocker_key} {('now blocks' if entry_type == 'new_dependency' else 'no longer blocks')} {ticket_key}.",
            "impact": "The dependency order in the approved plan was updated.",
            "ref": f"plan-v{state['plan_version']}/dependency-{ref_action}",
        }
        entries_by_ticket.setdefault(ticket_key, []).append(entry)

    parking_records = dict(parking_state.read(control_key).get("records") or {}) if changed_parking_keys else {}
    parking_sources: dict[str, tuple[str, str]] = {}
    for ticket_key in sorted(changed_parking_keys):
        source_action_id = next((
            action_id for action_id in ready
            if actions[action_id].get("ticket") == ticket_key or actions[action_id].get("blocker") == ticket_key
        ), ready[0])
        action = actions[source_action_id]
        citations = action.get("citations", [])
        source = next((item for item in citations if isinstance(item, dict) and item.get("type") == "comment"), {})
        source_id = str(source.get("comment_id") or action.get("decision_comment_id") or "1")
        if not source_id.isdigit():
            source_id = "1"
        author = str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200]
        parking_sources[ticket_key] = (author, source_id)
        parked_now = ticket_key in new_parked
        reasons = new_parking_by_ticket.get(ticket_key, [])
        kind = "parked" if parked_now else "unparked"
        suffix = re.sub(r"[^A-Za-z0-9_.:-]", "-", source_action_id)
        entries_by_ticket.setdefault(ticket_key, []).append({
            "plan_version": state["plan_version"], "type": kind, "subject": ticket_key,
            "comment_id": source_id, "author": author,
            "decision": "Parked: " + _actions._parking_reason_text(reasons) if parked_now
            else "Unparked after dependency changes resolved its remaining reasons.",
            "impact": "Excluded from implementation readiness until every reason clears." if parked_now
            else "Eligible for readiness checks if no other blocker remains.",
            "machine": _actions._parking_machine_line(reasons) if parked_now else None,
            "ref": f"plan-v{state['plan_version']}/{kind}-dependency-{ticket_key}-{suffix}",
        })

    # Preflight all unpark label restoration before changing dependency links.
    for ticket_key in changed_parking_keys - new_parked:
        try:
            _actions._unparked_ticket_labels(live[ticket_key], ticket_key, plan, config[1])
        except ValueError as error:
            return actions, f"{ticket_key} cannot be safely unparked by this dependency change: {error}"

    verified_issues = {}
    for ticket_key, entries in sorted(entries_by_ticket.items()):
        issue = refreshed[ticket_key]
        description = _actions.comment_body({"body": value(issue, "description") or ""})
        target_description = _actions.append_coordinator_updates(
            description, entries, plan_version=state["plan_version"],
        )
        current_labels = set(_actions.labels(issue))
        if ticket_key in changed_parking_keys:
            target_labels = (
                sorted(current_labels | {_actions.UNCLARIFIED_LABEL}) if ticket_key in new_parked
                else _actions._unparked_ticket_labels(issue, ticket_key, plan, config[1])
            )
        else:
            target_labels = sorted(current_labels)
        fields = {}
        if target_description != description:
            fields["description"] = target_description
        if set(target_labels) != current_labels:
            fields["labels"] = target_labels
        if fields:
            _actions.call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = _actions.get_resolver_issue(
            ticket_key, fields=f"description,labels,issuelinks,{config[1]}",
        )
        verified_description = _actions.comment_body({"body": value(verified, "description") or ""})
        if any(str(entry.get("ref") or "") not in verified_description for entry in entries):
            raise RuntimeError(f"Dependency or parking footer was not verified for {ticket_key}")
        if ticket_key in changed_parking_keys and (
            (ticket_key in new_parked) != (_actions.UNCLARIFIED_LABEL in _actions.labels(verified))
        ):
            raise RuntimeError(f"Dependent parking label was not verified for {ticket_key}")
        verified_issues[ticket_key] = verified

    if changed_parking_keys:
        for ticket_key in sorted(changed_parking_keys):
            if ticket_key in new_parked:
                author, source_id = parking_sources[ticket_key]
                parking_records[ticket_key] = parking_state.record(
                    ticket_key, reasons=new_parking_by_ticket[ticket_key],
                    plan_version=state["plan_version"], author=author,
                    source_comment_id=source_id, existing=parking_records.get(ticket_key),
                )
            else:
                existing_record = parking_records.get(ticket_key)
                if not isinstance(existing_record, dict):
                    description = _actions.comment_body({"body": value(verified_issues[ticket_key], "description") or ""})
                    recovered = parking_state.footer_reasons(description)
                    existing_record = {
                        "status": "parked", "reasons": recovered,
                        "plan_version": state["plan_version"],
                    }
                author, source_id = parking_sources[ticket_key]
                parking_records[ticket_key] = parking_state.close_record(
                    existing_record, author=author, source_comment_id=source_id,
                )
        parking_state.write(
            control_key, _actions.parent_key(control), str(value(control, "summary") or control_key), parking_records,
        )

    new_plan_digest = _actions.stored_coordinator_plan_digest(updated)
    if run.get("plan_applied"):
        application_marker = _actions.plan_application_marker(str(state["published_comment_id"]), new_plan_digest)
        approved_snapshot_hash = _actions._direct_approved_snapshot_hash(control, config, updated)
        applied_marker = f"Coordinator plan applied: {new_plan_digest} {approved_snapshot_hash}"
        receipt = _actions.call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Applied direct plan revision\n\n"
                f"Plan revision: v{state['plan_version']}.{revision}\n"
                f"Coordinator plan minor revision: {previous_plan_digest} {new_plan_digest}\n"
                f"{application_marker}\n{applied_marker}"
            ),
        })
        if not str(receipt.get("id") or "").isdigit():
            raise RuntimeError("Jira did not confirm the dependency plan revision receipt")
    store_state(control_key, updated)
    for action_id in ready:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
            "auto_parked_ticket_ids": sorted(changed_parking_keys & new_parked),
            "auto_unparked_ticket_ids": sorted(changed_parking_keys - new_parked),
        }
    return actions, None
