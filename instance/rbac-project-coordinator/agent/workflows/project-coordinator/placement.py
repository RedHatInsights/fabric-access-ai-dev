"""Human approval of direct Epic child Team and repository assignments."""

import json
import re
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

from coordinator_helpers import (
    comment_body, comments, coordinator_request_line, is_assigned, is_bot_authored, is_complete, is_planning_ticket,
    is_coordination_feedback, is_plan_repo_label, key_of, labels, parent_key, planner_focus,
    requires_placement, team_id, ticket_plan_digest, value,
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
REVIEW = {
    "type": "object",
    "required": ["repositories", "basis", "evidence"],
    "additionalProperties": False,
    "properties": {
        "repositories": {"type": "array", "uniqueItems": True, "items": {"type": "string"}},
        "basis": {"enum": ["repository", "ticket", "unknown"]},
        "evidence": {"type": "string", "minLength": 1, "maxLength": 500},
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
        "evidence": {"type": "object", "propertyNames": {"pattern": ISSUE}, "additionalProperties": {"type": "string"}},
        "split_recommendations": {
            "type": "object", "propertyNames": {"pattern": ISSUE},
            "additionalProperties": {
                "type": "object", "required": ["assignment", "repositories", "evidence"],
                "additionalProperties": False,
                "properties": {
                    "assignment": ASSIGNMENT,
                    "repositories": {"type": "array", "minItems": 2, "uniqueItems": True, "items": {"type": "string"}},
                    "evidence": {"type": "string"},
                },
            },
        },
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
        identity = {"external_key": control_key, "name": NAME, "source_type": "jira"}
        args = {**identity, "data": data}
        if previous is None:
            saved = memory("task_document_create", args)
        else:
            saved = memory("task_document_update", {
                **args, "expected_id": previous["id"], "expected_revision": previous["revision"],
            })
        # A lost response or a competing identical write can leave the intended
        # document in place even when the MCP client returns None.
        if saved is None:
            saved = memory("task_document_get", identity)
        if (
            not isinstance(saved, dict) or saved.get("name") != NAME or saved.get("data") != data
            or type(saved.get("id")) is not int or saved["id"] < 1
            or type(saved.get("revision")) is not int or saved["revision"] < 1
        ):
            raise RuntimeError("Bot Memory did not confirm the placement document write")
        return saved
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


def proposals(children, before, hints, pairs, reviews=None):
    def mentioned_repositories(issue, field, repositories):
        text = jira_field_text(value(issue, field), include_link_targets=True)
        return {
            repo for repo in repositories
            if re.search(rf"(?<![\w-]){re.escape(repo)}(?![\w-])", text, re.IGNORECASE)
        }

    rows, evidence, review_tickets, splits = {}, {}, {}, {}
    for child in children:
        key = key_of(child)
        current = before[key]
        team = current["team"]
        rows[key] = current
        candidates = [pair for pair in pairs if not team or pair[0] == team]
        repositories = {repo for _, repo in candidates}
        if is_assigned(value(child, "assignee")):
            continue
        if set(current["repos"]) <= repositories and len(current["repos"]) > 1:
            evidence[key] = "Existing Jira repository labels identify multiple repositories."
            splits[key] = {"assignment": current, "repositories": current["repos"], "evidence": evidence[key]}
            continue
        if not can_propose_placement(child, current):
            evidence[key] = "Existing Jira labels preserved."
            continue
        if not repositories:
            evidence[key] = "Don't know · No configured repositories for the selected Jira Team."
            continue
        title_repos = mentioned_repositories(child, "summary", repositories)
        description_repos = mentioned_repositories(child, "description", repositories)
        mentioned = title_repos | description_repos
        if review := (reviews or {}).get(key):
            selected = review["repositories"]
            basis = {"repository": "Repository review", "ticket": "Suggestion from Jira", "unknown": "Don't know"}
            source = basis[review["basis"]]
            if review["basis"] == "ticket":
                source += " (" + ", ".join(f"repo:{repo}" for repo in selected) + ")"
            evidence[key] = f"{source} · {review['evidence']}"
        elif len(mentioned) == 1:
            repository, = mentioned
            selected = [repository]
            fields = [field for field, repos in (("title", title_repos), ("description", description_repos)) if repos]
            evidence[key] = f"Jira {' and '.join(fields)} names repo:{repository}."
        elif not mentioned and len(hints & repositories) == 1:
            repository, = hints & repositories
            selected = [repository]
            evidence[key] = f"Epic or control ticket has the repo:{repository} label."
        else:
            review_tickets[key] = {
                "title": jira_field_text(value(child, "summary")),
                "description": jira_field_text(value(child, "description"), include_link_targets=True),
                "candidate_repositories": sorted(repositories),
                "jira_team": team,
            }
            continue
        if len(selected) > 1:
            splits[key] = {"assignment": current, "repositories": selected, "evidence": evidence[key]}
        elif selected:
            repository, = selected
            owners = {owner for owner, repo in candidates if repo == repository}
            if len(owners) != 1:
                evidence[key] += " Multiple Jira Teams own this repository."
            rows[key] = {"team": next(iter(owners)) if len(owners) == 1 else team, "repos": selected}
    return rows, evidence, review_tickets, splits


def validate_reviews(reviews, tickets):
    from jsonschema import Draft202012Validator

    if not isinstance(reviews, dict) or reviews.keys() != tickets.keys():
        raise ValueError("Repository review must cover exactly the requested tickets")
    validator = Draft202012Validator(REVIEW)
    for key, review in reviews.items():
        if not validator.is_valid(review) or not review["evidence"].strip():
            raise ValueError(f"{key} needs a repository review with evidence")
        selected = set(review["repositories"])
        if selected - set(tickets[key]["candidate_repositories"]) or bool(selected) == (review["basis"] == "unknown"):
            raise ValueError(f"{key} has an invalid repository review result")
    return reviews


def review_context(control_key, tickets, repositories, project):
    from build_planner_context import review_sources

    root = Path("data/planner-context")
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=f"{control_key}-placement-", dir=root)).resolve()
    candidates = sorted({repo for item in tickets.values() for repo in item["candidate_repositories"]})
    allowlist = {repo: {"upstream": repositories[repo].get("upstream")} for repo in candidates}
    checkouts, documents, warnings = review_sources(
        [f"repo:{repo}" for repo in candidates], directory, project_repos=allowlist,
    )
    path = directory / "placement-review.json"
    path.write_text(json.dumps({
        "project": project, "tickets": tickets, "repositories": allowlist,
        "repo_checkouts": checkouts, "review_documents": documents, "warnings": warnings,
    }, indent=2), encoding="utf-8")
    return str(path)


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


def can_continue(children, rows, verified, splits=()):
    return not rows or bool(verified or splits) or any(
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
    if command is None:
        raise PlacementConfirmationPending("Wait for the Coordinator to publish the placement confirmation")
    command_id = str(command["id"])
    automatic = auto_receipt is not None and command_id == request_id
    if not automatic and latest_result(items, request_id, command) != "ready":
        raise PlacementConfirmationPending("Wait for the Coordinator to publish the placement confirmation")
    try:
        stored = read(key_of(control), parent_key(control))
    except Exception as exc:
        raise PlacementConfirmationError("Bot Memory could not read the confirmed Jira placement.", command_id) from exc
    data = stored["data"] if stored else None
    live = assignments(children, field)
    verified = verified_rows(live, pairs)
    splits = (data or {}).get("split_recommendations", {})
    assigned = {key_of(issue) for issue in children if is_assigned(value(issue, "assignee"))}
    # Older Coordinator versions could post the automatic Jira receipt after
    # an unconfirmed Bot Memory update. Repair that draft only when the
    # current verified Jira assignments match rows from that proposal. Work
    # still awaiting placement stays outside the confirmed subset.
    recoverable = automatic and data and not data["accepted"] and data["command"] is None
    saved_rows = planning_rows((data or {}).get("rows", {}), children)
    rows_match = (all(saved_rows.get(key) == row for key, row in verified.items())
                  if recoverable else saved_rows == verified)
    if (
        not data or data["request"] != request_id
        or (not recoverable and (data["command"] != command_id or not data["accepted"]))
        or not rows_match
        or any(
            key in live and (
                live[key] != split["assignment"] or key in assigned
                or set(split["repositories"]) - {
                    repo for team, repo in pairs if not live[key]["team"] or team == live[key]["team"]
                }
            )
            for key, split in splits.items()
        )
        or not can_continue(children, live, verified, splits.keys() & live.keys())
    ):
        raise PlacementConfirmationError(
            "Child placement is missing or changed. Check the Jira Team and repo on each child, then post /coord placement status.",
            command_id,
        )
    if recoverable:
        data = {**data, "command": command_id, "accepted": True, "rows": verified,
                "before": {key: data["before"][key] for key in verified}}
        try:
            save(control, data, stored)
        except Exception as exc:
            raise PlacementConfirmationError("Bot Memory could not confirm the recovered Jira placement.", command_id) from exc
    return data


def proposal_table(before, rows, pairs, repo_labels=None, *, evidence=None, splits=None):
    if not rows:
        return "The Epic has no existing work tickets to place."
    team_names = {team: name for (team, _), name in pairs.items()}
    missing = gaps(rows, pairs)
    repo_labels = repo_labels or {}
    evidence = evidence or {}
    splits = splits or {}
    lines = [
        "| # | Ticket | Current Jira Team | Current repository | Proposed Jira Team | Proposed repository | Status | Evidence |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    def columns(row, recorded):
        team = team_names.get(row["team"], row["team"]) or "—"
        repo = ", ".join(row["repos"] or recorded) or "—"
        return [table_cell(team), table_cell(repo)]

    for index, (key, row) in enumerate(sorted(rows.items()), 1):
        recorded = before[key]["repos"] or repo_labels.get(key, [])
        if key in splits:
            row = {**row, "repos": splits[key]["repositories"]}
            status = "Recommend split in Planner"
        elif recorded:
            status = "Repository assigned"
            if key in missing:
                status += f" · {missing[key]}"
        else:
            status = "Needs input" if key in missing else "Proposed change"
        cells = [
            str(index), key, *columns(before[key], recorded), *columns(row, recorded), table_cell(status),
            table_cell(evidence.get(key, "—")),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return bounded_table(lines, "tickets")


def assignment_table(rows, pairs, problems=None, *, repo_labels=None, evidence=None, splits=None):
    if not rows:
        return "The Epic has no open child tickets that require placement."
    problems = problems or {}
    repo_labels = repo_labels or {}
    evidence = evidence or {}
    splits = splits or {}
    team_names = {team: name for (team, _), name in pairs.items()}
    lines = [
        "| Ticket | Jira Team | Repository | Placement status | Evidence |",
        "| --- | --- | --- | --- | --- |",
    ]
    for key in sorted(rows, key=lambda key: (key not in problems, key)):
        row = rows[key]
        team = team_names.get(row["team"], row["team"]) or "—"
        recorded = row["repos"] or repo_labels.get(key, [])
        repository = ", ".join(recorded) or "—"
        status = problems.get(key, "Verified")
        if key in splits:
            repository = ", ".join(splits[key]["repositories"])
            status = "Recommend split in Planner"
        elif recorded and key in problems:
            status = f"Repository assigned · {status}"
        reason = evidence.get(key) or ("Existing Jira repository label." if recorded else "—")
        lines.append(f"| {key} | {table_cell(team)} | {table_cell(repository)} | {table_cell(status)} | {table_cell(reason)} |")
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
    same_request = previous if previous and previous["request"] == request_id else {}
    evidence = same_request.get("evidence", {})
    splits = same_request.get("split_recommendations", {})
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
            work = [children_by_key[key] for key in live]
            rows, evidence, review_tickets, splits = proposals(work, live, hints, scoped_pairs)
            if review_tickets:
                project = {
                    "title": jira_field_text(value(epic, "summary")),
                    "description": jira_field_text(value(epic, "description"), include_link_targets=True),
                }
                review_id = ticket_plan_digest({"request": request_id, "project": project, "tickets": review_tickets})
                if request.get("repository_review_id") != review_id:
                    return {
                        "status": "placement_review_required",
                        "repository_review_id": review_id,
                        "context": review_context(control_key, review_tickets, repositories, project),
                    }
                reviews = validate_reviews(request.get("repository_review"), review_tickets)
                rows, evidence, _, splits = proposals(work, live, hints, scoped_pairs, reviews)
            previous = {
                "control": control_key, "parent": epic_key, "request": request_id,
                "command": None, "accepted": False, "before": live, "rows": rows,
                "evidence": evidence, "split_recommendations": splits,
            }
            try:
                stored = save(control, previous, stored)
            except Exception:
                return failed("Bot Memory could not save the proposed placement.")
        rows = previous["rows"]
        proposed_changes = any(row != live[key] for key, row in verified_rows(rows, pairs).items())
        if proposed_changes or not can_continue(children, live, verified_rows(live, pairs), splits):
            steps = manual_steps
            if proposed_changes:
                steps = [
                    "Use /coord placement approve to apply the proposed assignments and plan the verified tickets.",
                    *manual_steps,
                ]
            post(proposal_id, "Review placement for the Epic's child tickets.\n\n"
                 + proposal_table(visible(previous["before"]), visible(rows), pairs, repo_labels,
                                  evidence=evidence, splits=splits), steps)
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
    splits = {
        key: split for key, split in splits.items()
        if key in live and key not in assigned_keys and live[key] == split["assignment"]
    }
    if not can_continue(children, rows, verified, splits):
        missing = gaps(live, pairs)
        post(reject, assignment_table(visible(live), pairs, missing, repo_labels=repo_labels,
                                      evidence=evidence, splits=splits), manual_steps)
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
    evidence = {
        key: ("Existing Jira repository label." if key in confirmed and same_request.get("rows", {}).get(key) != confirmed[key] else reason)
        for key, reason in evidence.items()
    }
    if (
        confirmed != planning_rows(verified, fresh)
        or any(key in live and live[key] != split["assignment"] for key, split in splits.items())
        or not can_continue(fresh, live, confirmed, splits.keys() & live.keys())
    ):
        post(reject, "Jira assignments changed or could not be verified.", manual_steps)
        return {"status": "placement_incomplete"}
    data = {
        "control": control_key, "parent": epic_key, "request": request_id,
        "command": command_id or request_id, "accepted": True,
        "before": {key: before[key] for key in confirmed}, "rows": confirmed,
        "evidence": {key: evidence[key] for key in evidence.keys() & live.keys()},
        "split_recommendations": {key: splits[key] for key in splits.keys() & live.keys()},
    }
    if previous != data:
        try:
            save(control, data, stored)
        except Exception:
            return failed("Bot Memory could not save the verified placement. The Planner is waiting for a successful check.")
    missing = {key: reason for key, reason in gaps(live, pairs).items() if key not in splits}
    summary = f"Verified placement for {len(confirmed)} child ticket(s). Planning will continue from your original request."
    steps = ["Wait for the Planner to publish the technical plan."]
    if splits:
        summary += f" The Planner will evaluate {len(splits)} split recommendation(s)."
    if missing:
        summary += f" {len(missing)} ticket(s) will wait for placement."
        steps.append("Assign the remaining tickets in Jira, then use /coord plan to include them.")
    post(ready, summary + "\n\n" + assignment_table(visible(live), pairs, missing, repo_labels=repo_labels,
                                                  evidence=evidence, splits=splits), steps)
    return {"status": "placement_accepted", "plan_comment_id": request_id}
