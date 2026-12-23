"""Close-ticket, reopen and duplicate dependency transfer."""

from __future__ import annotations

from _actions_late import actions as _actions
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path




def _configured_closed_statuses() -> set[str]:
    raw = os.environ.get("COORDINATOR_CLOSED_STATUSES", "Done,Closed,Resolved")
    values = {item.strip().casefold() for item in raw.split(",") if item.strip()}
    if not values:
        raise ValueError("COORDINATOR_CLOSED_STATUSES must name at least one closed Jira status")
    return values




def _verified_merged_pr(controlled_ticket: dict, state: dict, ticket_key: str) -> dict:
    """Find a merged PR in the approved repository that explicitly names the ticket."""
    planned = next((
        item for item in state["plan"].get("tickets", [])
        if isinstance(item, dict) and item.get("id") == ticket_key
    ), None)
    repository = (planned.get("routing") or {}).get("repository") if isinstance(planned, dict) else None
    repo_config = _actions.load_project_repos().get(repository) if isinstance(repository, str) else None
    if not isinstance(repo_config, dict):
        raise ValueError(f"{ticket_key} has no configured repository for merged-PR verification")
    upstream = _actions.github_repo(repo_config)
    raw = _actions.run_gh([
        "pr", "list", "--repo", upstream, "--state", "merged", "--search", ticket_key,
        "--limit", "100", "--json", "number,title,body,url,state",
    ])
    prs = json.loads(raw)
    if not isinstance(prs, list):
        raise RuntimeError(f"GitHub returned an invalid merged PR list for {ticket_key}")
    for pr in prs:
        if not isinstance(pr, dict) or str(pr.get("state") or "").casefold() != "merged":
            continue
        reference_text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(ticket_key)}(?![A-Za-z0-9_-])", reference_text, re.IGNORECASE):
            return {"repository": upstream, "number": pr.get("number"), "url": pr.get("url")}
    raise ValueError(f"No merged PR in {upstream} explicitly references {ticket_key}")




def _has_duplicate_link(issue: dict, duplicate_key: str) -> bool:
    for link in _actions.value(issue, "issuelinks") or []:
        if not isinstance(link, dict):
            continue
        link_type = link.get("type") or {}
        description = " ".join(str(link_type.get(field) or "") for field in ("name", "inward", "outward"))
        if "duplicate" not in description.casefold():
            continue
        other = _actions.key_of(link.get("inwardIssue") or link.get("inward_issue") or link.get("outwardIssue") or link.get("outward_issue"))
        if other == duplicate_key:
            return True
    return False




def _duplicate_transfer_dependents(ticket_key: str, duplicate_key: str, dependents: list[dict]) -> list[str] | None:
    """Return affected dependents, or None when transfer would create a self-edge."""
    selected = [
        str(item.get("id") or "") for item in dependents
        if isinstance(item, dict)
        and isinstance(item.get("dependencies"), list)
        and ticket_key in item["dependencies"]
    ]
    if duplicate_key in selected:
        return None
    return sorted(set(item for item in selected if item))




def apply_direct_resolver_closures(
    control: dict, run: dict, actions: dict, selected_ids: list[str], config: tuple[str, str, str],
) -> tuple[dict, str | None]:
    """Close accepted, independently verified tickets with a minor plan audit entry."""
    selected = [
        (action_id, actions[action_id]) for action_id in selected_ids
        if isinstance(actions.get(action_id), dict)
        and actions[action_id].get("status") == "accepted"
        and actions[action_id].get("application_track") == "direct"
        and actions[action_id].get("type") == "close"
        and (actions[action_id].get("close_reason") != "obsolete" or actions[action_id].get("approved_plan") is True)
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
        return actions, "The current published Planner state is unavailable; closure actions remain pending."
    state = saved["data"]
    if state.get("plan_version") != run.get("plan_version"):
        return actions, "The Resolver run belongs to an older plan version; closure actions remain pending."
    previous_plan_digest = _actions.stored_coordinator_plan_digest(state)

    ready = []
    live = {}
    duplicate_dependents: dict[str, list[str]] = {}
    for action_id, action in selected:
        ticket_key = str(action.get("ticket") or "")
        planned = next((
            item for item in state["plan"].get("tickets", [])
            if isinstance(item, dict) and item.get("id") == ticket_key
        ), None)
        if not _actions.ISSUE_KEY_RE.fullmatch(ticket_key) or planned is None:
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Direct closure requires an existing ticket in the published plan.",
            }
            continue
        issue = _actions.get_resolver_issue(
            ticket_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,resolution,comment,{config[1]}",
            comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
        )
        if _actions.parent_key(issue) != _actions.parent_key(control) or _actions.team_id(issue, config[1]) != _actions.team_id(control, config[1]):
            actions[action_id] = {
                **action, "application_status": "needs_human_review",
                "application_note": "Ticket is no longer in the control ticket's Epic and Team.",
            }
            continue
        expected = state.get("ticket_snapshot", {}).get(ticket_key)
        current = _actions.planner_ticket_snapshot([issue], config[1]).get(ticket_key)
        if not isinstance(expected, dict) or current != expected:
            actions[action_id] = {
                **action, "application_status": "blocked",
                "application_note": "Ticket changed since the approved plan; refresh the plan before closure.",
            }
            continue
        close_reason = action.get("close_reason")
        proof = None
        try:
            if close_reason == "already_done":
                if action.get("resolution", "Done") != "Done":
                    raise ValueError("Already-done closure requires a Done resolution")
                proof = _actions._verified_merged_pr(control, state, ticket_key)
            elif close_reason == "duplicate":
                if action.get("resolution", "Duplicate") != "Duplicate":
                    raise ValueError("Duplicate closure requires a Duplicate resolution")
                duplicate_key = str(action.get("duplicate_of") or "")
                duplicate_planned = next((
                    item for item in state["plan"].get("tickets", [])
                    if isinstance(item, dict) and item.get("id") == duplicate_key
                ), None)
                duplicate = _actions.get_resolver_issue(duplicate_key, fields=f"parent,{config[1]}")
                if _actions.parent_key(duplicate) != _actions.parent_key(control):
                    raise ValueError("Duplicate target is outside the control ticket's Epic")
                if not _actions._has_duplicate_link(issue, duplicate_key) and action.get("approved_plan") is not True:
                    actions[action_id] = {
                        **action, "application_track": "planner", "application_status": "needs_planner",
                        "application_note": "Jira has no verified duplicate link to the proposed target; route this closure through the Planner track.",
                    }
                    continue
                affected_dependents = [
                    item for item in state["plan"].get("tickets", [])
                    if isinstance(item, dict) and item.get("id") != ticket_key
                    and ticket_key in (item.get("dependencies") or [])
                ]
                if affected_dependents and (
                    duplicate_planned is None
                    or _actions.team_id(duplicate, config[1]) != _actions.team_id(control, config[1])
                ):
                    actions[action_id] = {
                        **action, "application_track": "planner", "application_status": "needs_planner",
                        "application_note": (
                            "Dependency transfer requires the duplicate target to be an in-plan ticket "
                            "in the control ticket's Team; route this closure through the Planner track."
                        ),
                    }
                    continue
                duplicate_dependents[action_id] = affected_dependents
                proof = {"duplicate_of": duplicate_key}
            elif close_reason == "obsolete" and action.get("approved_plan") is True:
                if action.get("resolution", "Done") != "Done":
                    raise ValueError("Approved obsolete closure requires a Done resolution")
                proof = {"approved_plan": True}
            else:
                raise ValueError("Obsolete closures require an approved Planner revision")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            actions[action_id] = {
                **action,
                "application_track": "planner" if "Planner revision" in str(error) else action.get("application_track", "direct"),
                "application_status": "needs_planner" if "Planner revision" in str(error) else "blocked",
                "application_note": str(error)[:500],
            }
            continue
        live[action_id] = (issue, planned, proof)
        ready.append(action_id)

    if not ready:
        return actions, None

    # Resolve every close transition before transferring duplicate dependencies.
    # Jira writes are not transactional, so a missing transition must not leave
    # the plan partially rewired while the duplicate remains open.
    allowed_statuses = _actions._configured_closed_statuses()
    transition_targets = {}
    closable = []
    for action_id in ready:
        action = actions[action_id]
        issue, _planned, _proof = live[action_id]
        ticket_key = str(action["ticket"])
        desired_resolution = str(action.get("resolution") or os.environ.get(
            "COORDINATOR_DUPLICATE_RESOLUTION" if action.get("close_reason") == "duplicate"
            else "COORDINATOR_DONE_RESOLUTION",
            "Duplicate" if action.get("close_reason") == "duplicate" else "Done",
        ))
        current_status = _actions.status_name(issue).strip().casefold()
        current_resolution = _actions.value(issue, "resolution") or {}
        current_resolution = str(current_resolution.get("name") or "") if isinstance(current_resolution, dict) else str(current_resolution)
        if current_status not in allowed_statuses or current_resolution.casefold() != desired_resolution.casefold():
            transitions_result = _actions.jira_call("jira_get_transitions", {"issue_key": ticket_key})
            transitions = transitions_result.get("transitions") if isinstance(transitions_result, dict) else None
            if transitions is None and isinstance(transitions_result, dict) and isinstance(transitions_result.get("data"), dict):
                transitions = transitions_result["data"].get("transitions")
            target = next((
                item for item in transitions or [] if isinstance(item, dict)
                and isinstance(item.get("to"), dict)
                and str(item["to"].get("name") or "").strip().casefold() in allowed_statuses
            ), None)
            if target is None or not str(target.get("id") or "").isdigit():
                actions[action_id] = {
                    **action, "application_status": "blocked",
                    "application_note": f"Jira has no available transition from {ticket_key} to a configured closed status.",
                }
                continue
            available = ((target.get("fields") or {}).get("resolution") or {}).get("allowedValues") or []
            if available and not any(
                isinstance(item, dict) and str(item.get("name") or "").casefold() == desired_resolution.casefold()
                for item in available
            ):
                actions[action_id] = {
                    **action, "application_status": "blocked",
                    "application_note": f"Jira does not allow resolution {desired_resolution} for {ticket_key}.",
                }
                continue
            transition_targets[action_id] = str(target["id"])
        else:
            transition_targets[action_id] = None
        closable.append(action_id)
    ready = closable
    if not ready:
        note = next((item.get("application_note") for item in actions.values()
                     if isinstance(item, dict) and item.get("application_status") == "blocked"), None)
        return actions, note

    transfer_actions = {}
    transfer_owner = {}
    for action_id in ready:
        action = actions[action_id]
        if action.get("close_reason") != "duplicate":
            continue
        duplicate_key = str(action.get("duplicate_of") or "")
        ticket_key = str(action.get("ticket") or "")
        transfer_dependent_keys = _actions._duplicate_transfer_dependents(
            ticket_key, duplicate_key, duplicate_dependents.get(action_id, []),
        )
        if transfer_dependent_keys is None:
            actions[action_id] = {
                **action, "application_track": "planner", "application_status": "needs_planner",
                "application_note": "Transferring this dependency would make the duplicate depend on itself.",
            }
            continue
        for dependent_key in transfer_dependent_keys:
            suffix = re.sub(r"[^A-Za-z0-9-]", "-", action_id)
            remove_id = f"A-DUP-{suffix}-{dependent_key}-REMOVE"
            add_id = f"A-DUP-{suffix}-{dependent_key}-ADD"
            common = {
                "status": "accepted", "application_track": "direct",
                "decision_comment_id": action.get("decision_comment_id"),
                "decision_author": action.get("decision_author") or action.get("accepted_by"),
                "accepted_by": action.get("accepted_by") or action.get("decision_author"),
                "citations": action.get("citations", []),
            }
            transfer_actions[remove_id] = {
                **common, "type": "remove_dependency", "ticket": dependent_key, "blocker": ticket_key,
            }
            transfer_actions[add_id] = {
                **common, "type": "add_dependency", "ticket": dependent_key, "blocker": duplicate_key,
            }
            transfer_owner[remove_id] = action_id
            transfer_owner[add_id] = action_id
    if transfer_actions:
        transferred, transfer_warning = _actions.apply_direct_resolver_dependencies(
            control, run, transfer_actions, list(transfer_actions), config,
        )
        failed_transfers = [
            action_id for action_id, item in transferred.items()
            if item.get("application_status") != "applied"
        ]
        for transfer_id in failed_transfers:
            close_id = transfer_owner[transfer_id]
            actions[close_id] = {
                **actions[close_id], "application_track": "planner", "application_status": "needs_planner",
                "application_note": (
                    transferred[transfer_id].get("application_note")
                    or transfer_warning or "Dependency transfer to the duplicate needs a Planner revision."
                ),
            }
            if close_id in ready:
                ready.remove(close_id)
        for action_id in list(ready):
            if actions[action_id].get("close_reason") == "duplicate" and actions[action_id].get("application_track") != "direct":
                ready.remove(action_id)
        if not ready:
            return actions, transfer_warning
        saved = read_state(control_key, _actions.parent_key(control))
        if saved is None or saved["data"].get("status") != "published":
            return actions, "The Planner state is unavailable after transferring duplicate dependencies."
        state = saved["data"]
        previous_plan_digest = _actions.stored_coordinator_plan_digest(state)
        for action_id in list(ready):
            issue = _actions.get_resolver_issue(
                str(actions[action_id].get("ticket")),
                fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,resolution,comment,{config[1]}",
                comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
            )
            expected = state.get("ticket_snapshot", {}).get(_actions.key_of(issue))
            current = _actions.planner_ticket_snapshot([issue], config[1]).get(_actions.key_of(issue))
            if not isinstance(expected, dict) or current != expected:
                actions[action_id] = {
                    **actions[action_id], "application_status": "blocked",
                    "application_note": "Ticket changed during duplicate dependency transfer; refresh the plan before closure.",
                }
                ready.remove(action_id)
            else:
                live[action_id] = (issue, next((
                    item for item in state["plan"].get("tickets", [])
                    if isinstance(item, dict) and item.get("id") == _actions.key_of(issue)
                ), {}), live[action_id][2])
        if not ready:
            return actions, transfer_warning

    ready = [action_id for action_id in ready if actions[action_id].get("application_track") == "direct"]
    if not ready:
        return actions, None

    for action_id in ready:
        if transition_targets[action_id] is None:
            continue
        action = actions[action_id]
        ticket_key = str(action["ticket"])
        desired_resolution = str(action.get("resolution") or os.environ.get(
            "COORDINATOR_DUPLICATE_RESOLUTION" if action.get("close_reason") == "duplicate"
            else "COORDINATOR_DONE_RESOLUTION",
            "Duplicate" if action.get("close_reason") == "duplicate" else "Done",
        ))
        transition = _actions.call_write("jira_transition_issue", {
            "issue_key": ticket_key, "transition_id": transition_targets[action_id],
            "fields": {"resolution": {"name": desired_resolution}},
        })
        if transition.get("success") is False or transition.get("isError"):
            raise RuntimeError(f"Jira rejected the closure transition for {ticket_key}")

    for action_id in ready:
        action = actions[action_id]
        issue, planned, proof = live[action_id]
        ticket_key = str(action["ticket"])
        desired_resolution = str(action.get("resolution") or os.environ.get(
            "COORDINATOR_DUPLICATE_RESOLUTION" if action.get("close_reason") == "duplicate"
            else "COORDINATOR_DONE_RESOLUTION",
            "Duplicate" if action.get("close_reason") == "duplicate" else "Done",
        ))
        entry_ref = f"plan-v{state['plan_version']}/closed-{ticket_key}-{action_id}"
        description = str(_actions.value(issue, "description") or "")
        already_recorded = entry_ref in description

        citation_text = "\n".join(
            f"- {item.get('ticket')} comment {item.get('comment_id')}: {item.get('quote')}"
            for item in action.get("citations", []) if isinstance(item, dict) and item.get("type") == "comment"
        ) or "No source comment citation was retained."
        proof_text = (
            f"Merged PR: {proof['url']}" if isinstance(proof, dict) and proof.get("url")
            else f"Duplicate of: {proof['duplicate_of']}" if isinstance(proof, dict) and proof.get("duplicate_of")
            else ""
        )
        marker = f"Coordinator closure: {entry_ref}"
        already_commented = any(
            marker in _actions.comment_body(item)
            for item in _actions.resolve_issue_comments(issue)
        )
        if not already_commented:
            _actions.call_write("jira_add_comment", {
                "issue_key": ticket_key,
                "comment": (
                    f"COORDINATOR: Coordinator update - Ticket closed\n\n"
                    f"Reason: {action.get('close_reason')}\n{proof_text}\n"
                    f"Source citations:\n{citation_text}\n{marker}"
                ),
            })
        entry = {
            "plan_version": state["plan_version"], "type": "closed", "subject": ticket_key,
            "comment_id": str(action.get("decision_comment_id") or next((
                item.get("comment_id") for item in action.get("citations", [])
                if isinstance(item, dict) and item.get("type") == "comment"
            ), "1")),
            "author": str(action.get("decision_author") or action.get("accepted_by") or "human reviewer")[:200],
            "decision": f"Closed as {desired_resolution} ({action.get('close_reason')}).",
            "impact": "The ticket is complete and excluded from active execution readiness.",
            "ref": entry_ref,
        }
        additional_entries = action.get("additional_coordinator_entries")
        if not isinstance(additional_entries, list):
            additional_entries = []
        footer_entries = [entry, *[item for item in additional_entries if isinstance(item, dict)]]
        target_description = _actions.append_coordinator_updates(
            description, footer_entries, plan_version=state["plan_version"],
        )
        if target_description != description:
            _actions.call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps({"description": target_description})})
        verified = _actions.get_resolver_issue(
            ticket_key, fields=f"description,status,resolution,comment,{config[1]}",
            comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
        )
        resolution = _actions.value(verified, "resolution") or {}
        resolution_name = str(resolution.get("name") or "") if isinstance(resolution, dict) else str(resolution)
        if _actions.status_name(verified).strip().casefold() not in allowed_statuses:
            raise RuntimeError(f"Jira did not verify the closed status for {ticket_key}")
        if resolution_name.casefold() != desired_resolution.casefold():
            raise RuntimeError(f"Jira did not verify resolution {desired_resolution} for {ticket_key}")
        verified_description = str(_actions.value(verified, "description") or "")
        if any(str(item.get("ref") or "") not in verified_description for item in footer_entries):
            raise RuntimeError(f"Coordinator closure footer was not verified for {ticket_key}")
        if not any(marker in _actions.comment_body(item) for item in _actions.resolve_issue_comments(verified)):
            raise RuntimeError(f"Coordinator closure comment was not verified for {ticket_key}")

    revision = state.get("minor_revision", 0) + 1
    updated = json.loads(json.dumps(state))
    updated["minor_revision"] = revision
    updated["change_log"] = [*(state.get("change_log") or []), *({
        "minor_revision": revision, "action_id": action_id,
        "type": "close", "ticket": actions[action_id].get("ticket"),
        "close_reason": actions[action_id].get("close_reason"),
        "decision_comment_id": actions[action_id].get("decision_comment_id"),
    } for action_id in ready)][-50:]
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
            raise RuntimeError("Jira did not confirm the closure plan revision receipt")
    store_state(control_key, updated)
    for action_id in ready:
        actions[action_id] = {
            **actions[action_id], "application_status": "applied",
            "application_revision": f"{state['plan_version']}.{revision}",
        }
    return actions, None




def reopen_command(request: dict, config: tuple[str, str, str]) -> dict:
    """Reopen only a ticket carrying a Coordinator-managed closure footer."""
    control_key = str(request.get("control_key") or "")
    control = _actions.checked_resolver_control(control_key, config)
    context = request.get("coordinator_reopen")
    if not isinstance(context, dict):
        raise ValueError("reopen-command requires the verified Rehor command context")
    request_id = str(context.get("request_comment_id") or "")
    command = context.get("command")
    if (
        context.get("control_key") != control_key or context.get("parent_key") != _actions.parent_key(control)
        or not re.fullmatch(r"[1-9][0-9]*", request_id)
        or not isinstance(context.get("author_id"), str) or not context["author_id"].strip()
        or str(context.get("author_type") or "").casefold() in {"app", "bot", "addon"}
        or not isinstance(command, dict)
    ):
        raise ValueError("Reopen command context is incomplete or not from a human control-ticket comment")
    _recent_control, source_comment = _actions.verified_human_control_comment(
        control_key, request_id, context["author_id"], str(context.get("author_type") or ""),
    )
    ticket_key = str(command.get("ticket_key") or "")
    if not _actions.ISSUE_KEY_RE.fullmatch(ticket_key):
        raise ValueError("Reopen command needs a valid Jira ticket key")
    parsed = re.fullmatch(
        r"/coord[ \t]+reopen[ \t]+([A-Z][A-Z0-9_]*-[1-9][0-9]*)",
        _actions.coordinator_request_line(_actions.comment_body(source_comment)), re.IGNORECASE,
    )
    if not parsed or parsed[1].upper() != ticket_key:
        raise ValueError("Reopen request does not match the human Jira command")
    child = _actions.get_resolver_issue(
        ticket_key,
        fields=f"summary,parent,description,status,labels,resolution,comment,{config[1]}",
        comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
    )
    if (
        _actions.parent_key(child) != _actions.parent_key(control) or _actions.is_control_ticket(child, config[0])
        or _actions.team_id(child, config[1]) != _actions.team_id(control, config[1])
    ):
        raise ValueError("Reopen target must remain a direct child in the control ticket's Team")
    description = str(_actions.value(child, "description") or "")
    closure_ref = re.compile(rf"\[ref: plan-v[1-9][0-9]*/closed-{re.escape(ticket_key)}-[A-Za-z0-9_.:-]+\]")
    closure_comment = next((
        comment for comment in _actions.resolve_issue_comments(child)
        if re.search(
            rf"(?m)^Coordinator closure: (plan-v([1-9][0-9]*)/closed-{re.escape(ticket_key)}-[A-Za-z0-9_.:-]+)$",
            _actions.comment_body(comment),
        )
    ), None)
    compacted_closure = False
    if closure_comment:
        comment_match = re.search(
            rf"(?m)^Coordinator closure: plan-v([1-9][0-9]*)/closed-{re.escape(ticket_key)}-[A-Za-z0-9_.:-]+$",
            _actions.comment_body(closure_comment),
        )
        comment_version = int(comment_match[1]) if comment_match else 0
        summary_refs = re.search(
            r"(?m)^\[Summary through \d{4}-\d{2}-\d{2}, plans v([1-9][0-9]*)–v([1-9][0-9]*)\] \[refs: ([^\]]+)\]$",
            description,
        )
        if summary_refs and int(summary_refs[1]) <= comment_version <= int(summary_refs[2]):
            compacted_closure = any(
                (version_range := re.fullmatch(r"plan-v([1-9][0-9]*)…plan-v([1-9][0-9]*)", ref.strip()))
                and int(version_range[1]) <= comment_version <= int(version_range[2])
                for ref in summary_refs[3].split(",")
            )
    if not closure_ref.search(description) and not compacted_closure:
        raise ValueError(f"{ticket_key} has no verified Coordinator closure footer")

    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from planner_task_document_state import read_state, store_state

    saved = read_state(control_key, _actions.parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        raise ValueError("The approved Planner state is unavailable; cannot audit a reopen")
    state = saved["data"]
    existing_ref = f"plan-v{state['plan_version']}/reopen-{ticket_key}-{request_id}"
    closed_statuses = _actions._configured_closed_statuses()
    reopen_statuses = {
        item.strip().casefold() for item in os.environ.get(
            "COORDINATOR_REOPEN_STATUSES", "To Do,Open,Reopened",
        ).split(",") if item.strip()
    }
    if not reopen_statuses:
        raise ValueError("COORDINATOR_REOPEN_STATUSES must name at least one reopen status")
    current_status = _actions.status_name(child).strip().casefold()
    if current_status in closed_statuses or _actions.value(child, "resolution"):
        transitions_result = _actions.jira_call("jira_get_transitions", {"issue_key": ticket_key})
        transitions = transitions_result.get("transitions") if isinstance(transitions_result, dict) else None
        if transitions is None and isinstance(transitions_result, dict) and isinstance(transitions_result.get("data"), dict):
            transitions = transitions_result["data"].get("transitions")
        target = next((
            item for item in transitions or [] if isinstance(item, dict)
            and isinstance(item.get("to"), dict)
            and str(item["to"].get("name") or "").strip().casefold() in reopen_statuses
        ), None)
        if target is None or not str(target.get("id") or "").isdigit():
            raise ValueError(f"Jira has no available transition to a configured reopen status for {ticket_key}")
        _actions.call_write("jira_transition_issue", {
            "issue_key": ticket_key, "transition_id": str(target["id"]),
            "fields": {"resolution": None},
        })

    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    entry = {
        "plan_version": state["plan_version"], "type": "reopened", "subject": ticket_key,
        "timestamp": timestamp, "comment_id": request_id,
        "author": str(context.get("author_name") or context["author_id"])[:200],
        "decision": "The approved Coordinator closure was reopened by human request.",
        "impact": "Return the ticket to active planning and implementation readiness.",
        "ref": existing_ref,
    }
    already_recorded = existing_ref in description
    reopen_marker = f"Coordinator reopen command: {request_id}"
    already_commented = any(
        reopen_marker in _actions.comment_body(item)
        for item in _actions.resolve_issue_comments(child)
    )
    if not already_recorded:
        target_description = _actions.append_coordinator_updates(description, [entry], plan_version=state["plan_version"])
        if target_description != description:
            _actions.call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps({"description": target_description})})
    if not already_commented:
        _actions.call_write("jira_add_comment", {
            "issue_key": ticket_key,
            "comment": (
                "COORDINATOR: Coordinator update - Ticket reopened\n\n"
                f"Reopened by {entry['author']}.\n{reopen_marker}"
            ),
        })
    verified = _actions.get_resolver_issue(
        ticket_key, fields=f"description,status,resolution,comment,{config[1]}",
        comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
    )
    if _actions.status_name(verified).strip().casefold() in closed_statuses:
        raise RuntimeError(f"Jira did not verify the reopen status for {ticket_key}")
    if _actions.value(verified, "resolution"):
        raise RuntimeError(f"Jira did not clear the resolution for reopened ticket {ticket_key}")
    if existing_ref not in str(_actions.value(verified, "description") or ""):
        raise RuntimeError(f"Coordinator reopen footer was not verified for {ticket_key}")
    if not any(reopen_marker in _actions.comment_body(item) for item in _actions.resolve_issue_comments(verified)):
        raise RuntimeError(f"Coordinator reopen comment was not verified for {ticket_key}")

    already_in_plan_log = any(
        isinstance(item, dict) and item.get("type") == "reopen"
        and item.get("request_comment_id") == request_id for item in state.get("change_log", [])
    )
    revision = state.get("minor_revision", 0) if already_in_plan_log else state.get("minor_revision", 0) + 1
    if not already_in_plan_log:
        updated = json.loads(json.dumps(state))
        updated["minor_revision"] = revision
        updated["change_log"] = [*(state.get("change_log") or []), {
            "minor_revision": revision, "type": "reopen", "ticket": ticket_key,
            "request_comment_id": request_id,
        }][-50:]
        store_state(control_key, updated)
    receipt_marker = f"Coordinator reopen command: {request_id}"
    existing_receipt = _actions.get_resolver_issue(
        control_key, fields="comment", comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
    )
    prior_receipt = next((
        item for item in _actions.resolve_issue_comments(existing_receipt)
        if receipt_marker in _actions.comment_body(item)
        and "Ticket reopen verified" in _actions.comment_body(item)
        and _actions.is_bot_authored(item)
    ), None)
    if prior_receipt:
        receipt_id = str(prior_receipt.get("id") or "")
    else:
        receipt = _actions.call_write("jira_add_comment", {
            "issue_key": control_key,
            "comment": (
                "COORDINATOR: Coordinator update - Ticket reopen verified\n\n"
                f"Ticket: {ticket_key}\nPlan revision: v{state['plan_version']}.{revision}\n"
                f"{receipt_marker}"
            ),
        })
        receipt_id = str(receipt.get("id") or "")
    if not receipt_id.isdigit():
        raise RuntimeError("Jira did not confirm the Coordinator reopen receipt")
    return {
        "status": "reopened", "control_key": control_key, "ticket_key": ticket_key,
        "request_comment_id": request_id, "receipt_comment_id": receipt_id,
        "application_revision": f"{state['plan_version']}.{revision}",
    }
