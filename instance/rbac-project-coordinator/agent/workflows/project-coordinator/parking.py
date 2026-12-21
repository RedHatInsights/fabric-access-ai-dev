"""Bot Memory records for explicitly parked Coordinator work."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote, unquote

from planner_memory_tools import resolve_memory_tools

NAME = "coordinator-parking-v1"
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")


def _task_helpers():
    from planner_task_document_state import _memory_task, ensure_task_record

    return _memory_task, ensure_task_record


def _checked_document(result, control_key: str) -> dict:
    if (
        not isinstance(result, dict) or result.get("name") != NAME
        or not isinstance(result.get("data"), dict)
        or result["data"].get("control_key") != control_key
        or not isinstance(result["data"].get("records"), dict)
        or type(result.get("id")) is not int or result["id"] < 1
        or type(result.get("revision")) is not int or result["revision"] < 1
    ):
        raise RuntimeError("Bot Memory returned an invalid Coordinator parking document")
    for key, record in result["data"]["records"].items():
        if (
            not KEY_RE.fullmatch(key) or not isinstance(record, dict)
            or record.get("status") not in {"parked", "unparked"}
            or not isinstance(record.get("reasons"), list)
        ):
            raise RuntimeError("Bot Memory returned an invalid Coordinator parking record")
    return result


def read(control_key: str) -> dict:
    """Return active parking records, or an empty mapping for a new task."""
    if not KEY_RE.fullmatch(control_key):
        raise ValueError("Invalid Coordinator control key for parking lookup")
    memory_call, cleanup = resolve_memory_tools()
    memory_task, _ = _task_helpers()
    try:
        task, documents = memory_task(memory_call, control_key, allow_missing=True)
        if task is None or not any(item.get("name") == NAME for item in documents):
            return {"control_key": control_key, "records": {}}
        result = memory_call("task_document_get", {
            "external_key": control_key, "source_type": "jira", "name": NAME,
        })
        document = _checked_document(result, control_key)
        return document["data"]
    finally:
        cleanup()


def write(control_key: str, parent_key: str, title: str, records: dict) -> dict:
    """Optimistically update one control-scoped document and verify the write."""
    if not KEY_RE.fullmatch(control_key) or not KEY_RE.fullmatch(parent_key):
        raise ValueError("Invalid Jira key for Coordinator parking document")
    if not isinstance(records, dict) or any(
        not KEY_RE.fullmatch(key) or not isinstance(value, dict)
        for key, value in records.items()
    ):
        raise ValueError("Invalid Coordinator parking record set")
    instance_id = os.environ.get("BOT_INSTANCE_ID", "")
    if not instance_id:
        raise RuntimeError("BOT_INSTANCE_ID is required for Coordinator parking records")
    memory_call, cleanup = resolve_memory_tools()
    memory_task, ensure_task_record = _task_helpers()
    try:
        ensure_task_record(control_key, title, parent_key)
        _, documents = memory_task(memory_call, control_key)
        existing_meta = next((item for item in documents if item.get("name") == NAME), None)
        identity = {"external_key": control_key, "source_type": "jira", "name": NAME}
        data = {"control_key": control_key, "records": records}
        args = {**identity, "data": data}
        if existing_meta is None:
            saved = memory_call("task_document_create", args)
        else:
            current = _checked_document(memory_call("task_document_get", identity), control_key)
            saved = memory_call("task_document_update", {
                **args, "expected_id": current["id"], "expected_revision": current["revision"],
            })
        if saved is None:
            saved = memory_call("task_document_get", identity)
        verified = _checked_document(saved, control_key)
        if verified["data"] != data:
            raise RuntimeError("Bot Memory did not confirm the Coordinator parking records")
        return verified["data"]
    finally:
        cleanup()


def record(
    ticket_key: str,
    *,
    reasons: list[dict],
    plan_version: int,
    author: str,
    source_comment_id: str,
    existing: dict | None = None,
) -> dict:
    if not KEY_RE.fullmatch(ticket_key):
        raise ValueError("Invalid ticket key for Coordinator parking record")
    if not isinstance(reasons, list) or not reasons:
        raise ValueError("A parked ticket needs at least one recorded reason")
    if (existing and existing.get("status") == "parked" and existing.get("reasons") == reasons
            and existing.get("plan_version") == plan_version
            and existing.get("source_comment_id") == source_comment_id):
        return existing
    return {
        "status": "parked",
        "reasons": reasons,
        "plan_version": plan_version,
        "parked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "author": author,
        "source_comment_id": source_comment_id,
    }


def close_record(existing: dict, *, author: str, source_comment_id: str) -> dict:
    return {
        **existing,
        "status": "unparked",
        "unparked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "unparked_by": author,
        "unparked_comment_id": source_comment_id,
    }


def footer_reasons(description: str) -> list[dict]:
    """Recover structured park reasons from the Jira description fallback line."""
    lines = description.splitlines()
    start = next((index for index, line in enumerate(lines) if line.strip() == "---- coordinator-updates:start ----"), None)
    end = next((index for index, line in enumerate(lines) if line.strip() == "---- coordinator-updates:end ----"), None)
    if start is not None and end is not None and start < end:
        lines = lines[start + 1:end]

    def parse_machine(machine: str) -> list[dict]:
        payload = machine.removeprefix("[park-reasons] ")
        reasons = []
        for component in payload.split("; "):
            name, sep, data = component.partition("=")
            if not sep:
                continue
            if name == "question":
                ids = sorted({item for item in data.split(",") if re.fullmatch(r"Q-[1-9][0-9]*", item)})
                if ids:
                    reasons.append({"type": "question", "question_ids": ids})
            elif name == "external_dependency":
                for item in data.split(","):
                    match = re.fullmatch(r"([A-Z][A-Z0-9_]*-[1-9][0-9]*)\(([^()|]*)\|(epic|outside)\)", item)
                    if match:
                        reasons.append({
                            "type": "external_dependency", "blocker_key": match[1],
                            "status": match[2], "in_epic": match[3] == "epic",
                        })
            elif name == "dependent_of":
                keys = sorted({item for item in data.split(",") if KEY_RE.fullmatch(item)})
                if keys:
                    reasons.append({"type": "dependent_of", "ticket_ids": keys})
            elif name == "no_implementation_agent":
                repository, sep, team = data.partition("|")
                if sep:
                    reasons.append({"type": name, "repository": repository, "team": team})
            elif name == "manual":
                match = re.fullmatch(
                    r"comment:([1-9][0-9]*) by ([^ ]+) reason:([A-Za-z0-9%._~-]+)", data,
                )
                if match:
                    reasons.append({
                        "type": "manual", "text": unquote(match[3]),
                        "author": unquote(match[2]), "source_comment_id": match[1],
                    })
                    continue
                # Keep existing tickets recoverable after upgrade from the
                # original footer format, which had no copy of the reason.
                legacy = re.fullmatch(r"comment:([1-9][0-9]*) by (.+)", data)
                if legacy:
                    reasons.append({
                        "type": "manual", "text": "Manual parking request",
                        "author": legacy[2], "source_comment_id": legacy[1],
                    })
        return reasons

    header = re.compile(r"^\[[^]]+\] Plan v[1-9][0-9]* · ([a-z_]+) · ")
    for index, line in enumerate(lines):
        match = header.match(line.strip())
        if not match or match[1] not in {"parked", "unparked"}:
            continue
        if match[1] == "unparked":
            return []
        end_index = next((
            offset for offset in range(index + 1, len(lines))
            if header.match(lines[offset].strip())
        ), len(lines))
        machine = next((
            item.strip() for item in lines[index + 1:end_index]
            if item.strip().startswith("[park-reasons] ")
        ), "")
        if machine:
            return parse_machine(machine)
        return []

    parking_section = False
    for line in lines:
        if line.strip() == "Parking in force:":
            parking_section = True
            continue
        if line.strip() in {"Decisions in force:", "Scope changes:"} or line.strip().startswith("Superseded:"):
            parking_section = False
        match = re.fullmatch(r"- [A-Z][A-Z0-9_]*-[1-9][0-9]*: (\[park-reasons\].+)", line.strip())
        if parking_section and match:
            return parse_machine(match[1])
    # Compatibility with old descriptions that stored the machine line outside
    # the managed block.
    machine = next((line.strip() for line in lines if line.strip().startswith("[park-reasons] ")), "")
    return parse_machine(machine) if machine else []


__all__ = ["NAME", "close_record", "footer_reasons", "read", "record", "write"]


import parking as parking_state  # self-reference so moved approve helpers keep their calls verbatim
import sys
from pathlib import Path


def _parking_machine_line(reasons: list[dict]) -> str:
    by_type: dict[str, list[str]] = {}
    for reason in reasons:
        kind = reason.get("type")
        if kind == "question":
            by_type.setdefault(kind, []).extend(reason.get("question_ids", []))
        elif kind == "external_dependency":
            in_epic = "epic" if reason.get("in_epic") else "outside"
            by_type.setdefault(kind, []).append(
                f"{reason.get('blocker_key')}({reason.get('status')}|{in_epic})"
            )
        elif kind == "dependent_of":
            by_type.setdefault(kind, []).extend(reason.get("ticket_ids", []))
        elif kind == "no_implementation_agent":
            by_type.setdefault(kind, []).append(f"{reason.get('repository')}|{reason.get('team')}")
        elif kind == "manual":
            author = quote(str(reason.get("author") or "unknown")[:200], safe="")
            text = quote(str(reason.get("text") or "Manual parking request")[:500], safe="")
            by_type.setdefault(kind, []).append(
                f"comment:{reason.get('source_comment_id')} by {author} reason:{text}"
            )
    order = ("question", "external_dependency", "no_implementation_agent", "dependent_of", "manual")
    payload = "; ".join(
        f"{kind}={','.join(sorted(set(by_type[kind])))}" for kind in order if by_type.get(kind)
    )
    return "[park-reasons] " + payload


def park_approved_tickets(control: dict, children: list[dict], planner_plan: dict,
                          approval_comment: dict, config: tuple[str, str, str],
                          coordinator_entries_by_ticket: dict[str, list[dict]] | None = None) -> list[str]:
    """Write parked labels and combined description evidence, then verify Bot Memory."""
    # Lazy import: actions.py imports parking.py at module level, so importing
    # actions here breaks the cycle when parking is imported first.
    import actions as _actions

    parking_entries = planner_plan.get("parking", [])
    if not parking_entries:
        return []
    plan_version = int(planner_plan.get("plan_version") or 1)
    control_key = _actions.key_of(control)
    children_by_key = {_actions.key_of(child): child for child in children}
    existing_data = parking_state.read(control_key)
    records = dict(existing_data.get("records") or {})
    author = _actions._comment_author_name(approval_comment)
    approval_id = str(approval_comment.get("id") or "")
    parked = []
    for entry in parking_entries:
        ticket_key = str(entry.get("ticket_id") or "")
        if not _actions.ISSUE_KEY_RE.fullmatch(ticket_key):
            # Parked P-N proposals remain in the plan and are not created.
            continue
        child = children_by_key.get(ticket_key)
        if child is None:
            raise ValueError(f"Parked ticket {ticket_key} is no longer in the approved Epic scope")
        child = _actions.get_resolver_issue(
            ticket_key,
            fields=f"summary,parent,description,status,labels,priority,issuetype,issuelinks,assignee,{config[1]}",
        )
        if (
            _actions.parent_key(child) != _actions.parent_key(control) or ticket_key == _actions.key_of(control)
            or _actions.is_control_ticket(child, config[0])
            or _actions.team_id(control, config[1]) != _actions.team_id(child, config[1])
        ):
            raise ValueError(f"Parked ticket {ticket_key} changed its parent, Team, or control scope")
        reasons = entry.get("reasons")
        if not isinstance(reasons, list) or not reasons:
            raise ValueError(f"Parked ticket {ticket_key} has no validated reason")
        record = parking_state.record(
            ticket_key, reasons=reasons, plan_version=plan_version, author=author,
            source_comment_id=approval_id, existing=records.get(ticket_key),
        )
        description = str(_actions.value(child, "description") or "")
        marker = f"plan-v{plan_version}/park-{ticket_key}"
        update_entry = {
            "plan_version": plan_version, "type": "parked", "subject": ticket_key,
            "comment_id": approval_id, "author": author,
            "decision": "Parked: " + _actions._parking_reason_text(reasons),
            "impact": "Excluded from implementation readiness and handoff until every reason is resolved.",
            "machine": _parking_machine_line(reasons), "ref": marker,
        }
        ticket_entries = coordinator_entries_by_ticket.setdefault(ticket_key, []) \
            if coordinator_entries_by_ticket is not None else []
        if not any(item.get("ref") == marker for item in ticket_entries if isinstance(item, dict)):
            ticket_entries.append(update_entry)
        combined_entries = ticket_entries or [update_entry]
        updated_description = _actions.append_coordinator_updates(
            description, combined_entries, plan_version=plan_version,
        )
        old_labels = set(_actions.labels(child))
        updated_labels = sorted(old_labels | {_actions.UNCLARIFIED_LABEL})
        fields = {}
        if set(updated_labels) != old_labels:
            fields["labels"] = updated_labels
        if updated_description != description:
            fields["description"] = updated_description
        if fields:
            _actions.call_write("jira_update_issue", {"issue_key": ticket_key, "fields": json.dumps(fields)})
        verified = _actions.get_resolver_issue(
            ticket_key, fields=f"summary,parent,description,status,labels,{config[1]}",
        )
        if _actions.UNCLARIFIED_LABEL not in _actions.labels(verified):
            raise RuntimeError(f"Parked label was not verified for {ticket_key}")
        verified_description = str(_actions.value(verified, "description") or "")
        if any(str(item.get("ref") or "") not in verified_description for item in combined_entries):
            raise RuntimeError(f"Coordinator approval entries were not verified for {ticket_key}")
        if marker not in verified_description or _parking_machine_line(reasons) not in verified_description:
            raise RuntimeError(f"Coordinator parking evidence was not verified for {ticket_key}")
        records[ticket_key] = record
        parked.append(ticket_key)
    if parked:
        parking_state.write(
            control_key, _actions.parent_key(control), str(_actions.value(control, "summary") or control_key), records,
        )
    return sorted(parked)


def parking_command(request: dict, config: tuple[str, str, str]) -> dict:
    """Apply a human /coord park or /coord unpark command from Rehor context."""
    # Lazy import: see park_approved_tickets for the import-cycle rationale.
    import actions as _actions

    control_key = str(request.get("control_key") or "")
    control = _actions.checked_resolver_control(control_key, config)
    context = request.get("parking_command")
    if not isinstance(context, dict):
        raise ValueError("parking-command requires the verified Rehor command context")
    request_id = str(context.get("request_comment_id") or "")
    command = context.get("command")
    if (
        context.get("control_key") != control_key or context.get("parent_key") != _actions.parent_key(control)
        or not re.fullmatch(r"[1-9][0-9]*", request_id)
        or not isinstance(context.get("author_id"), str) or not context["author_id"].strip()
        or str(context.get("author_type") or "").casefold() in {"app", "bot", "addon"}
        or not isinstance(command, dict) or command.get("kind") not in {"park", "unpark"}
    ):
        raise ValueError("Parking command context is incomplete or not from a human control-ticket comment")
    _recent_control, source_comment = _actions.verified_human_control_comment(
        control_key, request_id, context["author_id"], str(context.get("author_type") or ""),
    )
    command_line = _actions.coordinator_request_line(_actions.comment_body(source_comment))
    ticket_key = str(command.get("ticket_key") or "")
    if not _actions.ISSUE_KEY_RE.fullmatch(ticket_key):
        raise ValueError("Parking command needs a valid Jira ticket key")
    reason_text = str(command.get("reason") or "").strip()
    if command.get("kind") == "park":
        parsed = re.fullmatch(
            r"/coord[ \t]+park[ \t]+([A-Z][A-Z0-9_]*-[1-9][0-9]*)(?:[ \t]+(.{1,500}))?",
            command_line, re.IGNORECASE,
        )
        parsed_reason = (parsed[2].strip() if parsed and parsed[2] else "Manual parking requested.")
        if not parsed or parsed[1].upper() != ticket_key or parsed_reason != reason_text:
            raise ValueError("Parking request does not match the human Jira command")
    else:
        parsed = re.fullmatch(
            r"/coord[ \t]+unpark[ \t]+([A-Z][A-Z0-9_]*-[1-9][0-9]*)",
            command_line, re.IGNORECASE,
        )
        if not parsed or parsed[1].upper() != ticket_key:
            raise ValueError("Unpark request does not match the human Jira command")
    if command["kind"] == "park" and (not reason_text or len(reason_text) > 500):
        raise ValueError("/coord park needs a reason of at most 500 characters")
    child = _actions.get_resolver_issue(ticket_key, fields=f"parent,labels,status,{config[1]}")
    if (
        _actions.parent_key(child) != _actions.parent_key(control) or _actions.is_control_ticket(child, config[0])
        or _actions.team_id(child, config[1]) != _actions.team_id(control, config[1])
    ):
        raise ValueError(f"{ticket_key} is outside this Coordinator control ticket's child and Team scope")

    planner_dir = Path(__file__).resolve().parents[1] / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    from planner_task_document_state import read_state

    saved = read_state(control_key, _actions.parent_key(control))
    if saved is None or saved["data"].get("status") != "published":
        raise ValueError("A published plan is required before parking or unparking a ticket")
    state = saved["data"]
    previously_parked = _actions.plan_parked_ticket_ids(state.get("plan", {}))
    author = str(context.get("author_name") or context["author_id"]).replace("\n", " ")[:200]
    action_id = f"R-{int(request_id)}"
    direct_action = {
        "id": "A-1", "type": command["kind"], "ticket": ticket_key,
        "status": "accepted", "application_track": "direct",
        "decision_comment_id": request_id, "decision_author": author, "accepted_by": author,
        "proposal": reason_text,
    }
    actions, warning = _actions.apply_direct_resolver_parking(
        control, {"plan_version": state["plan_version"],
                  "plan_applied": "dev-bot-coordinator:active" in _actions.labels(control)},
        {action_id: direct_action}, [action_id], config,
    )
    action_result = actions[action_id]
    if warning or action_result.get("application_status") != "applied":
        return {
            "status": "blocked", "control_key": control_key, "ticket_key": ticket_key,
            "request_comment_id": request_id,
            "reason": warning or action_result.get("application_note") or "The parking action was not applied.",
        }

    after_state = _actions._read_coordinator_plan_state(control)
    currently_parked = (
        _actions.plan_parked_ticket_ids(after_state.get("plan", {}))
        if isinstance(after_state, dict) else previously_parked
    )
    handoff_candidates = previously_parked - currently_parked
    if command["kind"] == "unpark" and ticket_key not in currently_parked:
        handoff_candidates.add(ticket_key)
    handoff_result = (
        _actions._handoff_newly_unparked(control, config, handoff_candidates)
        if command["kind"] == "unpark" and "dev-bot-coordinator:active" in _actions.labels(control)
        else {"handed_off": [], "failures": [], "skipped": []}
    )

    receipt = _actions.call_write("jira_add_comment", {
        "issue_key": control_key,
        "comment": (
            f"COORDINATOR: Coordinator update - Ticket {command['kind']}\n\n"
            f"Ticket: {ticket_key}\n"
            + (f"Reason: {reason_text}\n" if command["kind"] == "park" else "")
            + (f"Same-cycle handoff: {', '.join(handoff_result['handed_off']) or 'none'}.\n"
               if command["kind"] == "unpark" else "")
            + f"Requested by {author}.\n\nCoordinator parking command: {request_id}"
        ),
    })
    receipt_id = str(receipt.get("id") or "")
    if not receipt_id.isdigit():
        raise RuntimeError("Jira did not confirm the Coordinator parking command receipt")
    return {
        "status": "applied", "control_key": control_key, "ticket_key": ticket_key,
        "request_comment_id": request_id, "receipt_comment_id": receipt_id,
        "application_revision": action_result.get("application_revision"),
        "handoff_result": handoff_result,
    }
