"""Human approval of direct Epic child Team and repository assignments."""

import json
import re
import sys
from functools import lru_cache
from pathlib import Path

from coordinator_helpers import (
    comment_body, comments, coordinator_request_line, is_assigned, is_bot_authored, is_complete, is_planning_ticket,
    is_coordination_feedback, is_plan_repo_label, key_of, labels, parent_key, planner_focus,
    requires_placement, team_id, value,
)
from coordinator_tables import bounded_table, jira_field_text, table_cell

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "project-planner"))
from planner_memory_tools import resolve_memory_tools  # noqa: E402
from planner_task_document_state import _memory_task, ensure_task_record  # noqa: E402

NAME = "coordinator-placement-v1"
PLAN_ID = re.compile(r"[1-9][0-9]*")
COMMAND = re.compile(r"/coord[ \t]+placement[ \t]+(approve|status|check)", re.IGNORECASE)
ISSUE = r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$"
ASSIGNMENT = {
    "type": "object",
    "required": ["team", "repos"],
    "additionalProperties": False,
    "properties": {
        "team": {"type": "string"},
        "repos": {"type": "array", "uniqueItems": True, "items": {"type": "string"}},
    },
}
SCHEMA = {
    "type": "object",
    "required": ["control", "parent", "request", "command", "accepted", "before", "rows"],
    "additionalProperties": False,
    "properties": {
        "control": {"type": "string", "pattern": ISSUE},
        "parent": {"type": "string", "pattern": ISSUE},
        "request": {"type": "string", "pattern": r"^[1-9][0-9]*$"},
        "command": {"type": ["string", "null"], "pattern": r"^[1-9][0-9]*$"},
        "accepted": {"type": "boolean"},
        "before": {"type": "object", "propertyNames": {"pattern": ISSUE}, "additionalProperties": ASSIGNMENT},
        "rows": {"type": "object", "propertyNames": {"pattern": ISSUE}, "additionalProperties": ASSIGNMENT},
    },
}


@lru_cache(maxsize=1)
def enabled():
    """Read the same profile parameter used by the dispatcher."""
    import yaml

    path = Path(__file__).resolve().parents[2] / "instance.yaml"
    profile = yaml.safe_load(path.read_text(encoding="utf-8"))
    return any(
        item.get("id") == "fabric-project-state" and item.get("with", {}).get("placement_required") is True
        for item in profile["preflights"]
    )


def validate(data, control_key, epic_key):
    from jsonschema import Draft202012Validator

    Draft202012Validator(SCHEMA).validate(data)
    if data["control"] != control_key or data["parent"] != epic_key:
        raise ValueError("Placement document belongs to a different control ticket or Epic")
    if set(data["before"]) != set(data["rows"]) or (data["accepted"] != bool(data["command"])):
        raise ValueError("Placement document has inconsistent scope or approval")
    if data["accepted"] and any(
        not row["team"] or len(row["repos"]) != 1 for row in data["rows"].values()
    ):
        raise ValueError("Accepted placement needs a Team and one repository per ticket")
    return data


def read(control_key, epic_key):
    memory, cleanup = resolve_memory_tools()
    try:
        _, documents = _memory_task(memory, control_key, allow_missing=True)
        if not any(item.get("name") == NAME for item in documents):
            return None
        result = memory("task_document_get", {"external_key": control_key, "name": NAME, "source_type": "jira"})
        validate(result["data"], control_key, epic_key)
        return result
    finally:
        cleanup()


def save(control, data, previous):
    control_key, epic_key = key_of(control), parent_key(control)
    validate(data, control_key, epic_key)
    ensure_task_record(control_key, str(value(control, "summary") or control_key), epic_key)
    memory, cleanup = resolve_memory_tools()
    try:
        args = {"external_key": control_key, "name": NAME, "source_type": "jira", "data": data}
        if previous is None:
            return memory("task_document_create", args)
        return memory("task_document_update", {
            **args, "expected_id": previous["id"], "expected_revision": previous["revision"],
        })
    finally:
        cleanup()


def assignments(children, field):
    return {
        key_of(child): {
            "team": team_id(child, field),
            "repos": sorted({label[5:] for label in labels(child) if is_plan_repo_label(label)}),
        }
        for child in children if is_planning_ticket(child) and requires_placement(child)
    }


def planning_rows(rows, children):
    skipped = {key_of(child) for child in children if not is_planning_ticket(child)}
    return {key: row for key, row in rows.items() if key not in skipped}


def catalog_pairs(catalog, repositories, field, project):
    """Resolve supported repository and Jira Team pairs from the shared catalog."""
    return {
        (str(team["jira_team_id"]), repo["name"]): team["name"]
        for team in (catalog.get("teams") or {}).values()
        if team.get("jira_team_field_id") == field and team.get("jira-project") == project
        for repo in team.get("repositories", [])
        if repo.get("name") in repositories
    }


def can_propose_placement(issue, row):
    issue_labels = [label.casefold() for label in labels(issue)]
    return not is_assigned(value(issue, "assignee")) and not any(
        label.startswith("repo:") for label in issue_labels
    ) and (
        bool(row["team"]) or not any(label.startswith("team:") for label in issue_labels)
    )


def matches_placement_approval(issue, current, original, approved):
    return current == approved or (
        current == original
        and can_propose_placement(issue, current)
        and (not current["team"] or current["team"] == approved["team"])
    )


def proposals(children, before, hints, pairs):
    def mentioned_repositories(issue, field, repositories):
        text = jira_field_text(value(issue, field), include_link_targets=True)
        return {
            repo for repo in repositories
            if re.search(rf"(?<![\w-]){re.escape(repo)}(?![\w-])", text, re.IGNORECASE)
        }

    rows = {}
    for child in children:
        key = key_of(child)
        current = before[key]
        team = current["team"]
        rows[key] = current
        if not can_propose_placement(child, current):
            continue
        candidates = [pair for pair in pairs if not team or pair[0] == team]
        if not candidates:
            continue
        repositories = {repo for _, repo in candidates}
        title_repos = mentioned_repositories(child, "summary", repositories)
        description_repos = mentioned_repositories(child, "description", repositories)
        if team:
            _, repository = min(candidates, key=lambda pair: (
                pair[1] not in title_repos,
                pair[1] not in description_repos,
                pair[1] not in hints,
            ))
            rows[key] = {"team": team, "repos": [repository]}
        else:
            preferred = title_repos or description_repos or hints
            matches = [pair for pair in candidates if not preferred or pair[1] in preferred]
            if len(matches) == 1:
                proposed_team, repository = matches[0]
                rows[key] = {"team": proposed_team, "repos": [repository]}
    return rows


def gaps(rows, pairs):
    valid_teams = {team for team, _ in pairs}
    valid_repos = {repo for _, repo in pairs}
    missing = {}
    for key, row in sorted(rows.items()):
        team, repos = row["team"], row["repos"]
        problems = []
        if team not in valid_teams:
            problems.append("Jira Team is missing or outside the catalog")
        if not repos:
            problems.append("Add one configured short repo:<name> label")
        elif len(repos) > 1:
            problems.append("Multiple short repo labels")
        elif repos[0] not in valid_repos:
            problems.append("Repository is outside the configured catalog")
        if not problems and (team, repos[0]) not in pairs:
            problems.append("Repository is not supported by the selected Team")
        if problems:
            missing[key] = ", ".join(problems)
    return missing


def verified_rows(rows, pairs):
    missing = gaps(rows, pairs)
    return {key: row for key, row in rows.items() if key not in missing}


def can_continue(children, rows, verified):
    return not rows or bool(verified) or any(
        is_planning_ticket(child) and not requires_placement(child) for child in children
    )


def receipt_line(item):
    lines = comment_body(item).strip().splitlines()
    return lines[-1].strip() if lines and is_bot_authored(item) else ""


def receipt(control, marker):
    return next((
        item for item in comments(control)
        if receipt_line(item) == f"Coordinator action: {marker}"
    ), None)


def latest_command(items, proposal):
    if proposal is None:
        return None
    return next((
        item for item in reversed(items[items.index(proposal) + 1:])
        if PLAN_ID.fullmatch(str(item.get("id") or ""))
        and is_coordination_feedback(item)
        and COMMAND.fullmatch(coordinator_request_line(comment_body(item)))
    ), None)


def latest_result(items, request_id, command):
    operation = f"{request_id}-{command['id']}"
    markers = {
        f"Coordinator action: placement-ready-{operation}": "ready",
        f"Coordinator action: placement-result-{operation}": "result",
    }
    for item in reversed(items[items.index(command) + 1:]):
        if result := markers.get(receipt_line(item)):
            return result
    return None


class PlacementConfirmationError(ValueError):
    def __init__(self, message, command_id=None):
        super().__init__(message)
        self.command_id = command_id


class PlacementConfirmationPending(PlacementConfirmationError):
    """Wait for the current placement command to produce a valid receipt."""


def require_accepted(control, request_id, children, field, pairs):
    items = comments(control)
    auto_receipt = receipt(control, f"placement-ready-{request_id}-{request_id}")
    anchor = receipt(control, f"placement-proposal-{request_id}") or auto_receipt
    command = latest_command(items, anchor)
    if command is None and auto_receipt is not None:
        command = next((
            item for item in items
            if str(item.get("id") or "") == request_id and planner_focus(item) is not None
        ), None)
    if command is None or latest_result(items, request_id, command) != "ready":
        raise PlacementConfirmationPending("Wait for the Coordinator to publish the placement confirmation")
    command_id = str(command["id"])
    try:
        stored = read(key_of(control), parent_key(control))
    except Exception as exc:
        raise PlacementConfirmationError("Bot Memory could not read the confirmed Jira placement.", command_id) from exc
    data = stored["data"] if stored else None
    live = assignments(children, field)
    verified = verified_rows(live, pairs)
    if (
        not data or data["request"] != request_id or data["command"] != command_id
        or not data["accepted"] or planning_rows(data["rows"], children) != verified
        or not can_continue(children, live, verified)
    ):
        raise PlacementConfirmationError(
            "Child placement is missing or changed. Check the Jira Team and repo on each child, then post /coord placement status.",
            command_id,
        )
    return data


def proposal_table(before, rows, pairs, repo_labels=None):
    if not rows:
        return "The Epic has no existing work tickets to place."
    team_names = {team: name for (team, _), name in pairs.items()}
    missing = gaps(rows, pairs)
    repo_labels = repo_labels or {}
    lines = [
        "| # | Ticket | Current Jira Team | Current repository | Proposed Jira Team | Proposed repository | Status |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]

    def columns(row, recorded):
        team = team_names.get(row["team"], row["team"]) or "—"
        repo = ", ".join(row["repos"] or recorded) or "—"
        return [table_cell(team), table_cell(repo)]

    for index, (key, row) in enumerate(sorted(rows.items()), 1):
        recorded = before[key]["repos"] or repo_labels.get(key, [])
        if recorded:
            status = "Repository assigned"
            if key in missing:
                status += f" · {missing[key]}"
        else:
            status = "Needs input" if key in missing else "Proposed change"
        cells = [str(index), key, *columns(before[key], recorded), *columns(row, recorded), table_cell(status)]
        lines.append("| " + " | ".join(cells) + " |")
    return bounded_table(lines, "tickets")


def assignment_table(rows, pairs, problems=None, *, repo_labels=None):
    if not rows:
        return "The Epic has no open child tickets that require placement."
    problems = problems or {}
    repo_labels = repo_labels or {}
    team_names = {team: name for (team, _), name in pairs.items()}
    lines = [
        "| Ticket | Jira Team | Repository | Placement status |",
        "| --- | --- | --- | --- |",
    ]
    for key in sorted(rows, key=lambda key: (key not in problems, key)):
        row = rows[key]
        team = team_names.get(row["team"], row["team"]) or "—"
        recorded = row["repos"] or repo_labels.get(key, [])
        repository = ", ".join(recorded) or "—"
        status = problems.get(key, "Verified")
        if recorded and key in problems:
            status = f"Repository assigned · {status}"
        lines.append(f"| {key} | {table_cell(team)} | {table_cell(repository)} | {table_cell(status)} |")
    return bounded_table(lines, "tickets")


def run(actions, request, config):
    control = actions.checked_control(request["control_key"], config)
    control_label, team_field, _ = config
    control_key, epic_key = key_of(control), parent_key(control)
    request_id = str(request.get("plan_comment_id") or "")
    command_id = str(request.get("request_comment_id") or "")
    if not PLAN_ID.fullmatch(request_id) or (command_id and not PLAN_ID.fullmatch(command_id)):
        raise ValueError("Placement requires Jira comment IDs")
    items = comments(control)
    latest_plan = next((item for item in reversed(items) if planner_focus(item) is not None), None)
    if is_complete(control) or not latest_plan or str(latest_plan.get("id")) != request_id:
        raise ValueError("Placement requires the latest human /coord plan on an open control ticket")
    proposal_id = f"placement-proposal-{request_id}"
    reject = f"placement-result-{request_id}-{command_id}" if command_id else proposal_id
    ready = f"placement-ready-{request_id}-{command_id or request_id}"
    proposal_receipt = receipt(control, proposal_id)
    auto_receipt = receipt(control, f"placement-ready-{request_id}-{request_id}")
    placement_anchor = proposal_receipt or auto_receipt
    verb = None

    def post(marker, body, steps):
        return actions.comment_control({
            "control_key": control_key, "action_id": marker, "comment_type": "Ticket placement",
            "body": body, "next_steps": steps,
        }, config, compact=verb in ("status", "check"))

    manual_steps = [
        "Set a Jira Team and one short repo:<name> label on each child that needs a correction.",
        "Use the dev-bot-human-only Jira label for work handled by people without a repository.",
        "Post /coord placement status to verify the live assignments and resume planning.",
    ]

    if command_id:
        command = actions.request_comment(control, command_id, COMMAND, requirement="a placement command")
        if placement_anchor is None or items.index(command) <= items.index(placement_anchor):
            raise ValueError("Post the placement command after the current placement update")
        verb = COMMAND.fullmatch(coordinator_request_line(comment_body(command)))[1].lower()
        if latest_result(items, request_id, command):
            return {"status": "placement_already_handled"}
        if latest_command(items, placement_anchor) != command:
            post(reject, "A newer human placement command superseded this request.", [
                "Wait for the Coordinator to process the latest placement command.",
            ])
            return {"status": "placement_superseded"}
    elif auto_receipt is not None:
        return {"status": "placement_already_handled"}
    elif proposal_receipt:
        return {"status": "waiting_for_placement"}

    def failed(message):
        steps = ["Check the live Jira assignments and post /coord placement status to retry."] if command_id else [
            "Post a new /coord plan to retry the placement proposal.",
        ]
        post(reject, message, steps)
        return {"status": "placement_failed"}

    search = f'parent = "{epic_key}" ORDER BY key ASC'
    try:
        siblings = actions.search_all(search)
        competing_control = actions.has_active_team_control(siblings, control, team_field, control_label)
    except Exception:
        return failed("The Coordinator could not read the Epic's children from Jira.")
    if competing_control:
        post(reject, "The Epic has multiple active Coordinator control tickets.", [
            "Keep one active control ticket for the Epic, then post /coord placement status.",
        ])
        return {"status": "placement_incomplete"}
    children = actions.implementation_children(siblings, control, team_field, control_label)
    live = assignments(children, team_field)
    children_by_key = {key_of(child): child for child in children}
    assigned_keys = {key for key in live if is_assigned(value(children_by_key[key], "assignee"))}

    def visible(rows):
        return {key: row for key, row in rows.items() if key not in assigned_keys}

    repo_labels = {
        key: sorted({label[5:] for label in labels(children_by_key[key])
                     if label.casefold().startswith("repo:") and label[5:]})
        for key in live
    }
    scope_team = team_id(control, team_field)
    try:
        repositories = actions.load_project_repos()
        pairs = catalog_pairs(actions.bot_registry(), repositories, team_field, control_key.split("-", 1)[0])
    except (ValueError, KeyError, TypeError):
        return failed("The Coordinator could not load the Team and repository catalog.")
    try:
        stored = read(control_key, epic_key)
    except Exception:
        return failed("Bot Memory could not read the saved placement. The Planner is waiting for a successful check.")
    previous = stored["data"] if stored else None
    if not command_id and gaps(live, pairs):
        if not previous or previous["request"] != request_id or previous["before"] != live or any(
            previous["rows"].get(key) != current and not can_propose_placement(children_by_key[key], current)
            for key, current in live.items()
        ):
            try:
                epic = actions.get_issue(epic_key)
            except Exception:
                return failed("The Coordinator could not read the Epic from Jira.")
            hints = {label[5:] for issue in (epic, control) for label in labels(issue) if is_plan_repo_label(label)}
            scoped_pairs = {pair: name for pair, name in pairs.items() if not scope_team or pair[0] == scope_team}
            rows = proposals([children_by_key[key] for key in live], live, hints, scoped_pairs)
            previous = {
                "control": control_key, "parent": epic_key, "request": request_id,
                "command": None, "accepted": False, "before": live, "rows": rows,
            }
            try:
                save(control, previous, stored)
            except Exception:
                return failed("Bot Memory could not save the proposed placement.")
        rows = previous["rows"]
        proposed_changes = any(row != live[key] for key, row in verified_rows(rows, pairs).items())
        if proposed_changes or not can_continue(children, live, verified_rows(live, pairs)):
            steps = manual_steps
            if proposed_changes:
                steps = [
                    "Use /coord placement approve to apply the proposed assignments and plan the verified tickets.",
                    *manual_steps,
                ]
            post(proposal_id, "Review placement for the Epic's child tickets.\n\n"
                 + proposal_table(visible(previous["before"]), visible(rows), pairs, repo_labels), steps)
            return {"status": "waiting_for_placement"}

    before = live
    if verb in (None, "status", "check"):
        rows = live
    else:
        if not previous or previous["request"] != request_id:
            post(reject, "The saved proposal is unavailable. Use /coord placement status to verify the current Jira assignments.", manual_steps)
            return {"status": "placement_incomplete"}
        rows = planning_rows(previous["rows"], children)
        before = planning_rows(previous["before"], children)
        added = sorted(live.keys() - rows.keys())
        removed = sorted(rows.keys() - live.keys())
        for key in live.keys() & rows.keys():
            # Use live manual placement and keep it out of this approval's writes.
            if rows[key] == before[key] or not can_propose_placement(children_by_key[key], live[key]):
                rows[key] = before[key] = live[key]
        changed = sorted(
            key for key in rows.keys() & live.keys()
            if not matches_placement_approval(children_by_key[key], live[key], before[key], rows[key])
        )
        if added or removed or changed:
            problems = {
                **dict.fromkeys(added, "Now requires placement"),
                **dict.fromkeys(removed, "No longer in the placement scope"),
                **dict.fromkeys(changed, "Current Team or repository differs from the proposal"),
            }
            affected = {key: live[key] if key in live else before[key] for key in problems}
            post(reject, assignment_table(visible(affected), pairs, problems, repo_labels=repo_labels), manual_steps)
            return {"status": "placement_incomplete", "tickets": sorted(problems)}
    verified = verified_rows(rows, pairs)
    if not can_continue(children, rows, verified):
        missing = gaps(live, pairs)
        post(reject, assignment_table(visible(live), pairs, missing, repo_labels=repo_labels), manual_steps)
        return {"status": "placement_incomplete", "tickets": sorted(missing)}
    if verb == "approve":
        for key, row in sorted(verified.items()):
            try:
                child = actions.checked_child(control, key, control_label, team_field=team_field)
            except Exception:
                return failed(f"The Coordinator could not verify {key} in Jira before applying placement.")
            if not is_planning_ticket(child):
                continue
            if control_label in labels(child) or not requires_placement(child):
                return failed(f"{key} left the placement scope while the Coordinator was applying it.")
            current = assignments([child], team_field)[key]
            if is_assigned(value(child, "assignee")) and current != row:
                assigned_keys.add(key)
                verified.pop(key, None)
                verified.update(verified_rows({key: current}, pairs))
                continue
            if current == row:
                continue
            if not matches_placement_approval(child, current, before[key], row):
                post(reject, f"{key} changed while applying placement.", manual_steps)
                return {"status": "placement_incomplete"}
            new_labels = [label for label in labels(child) if not is_plan_repo_label(label)]
            new_labels.append(f"repo:{row['repos'][0]}")
            updates = {"labels": sorted(set(new_labels))}
            if current["team"] != row["team"]:
                updates[team_field] = row["team"]
            try:
                actions.call_write("jira_update_issue", {"issue_key": key, "fields": json.dumps(updates)})
            except Exception:
                return failed(f"Jira did not confirm the placement write for {key}. Earlier tickets may already have been updated.")
    try:
        fresh = actions.implementation_children(
            actions.search_all(search), control, team_field, control_label,
        )
    except Exception:
        return failed("The Coordinator could not verify the final placement in Jira.")
    live = assignments(fresh, team_field)
    confirmed = verified_rows(live, pairs)
    if confirmed != planning_rows(verified, fresh) or not can_continue(fresh, live, confirmed):
        post(reject, "Jira assignments changed or could not be verified.", manual_steps)
        return {"status": "placement_incomplete"}
    data = {
        "control": control_key, "parent": epic_key, "request": request_id,
        "command": command_id or request_id, "accepted": True,
        "before": {key: before[key] for key in confirmed}, "rows": confirmed,
    }
    if previous != data:
        try:
            save(control, data, stored)
        except Exception:
            return failed("Bot Memory could not save the verified placement. The Planner is waiting for a successful check.")
    missing = gaps(live, pairs)
    summary = f"Verified placement for {len(confirmed)} child ticket(s). Planning will continue from your original request."
    steps = ["Wait for the Planner to publish the technical plan."]
    if missing:
        summary += f" {len(missing)} ticket(s) will wait for placement."
        steps.append("Assign the remaining tickets in Jira, then use /coord plan to include them.")
    post(ready, summary + "\n\n" + assignment_table(visible(live), pairs, missing, repo_labels=repo_labels), steps)
    return {"status": "placement_accepted", "plan_comment_id": request_id}
