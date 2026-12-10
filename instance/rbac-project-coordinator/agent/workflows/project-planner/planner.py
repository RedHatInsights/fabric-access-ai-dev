#!/usr/bin/env python3
"""Build and publish the plan requested on a coordinator control ticket."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path.cwd() / ".claude" / "skills"))
sys.path.insert(0, str(Path.cwd() / "presets" / "shared" / "preflight"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "project-coordinator"))
from actions import (  # noqa: E402
    COMMAND_HELP_FOOTER, bot_registry, coordinator_repositories, coordinator_trigger_label, implementation_bot,
)
from jira_mcp import jira_call, jira_cleanup  # noqa: E402
from coordinator_helpers import (  # noqa: E402
    PLANNER_RECEIPT,
    acceptance_criteria_fields,
    bot_team_config,
    comment_body,
    comments,
    is_bot_authored,
    is_plan_repo_label,
    key_of,
    labels,
    load_project_repos,
    parent_key,
    planner_focus,
    planner_question_answer,
    planner_receipt,
    implementation_children,
    linked_issues,
    planner_ticket_snapshot,
    search_all,
    status_name,
    ticket_plan_digest,
    team_id,
    value,
)
from coordinator_agent_routes import DEFAULT_AGENTS, alternative_agents  # noqa: E402
from plan_contract import load_plan, render_approval_sections, validate_plan  # noqa: E402
from planner_task_document_state import ensure_task_record, read_state, store_state  # noqa: E402
from repository_review import render_review, render_team_suggestions, validate_review  # noqa: E402

COMMENT_LIMIT = 100
REVIEW_AGENT = Path(__file__).resolve().parents[4] / "rbac-config-review" / "agent"
PARENT_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*")


def in_sandbox() -> bool:
    return os.environ.get("REHOR_INPUT_SOURCE", "").strip() == "sandbox"


def plain_text(value: object) -> str:
    """Read Jira Server text and Jira Cloud's Atlassian Document Format."""
    if isinstance(value, list):
        return "\n".join(text for item in value if (text := plain_text(item)).strip())
    if isinstance(value, str):
        if value.lstrip().startswith("{"):
            try:
                parsed = json.loads(value)
            except ValueError:
                return value
            if isinstance(parsed, dict) and parsed.get("type") == "doc":
                return plain_text(parsed)
        return value
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    if kind == "text":
        return value.get("text") or ""
    if kind == "hardBreak":
        return "\n"
    if kind in {"inlineCard", "blockCard"}:
        attrs = value.get("attrs")
        url = attrs.get("url") if isinstance(attrs, dict) else None
        return url if isinstance(url, str) else ""
    inner = "".join(plain_text(node) for node in value.get("content") or [])
    return inner + "\n" if kind in {"paragraph", "heading", "codeBlock", "listItem"} else inner


def operational_planning_labels(implementation_label: str | None = None) -> set[str]:
    """Labels managed by Coordinator and implementation handoff workflows."""
    if implementation_label is None:
        implementation_label = implementation_bot()["trigger"]["jira"]["labels"][0]
    return {
        "dev-bot-agent-ready",
        "dev-bot-human-ready",
        "dev-bot-needs-info",
        implementation_label,
    }


def stable_planner_inputs(data: dict, implementation_label: str | None = None) -> dict:
    """Drop only workflow-owned labels, retaining user labels as planning context."""
    ignored_labels = operational_planning_labels(implementation_label)
    inputs = dict(data)
    for key in ("control", "parent"):
        item = inputs.get(key)
        if isinstance(item, dict):
            labels_value = item.get("labels")
            inputs[key] = {
                **item,
                "labels": sorted(
                    label for label in labels_value
                    if isinstance(label, str)
                    and label not in ignored_labels
                    and not label.startswith("dev-bot-coordinator:")
                ) if isinstance(labels_value, list) else labels_value,
            }
    tickets = inputs.get("implementation_tickets")
    if isinstance(tickets, list):
        inputs["implementation_tickets"] = [
            {
                **item,
                "labels": sorted(
                    label for label in item.get("labels", [])
                    if isinstance(label, str)
                    and label not in ignored_labels
                    and not label.startswith("dev-bot-coordinator:")
                ) if isinstance(item.get("labels"), list) else item.get("labels"),
            }
            if isinstance(item, dict) else item
            for item in tickets
        ]
    return inputs


def planner_request_id(data: dict, implementation_label: str | None = None) -> str:
    """Ignore workflow-owned Jira labels when identifying planning inputs."""
    inputs = stable_planner_inputs(data, implementation_label)
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def call(tool: str, args: dict) -> dict:
    result = jira_call(tool, args, timeout=15)
    if not isinstance(result, dict) or result.get("isError") or result.get("success") is False:
        raise RuntimeError(f"{tool} failed for {args['issue_key']}; see the Jira MCP log")
    return result


def get_issue(key: str, *, comments: bool = False, fields: str = "*all") -> dict:
    issue = call("jira_get_issue", {
        "issue_key": key, "fields": fields, "comment_limit": COMMENT_LIMIT if comments else 0,
    })
    if key_of(issue) != key:
        raise RuntimeError(f"Jira response did not contain issue {key}")
    return issue


def issue_context(issue: dict, team_field_id: str | None = None, suggested_team: dict | None = None) -> dict:
    assignee = value(issue, "assignee") or {}
    assignee_id = ""
    if isinstance(assignee, dict):
        assignee_id = str(assignee.get("accountId") or assignee.get("name") or assignee.get("key") or "")
    elif isinstance(assignee, str):
        assignee_id = assignee.strip()
    priority = value(issue, "priority") or {}
    issue_type = value(issue, "issuetype") or value(issue, "issue_type") or {}
    context = {
        "key": key_of(issue),
        "summary": plain_text(value(issue, "summary")),
        "description": plain_text(value(issue, "description")),
        "acceptance_criteria": [
            {"field": item["field"], "text": text}
            for item in acceptance_criteria_fields(issue)
            if (text := plain_text(item["value"]).strip())
        ],
        "repo_labels": sorted({
            label for label in labels(issue)
            if isinstance(label, str) and is_plan_repo_label(label)
        }),
        "labels": sorted(label for label in labels(issue) if isinstance(label, str)),
        "status": status_name(issue),
        "assignee": assignee_id,
        "priority": str(priority.get("name") or priority.get("id") or "") if isinstance(priority, dict) else str(priority),
        "issue_type": str(issue_type.get("name") or "") if isinstance(issue_type, dict) else str(issue_type),
        "blockers": sorted(linked_issues(issue)[0]),
        "related": sorted(linked_issues(issue)[1]),
    }
    if team_field_id:
        actual_team_id = team_id(issue, team_field_id)
        context["team_id"] = actual_team_id
        if not actual_team_id and isinstance(suggested_team, dict):
            context["suggested_team"] = {
                "id": suggested_team.get("jira_team_id", ""),
                "name": suggested_team.get("name", ""),
            }
    return context


def load_jira_document(key: str) -> dict:
    issue = get_issue(key, fields="summary,description")
    return {**issue_context(issue), "url": issue.get("url")}


def current_request(
    control_key: str,
    comment_id: str,
    expected_parent: str | None = None,
) -> dict:
    if not PARENT_KEY_RE.fullmatch(control_key) or not re.fullmatch(r"[1-9][0-9]*", comment_id):
        raise ValueError("Invalid control ticket key or planner comment ID")
    if in_sandbox():
        if expected_parent is None:
            raise RuntimeError(
                f"{control_key}: sandbox planner builds must pass the preflight parent_key"
            )
        if not PARENT_KEY_RE.fullmatch(expected_parent):
            raise ValueError("Invalid parent issue key for the planner handoff")
    control = get_issue(control_key, comments=True)
    parent = parent_key(control)
    control_label = coordinator_trigger_label()
    recorded_parent = expected_parent
    if (
        not control_label
        or control_label not in labels(control)
        or not parent
        or (recorded_parent and recorded_parent != parent)
    ):
        raise RuntimeError(f"{control_key}: the control label or parent changed after preflight")
    items = comments(control)
    matched = [item for item in items if str(item.get("id") or "") == comment_id]
    focus = planner_focus(matched[0]) if len(matched) == 1 else None
    if focus is None:
        raise RuntimeError(f"{control_key}: planner command comment was removed or changed")
    ensure_task_record(
        control_key,
        str(value(control, "summary") or control_key),
        parent,
    )
    saved_plan = read_state(control_key, parent)
    has_receipt = any(planner_receipt(item) == comment_id for item in items)
    if has_receipt and not (
        saved_plan is not None
        and saved_plan["data"]["request_comment_id"] == comment_id
        and saved_plan["data"]["status"] == "prepared"
    ):
        raise RuntimeError(f"{control_key}: that planner command already has a published plan")
    command_index = items.index(matched[0])
    previous_plan_index = None
    previous_plan = {}
    previous_review = None
    if saved_plan is not None:
        state = saved_plan["data"]
        if state["request_comment_id"] == comment_id:
            if state["status"] not in {"mapping", "prepared"}:
                raise RuntimeError(f"{control_key}: that planner command already has a published plan")
            plan_version = state["plan_version"]
            prior_review = state.get("previous_repository_review")
            if prior_review:
                previous_review = repository_review_payload(prior_review)
        elif state["status"] != "published":
            raise RuntimeError(f"{control_key}: an earlier planner publication is incomplete; recover it before planning again")
        else:
            pending_review = state.get("pending_repository_review")
            if pending_review is not None and pending_review["request_comment_id"] != comment_id:
                raise RuntimeError(f"{control_key}: an earlier planner publication is incomplete; recover it before planning again")
            plan_version = pending_review["plan_version"] if pending_review else state["plan_version"] + 1
            previous_plan = state["plan"]
            if state.get("repository_review"):
                previous_review = repository_review_payload(state["repository_review"])
            published_comment_id = str(state.get("published_comment_id") or "")
            prior_indexes = [
                index for index, item in enumerate(items)
                if str(item.get("id") or "") == published_comment_id
                and planner_receipt(item) == state["request_comment_id"]
            ]
            if len(prior_indexes) != 1 or prior_indexes[0] >= command_index:
                raise RuntimeError(f"{control_key}: saved planner state has no matching published Jira comment")
            previous_plan_index = prior_indexes[0]
    else:
        # A missing task document is a fresh baseline only after preflight has
        # confirmed that this is a new task or an explicit re-initialization.
        plan_version = 1
    prior_questions = []
    answers: dict[str, dict] = {}
    if previous_plan_index is not None:
        prior_questions = [
            item for item in previous_plan.get("questions", [])
            if isinstance(item, dict) and re.fullmatch(r"Q-[1-9][0-9]*", str(item.get("id") or ""))
        ]
        prior_question_ids = {item["id"] for item in prior_questions}
        for answer_comment in items[previous_plan_index + 1:command_index]:
            answer = planner_question_answer(answer_comment)
            if answer and answer["question_id"] in prior_question_ids:
                answers[answer["question_id"]] = {
                    **answer,
                    "comment_id": str(answer_comment.get("id") or ""),
                }
    team = bot_team_config("rbac-project-coordinator")
    team_field_id = team["jira_team_field_id"]
    parent_issue = get_issue(parent, fields="summary,description,labels,priority,issuetype,issuelinks")
    parent_context = issue_context(parent_issue, team_field_id)
    control_context = issue_context(control, team_field_id)
    if control_key.split("-", 1)[0] != team["jira-project"]:
        raise ValueError("Control ticket project differs from the bot catalog")
    if team_id(control, team_field_id) != team["jira_team_id"]:
        raise ValueError("Control ticket Team ID differs from the bot catalog")
    implementation_tickets = []
    ticket_snapshot_hash = ""
    ticket_snapshot = {}
    if re.fullmatch(r"customfield_\d+", team_field_id):
        siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
        children = implementation_children(siblings, control, team_field_id, control_label)
        implementation_tickets = [
            issue_context(item, team_field_id, team)
            for item in children
        ]
        ticket_snapshot = planner_ticket_snapshot(children, team_field_id)
        ticket_snapshot_hash = ticket_plan_digest(ticket_snapshot)
    if previous_review and previous_review.get("ticket_snapshot_hash") != ticket_snapshot_hash:
        previous_review = None
    repo_catalog = json.loads((REVIEW_AGENT / "project-repos.json").read_text(encoding="utf-8"))
    context = yaml.safe_load((REVIEW_AGENT / "review-context.yaml").read_text(encoding="utf-8"))
    profiles = context.get("repositories") if isinstance(context, dict) else None
    if not isinstance(profiles, dict):
        raise ValueError("review-context.yaml must contain a repositories mapping")
    docs_base = (os.getenv("FABRIC_PLANNER_DOCS_BASE_URL", "").strip()
                 or os.getenv("BOT_PLANNER_DOCS_BASE_URL", "").strip())
    docs_repos = {
        url.strip() for url in os.getenv("BOT_PLANNER_DOCS_ALLOWED_REPOSITORIES", "").split(",")
        if url.strip()
    }
    for entry in repo_catalog.values():
        url = entry.get("upstream") if isinstance(entry, dict) else None
        if isinstance(url, str) and url.startswith(("https://github.com/", "https://gitlab.cee.redhat.com/")):
            docs_repos.add(url)
    repository_context = {}
    for name, profile in profiles.items():
        if name not in repo_catalog or not isinstance(profile, dict):
            continue
        repository_context[name] = {
            "related": profile.get("related") or [],
            "docs": profile.get("docs") or [],
        }
    implementation = implementation_bot()
    agent_name = next(name for name, agent in bot_registry()["agents"].items() if agent == implementation)
    available = sorted(set(load_project_repos()) & coordinator_repositories()
                       & {repo["name"] for repo in implementation["repositories"]})
    agent_routes = {
        name: {"agent": agent_name, "config_path": implementation["config_path"],
               "trigger": implementation["trigger"]}
        for name in available
    }
    data = {
        "control_key": control_key,
        "comment_id": comment_id,
        "plan_version": plan_version,
        "control": control_context,
        "parent": parent_context,
        "implementation_tickets": implementation_tickets,
        "ticket_snapshot": ticket_snapshot,
        "ticket_snapshot_hash": ticket_snapshot_hash,
        "available_repositories": available,
        "repository_context": repository_context,
        "previous_repository_review": previous_review,
        "team": team,
        "agent_routes": agent_routes,
        "focus": focus,
        "prior_questions": prior_questions,
        "answers": [answers[key] for key in sorted(answers)],
        "docs_base": docs_base,
        "docs_glob": os.getenv("BOT_PLANNER_DOCS_GLOB", "").strip() or "*.md",
        "docs_allowed_repositories": sorted(docs_repos),
        "warnings": [],
    }
    request_id = planner_request_id(data, implementation["trigger"]["jira"]["labels"][0])
    return {**data, "request_id": request_id}


def validate_draft(manifest_path: Path, plan_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plan = load_plan(plan_path.read_text(encoding="utf-8"))
    errors = validate_plan(plan, manifest)
    return {"status": "valid" if not errors else "invalid", "errors": errors}


def current_manifest_request(manifest: dict) -> dict:
    parent = manifest.get("parent") or {}
    request = current_request(manifest["control_key"], manifest["comment_id"], manifest.get("parent_key") or parent.get("key"))
    if manifest["request_id"] != request["request_id"]:
        raise RuntimeError(f"{manifest['control_key']}: the planner inputs changed after the review was drafted")
    return request


def repository_label_hints(manifest: dict) -> set[str]:
    """Collect repository labels attached to the control, parent, or child tickets."""
    hints = {
        label for label in manifest.get("repository_label_hints", [])
        if isinstance(label, str) and is_plan_repo_label(label)
    }
    sources = [manifest.get("control"), manifest.get("parent")]
    sources.extend(manifest.get("implementation_tickets") or [])
    for source in sources:
        if isinstance(source, dict):
            hints.update(
                label for label in source.get("repo_labels", [])
                if isinstance(label, str) and is_plan_repo_label(label)
            )
    return hints


def repository_review_payload(record: dict) -> dict:
    return {
        "request_id": record["request_id"],
        "ticket_snapshot_hash": record["ticket_snapshot_hash"],
        "tickets": record["tickets"],
        "needs_info": record["needs_info"],
    }


def repository_review_record(manifest: dict, review: dict, needs_info: list[str], comment_id: str | None) -> dict:
    parent = manifest.get("parent") or {}
    return {
        "request_comment_id": str(manifest["comment_id"]),
        "request_id": manifest["request_id"],
        "plan_version": manifest["plan_version"],
        "ticket_snapshot_hash": manifest["ticket_snapshot_hash"],
        "ticket_snapshot": manifest.get("ticket_snapshot", {}),
        "validation_manifest": {
            "plan_version": manifest["plan_version"],
            "control_team_id": (manifest.get("team") or {}).get("jira_team_id", ""),
            "parent": {"key": manifest.get("parent_key") or parent.get("key")},
            "ticket_snapshot_hash": manifest["ticket_snapshot_hash"],
            "implementation_tickets": manifest.get("implementation_tickets", []),
            "available_repositories": manifest.get("available_repositories", []),
            "context_available": manifest.get("context_available", True),
            "answers": manifest.get("answers", []),
            "prior_questions": manifest.get("prior_questions", []),
        },
        "repository_label_hints": sorted(repository_label_hints(manifest)),
        "tickets": review["tickets"],
        "needs_info": sorted(needs_info),
        "comment_id": comment_id,
    }


def same_repository_review_scope(existing: dict, proposed: dict) -> bool:
    """Match a saved mapping across bot label changes without changing its assignments."""
    existing_by_ticket = {
        item["ticket_id"]: item["repository"] for item in existing.get("tickets", [])
    }
    proposed_by_ticket = {
        item["ticket_id"]: item["repository"] for item in proposed.get("tickets", [])
    }
    if existing_by_ticket != proposed_by_ticket or existing.get("needs_info") != proposed.get("needs_info"):
        return False

    def stable_manifest(record: dict) -> dict:
        manifest = dict(record.get("validation_manifest") or {})
        tickets = manifest.get("implementation_tickets")
        if isinstance(tickets, list):
            manifest["implementation_tickets"] = stable_planner_inputs(
                {"implementation_tickets": tickets}
            )["implementation_tickets"]
        return manifest

    return (
        existing.get("request_comment_id") == proposed.get("request_comment_id")
        and existing.get("plan_version") == proposed.get("plan_version")
        and existing.get("ticket_snapshot_hash") == proposed.get("ticket_snapshot_hash")
        and existing.get("ticket_snapshot") == proposed.get("ticket_snapshot")
        and existing.get("repository_label_hints") == proposed.get("repository_label_hints")
        and stable_manifest(existing) == stable_manifest(proposed)
    )


def stage_repository_review(manifest: dict, record: dict) -> dict:
    control_key = manifest["control_key"]
    parent_key_value = record["validation_manifest"]["parent"]["key"]
    ensure_task_record(control_key, control_key, parent_key_value)
    saved = read_state(control_key, (manifest.get("parent") or {}).get("key"))
    if saved is None:
        state = {
            "schema_version": 1,
            "task_key": control_key,
            "control_key": control_key,
            "parent_key": parent_key_value,
            "request_comment_id": record["request_comment_id"],
            "published_comment_id": None,
            "status": "mapping",
            "plan_version": record["plan_version"],
            "input_snapshot_hash": record["ticket_snapshot_hash"],
            "ticket_snapshot": record["ticket_snapshot"],
            "validation_manifest": record["validation_manifest"],
            "plan": None,
            "repository_review": None,
            "previous_repository_review": None,
            "pending_repository_review": record,
        }
    else:
        state = dict(saved["data"])
        current_pending = state.get("pending_repository_review")
        if current_pending is not None:
            if current_pending["request_comment_id"] != record["request_comment_id"]:
                raise ValueError("A different repository review is already pending; finish or reinitialize that planner request")
            if {key: val for key, val in current_pending.items() if key != "comment_id"} != {
                key: val for key, val in record.items() if key != "comment_id"
            }:
                if not same_repository_review_scope(current_pending, record):
                    raise ValueError("A different repository review is already saved for this planner request")
                # The Coordinator may have added its needs-info label after the
                # mapping comment was posted. Rebind the saved mapping to the
                # current validated inputs while preserving its Jira receipt.
                if current_pending.get("comment_id"):
                    record = {
                        **current_pending,
                        "request_id": record["request_id"],
                        "ticket_snapshot": record["ticket_snapshot"],
                        "validation_manifest": record["validation_manifest"],
                    }
            if record["comment_id"] is None:
                record = {**record, "comment_id": current_pending["comment_id"]}
            elif current_pending["comment_id"] not in {None, record["comment_id"]}:
                raise ValueError("Repository review receipt changed for this planner request")
        elif state["status"] == "mapping":
            raise ValueError("An earlier planner repository review is incomplete; recover it before planning again")
        elif state["status"] != "published":
            if state["request_comment_id"] == record["request_comment_id"] and state.get("repository_review"):
                existing = state["repository_review"]
                if {key: val for key, val in existing.items() if key != "comment_id"} != {
                    key: val for key, val in record.items() if key != "comment_id"
                }:
                    raise ValueError("A different repository review is already saved for this planner request")
                return state
            raise ValueError("An earlier planner publication is incomplete; recover it before planning again")
        else:
            if record["plan_version"] != state["plan_version"] + 1:
                raise ValueError("Repository review plan version does not follow the latest published plan")
            state["pending_repository_review"] = record
    if state.get("pending_repository_review") != record:
        state["pending_repository_review"] = record
        state["validation_manifest"] = record["validation_manifest"]
        state["ticket_snapshot"] = record["ticket_snapshot"]
        state["input_snapshot_hash"] = record["ticket_snapshot_hash"]
    store_state(control_key, state)
    return state


def publish_repository_review(manifest_path: Path, review_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    review = load_plan(review_path.read_text(encoding="utf-8"))
    errors = validate_review(review, manifest)
    if errors:
        raise ValueError("Repository review invalid: " + "; ".join(errors))
    request = current_manifest_request(manifest)
    selected = repository_label_hints(manifest)
    missing_labels = sorted({
        f"repo:{item['repository']}" for item in review["tickets"]
        if item.get("repository") and f"repo:{item['repository']}" not in selected
    })
    unresolved = [
        item["ticket_id"] for item in review["tickets"]
        if item.get("repository") is None or f"repo:{item['repository']}" in missing_labels
    ]
    record = repository_review_record(manifest, review, unresolved, None)
    stage_repository_review(manifest, record)
    control = get_issue(manifest["control_key"], comments=True)
    marker = f"Repository review request: {manifest['comment_id']}"
    matches = []
    for item in comments(control):
        if not is_bot_authored(item):
            continue
        body = comment_body(item)
        if marker in body.splitlines():
            matches.append(item)
    if len(matches) > 1:
        raise ValueError("Multiple Jira comments already contain this repository review receipt")
    if matches:
        record["comment_id"] = str(matches[0].get("id") or "")
        if not record["comment_id"]:
            raise ValueError("Repository review comment has no Jira comment ID")
        stage_repository_review(manifest, record)
        return {"status": "needs_input" if unresolved else "ready", "unresolved": unresolved, "comment_id": record["comment_id"]}
    body = f"PLANNER: Planner update - Repository mapping for {request['parent']['key']}\n\n"
    body += render_review(review)
    team_suggestions = render_team_suggestions(manifest)
    if team_suggestions:
        body += "\n\n" + team_suggestions
    if unresolved:
        if any(item.get("repository") is None for item in review["tickets"]):
            body += (
                "\n\nSome ticket repositories remain unknown. The planner will still draft a plan, "
                "keep those tickets human-routed, and include repository ownership as a blocking question."
            )
        if missing_labels:
            body += (
                "\n\nRepository context is not loaded for these mappings: " + ", ".join(missing_labels) + ". "
                "Planning will continue with the available evidence."
            )
    else:
        body += "\n\nRepository mapping is complete. The planner will continue with the plan."
    body += (
        "\n\n---\nThe Coordinator will review this mapping on its next run and follow up here. "
        "Please wait for the Coordinator's update."
        f"\n\n{marker}"
    )
    result = call("jira_add_comment", {"issue_key": manifest["control_key"], "comment": body})
    record["comment_id"] = str(result.get("id") or "")
    if not record["comment_id"]:
        raise ValueError("Jira did not return an ID for the repository review comment")
    stage_repository_review(manifest, record)
    return {"status": "needs_input" if unresolved else "ready", "unresolved": unresolved, "comment_id": record["comment_id"]}


def require_repository_review(manifest: dict, plan: dict | None) -> dict:
    control = get_issue(manifest["control_key"], comments=True)
    marker = f"Repository review request: {manifest['comment_id']}"
    saved = read_state(manifest["control_key"], (manifest.get("parent") or {}).get("key"))
    state = saved["data"] if saved else None
    review = None
    if isinstance(state, dict):
        pending = state.get("pending_repository_review")
        if isinstance(pending, dict) and pending["request_comment_id"] == str(manifest["comment_id"]):
            review = pending
        elif isinstance(state.get("repository_review"), dict):
            candidate = state["repository_review"]
            if candidate["request_comment_id"] == str(manifest["comment_id"]):
                review = candidate
    if not isinstance(review, dict):
        raise ValueError("Publish the repository review before publishing the plan")
    if review["request_id"] != manifest["request_id"] or review["ticket_snapshot_hash"] != manifest["ticket_snapshot_hash"]:
        raise ValueError("Repository review does not match the current planner inputs")
    if not review.get("comment_id"):
        raise ValueError("Repository review is saved but its Jira receipt has not been confirmed")
    receipts = [
        item for item in comments(control)
        if is_bot_authored(item)
        and marker in comment_body(item).splitlines()
        and str(item.get("id") or "") == review["comment_id"]
    ]
    if len(receipts) != 1:
        raise ValueError("Repository review task document has no matching Jira receipt")
    errors = validate_review({"tickets": review["tickets"]}, manifest)
    if errors:
        raise ValueError("Repository review invalid: " + "; ".join(errors))
    if plan is None:
        return review
    mappings = {item["ticket_id"]: item["repository"] for item in review["tickets"]}
    selected = repository_label_hints(manifest)
    unresolved = {
        ticket_id for ticket_id, repository in mappings.items()
        if repository is None or f"repo:{repository}" not in selected
    }
    needs_info = review.get("needs_info", [])
    if not isinstance(needs_info, list) or any(not isinstance(item, str) for item in needs_info):
        raise ValueError("Repository review needs_info must be a list of ticket keys")
    if set(needs_info) != unresolved:
        raise ValueError("Repository review needs_info does not match its ticket mappings")
    plan_questions = plan.get("questions") if isinstance(plan.get("questions"), list) else []
    question_tickets = {
        ticket_id
        for question in plan_questions
        if isinstance(question, dict)
        for ticket_id in (question.get("ticket_ids") if isinstance(question.get("ticket_ids"), list) else [])
        if isinstance(ticket_id, str)
    }
    plan_tickets = {
        ticket.get("id"): ticket for ticket in plan.get("tickets", [])
        if isinstance(ticket, dict)
    }
    for ticket_id, repository in mappings.items():
        ticket = plan_tickets.get(ticket_id)
        if not ticket:
            raise ValueError(f"Plan omits repository-reviewed ticket {ticket_id}")
        routing = ticket.get("routing") or {}
        if repository is not None and routing.get("repository") != repository:
            raise ValueError(f"{ticket_id} repository differs from the published repository review; request a new plan")
        if ticket_id in unresolved and (
            routing.get("lane") != "human" or ticket_id not in question_tickets
        ):
            raise ValueError(f"{ticket_id} has unresolved repository context and needs a human-routed blocking question")
    for ticket in plan.get("tickets", []):
        if not isinstance(ticket, dict) or ticket.get("action") == "remove_from_epic":
            continue
        key = ticket.get("id")
        if key in mappings and mappings[key] is None and (ticket.get("routing") or {}).get("repository") is not None:
            raise ValueError(f"{key} has no confirmed repository and must leave routing.repository unset")
    return review


def publish(manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plan_path = manifest_path.parent / f"plan.v{manifest.get('plan_version')}.yaml"
    if not plan_path.is_file():
        raise ValueError(f"save the versioned draft as {plan_path.name} beside the manifest")
    plan_text = plan_path.read_text(encoding="utf-8")
    if not plan_text.strip() or len(plan_text) > 24_000:
        raise ValueError("plan.vN.yaml must contain between 1 and 24,000 characters")
    plan_data = load_plan(plan_text)
    errors = validate_plan(plan_data, manifest)
    if errors:
        raise ValueError("Plan validation failed: " + "; ".join(errors))
    plan_body = render_approval_sections(plan_data)
    team_suggestions = render_team_suggestions(manifest)
    if team_suggestions:
        plan_body += "\n\n" + team_suggestions
    control_key, comment_id = manifest["control_key"], manifest["comment_id"]
    manifest_parent = manifest.get("parent")
    expected_parent = manifest.get("parent_key")
    if not expected_parent and isinstance(manifest_parent, dict):
        expected_parent = manifest_parent.get("key")
    request = current_request(control_key, comment_id, expected_parent)
    if manifest["request_id"] != request["request_id"]:
        raise RuntimeError(f"{control_key}: the planner inputs changed after the plan was drafted")
    repository_review = require_repository_review(manifest, plan_data)
    parent_key_value = request["parent"]["key"]
    saved = read_state(control_key, parent_key_value)
    if saved is None:
        previous_repository_review = None
    elif saved["data"]["request_comment_id"] == str(comment_id):
        previous_repository_review = saved["data"].get("previous_repository_review")
    else:
        previous_repository_review = saved["data"].get("repository_review")
    document = {
        "schema_version": 1,
        "task_key": control_key,
        "control_key": control_key,
        "parent_key": parent_key_value,
        "request_comment_id": str(comment_id),
        "published_comment_id": None,
        "status": "prepared",
        "plan_version": manifest["plan_version"],
        "input_snapshot_hash": manifest["ticket_snapshot_hash"],
        "ticket_snapshot": manifest.get("ticket_snapshot", {}),
        "validation_manifest": {
            "plan_version": manifest["plan_version"],
            "parent": {"key": parent_key_value},
            "control_team_id": (manifest.get("team") or {}).get("jira_team_id", ""),
            "ticket_snapshot_hash": manifest["ticket_snapshot_hash"],
            "implementation_tickets": manifest.get("implementation_tickets", []),
            "available_repositories": manifest.get("available_repositories", []),
            "context_available": manifest.get("context_available", True),
            "answers": manifest.get("answers", []),
            "prior_questions": manifest.get("prior_questions", []),
        },
        "repository_review": repository_review,
        "previous_repository_review": previous_repository_review,
        "pending_repository_review": None,
        "plan": plan_data,
    }
    if saved and saved["data"]["request_comment_id"] == comment_id:
        current = saved["data"]
        if current["status"] == "published":
            raise RuntimeError(f"{control_key}: that planner command already has a published plan")
        if current["status"] == "prepared" and current != document:
            raise RuntimeError("Saved prepared planner document differs from the validated draft")
        if current["status"] == "mapping" and current.get("pending_repository_review") != repository_review:
            raise RuntimeError("Saved repository review differs from the validated draft")
        matching = [item for item in comments(get_issue(control_key, comments=True))
                    if planner_receipt(item) == comment_id]
        if len(matching) > 1:
            raise RuntimeError("Multiple Jira comments already contain this planner request receipt")
        if matching:
            document["status"] = "published"
            document["published_comment_id"] = str(matching[0].get("id") or "")
            recovered = store_state(control_key, document)
            return {"status": "published", "control_key": control_key,
                    "comment_id": matching[0].get("id"), "recovered": True,
                    "task_document_revision": recovered["revision"], "warnings": manifest["warnings"]}
    warnings = manifest["warnings"]
    parent = request["parent"]["key"]
    body = f"PLANNER: Planner update - Technical plan for {parent}\n\n{plan_body}\n"
    if warnings:
        body += "**Context gaps**\n\n" + "".join(f"- {warning}\n" for warning in warnings) + "\n"
    body += "### Possible next steps\n"
    existing_keys = sorted({ticket["key"] for ticket in manifest.get("implementation_tickets", [])})
    if existing_keys:
        question_keys = sorted(set(existing_keys) & {
            key for question in (plan_data.get("questions") or []) for key in question.get("ticket_ids", [])
        })
        selection = ",".join(question_keys[:3] or existing_keys[:1])
        offer = "Start with tickets that have blocking questions" if question_keys else "Check a specific ticket"
        body += (
            f"- {offer} with `/coord triage {selection}`. "
            "Use `/coord triage all` to check every direct Epic child.\n"
        )
    if plan_data.get("questions"):
        body += "- Answer blocking questions with `answer Q-1: <answer>`, then request `/coord plan` to publish the revised plan.\n"
    if plan_data.get("diff"):
        body += (
            "- After all blocking questions are resolved, approve all proposed changes with `approve all`, "
            "or approve selected diff IDs with `approve D1,D2`.\n"
            "- The coordinator applies approved changes and dispatches unblocked agent tickets.\n"
        )
    elif not plan_data.get("questions"):
        if plan_data.get("tickets"):
            body += "- Post `approve all` to apply the plan and start eligible implementation work.\n"
        else:
            body += "- Provide project scope and request `/coord plan` again.\n"
    if plan_data.get("tickets"):
        catalog = bot_registry()
        implementations = alternative_agents(catalog, "implementation", plan_data["tickets"])
        reviewers = alternative_agents(catalog, "review", plan_data["tickets"])
        default_implementation = DEFAULT_AGENTS["implementation"]
        default_review = DEFAULT_AGENTS["review"]
        body += f"- **Implementation** defaults to `{default_implementation}`. Choose one agent for the plan."
        if implementations:
            commands = ", ".join(f"`implementation: {name}`" for name in implementations)
            body += f" Add {commands} below your approval to choose an alternative."
        body += f"\n- **Review** defaults to `{default_review}`."
        if reviewers:
            commands = ", ".join(f"`review: {name}`" for name in reviewers)
            body += (
                f" Add {commands} below your approval to choose another reviewer, "
                f"or use `review: {default_review}, {reviewers[0]}` to run both on the same PR."
            )
        body += "\n"
    body += "\n"
    body += f"\n{COMMAND_HELP_FOOTER}\n\n{PLANNER_RECEIPT} {comment_id}"
    # Store the validated plan before publishing its readable Jira summary.
    # The task document is the durable source; Jira carries the request receipt.
    store_state(control_key, document)
    comment = call("jira_add_comment", {"issue_key": control_key, "comment": body})
    published = dict(document)
    published["status"] = "published"
    published["published_comment_id"] = str(comment.get("id") or "")
    stored = store_state(control_key, published)
    return {"status": "published", "control_key": control_key,
            "comment_id": comment.get("id"), "task_document_revision": stored["revision"],
            "warnings": warnings}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    build = commands.add_parser("build")
    build.add_argument("control_key")
    build.add_argument("comment_id")
    build.add_argument("parent_key", nargs="?")
    post = commands.add_parser("publish")
    post.add_argument("manifest", type=Path)
    check = commands.add_parser("validate")
    check.add_argument("manifest", type=Path)
    check.add_argument("plan", type=Path)
    review = commands.add_parser("review-repositories")
    review.add_argument("manifest", type=Path)
    review.add_argument("review", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "build":
            from build_planner_context import build_context

            result = build_context(
                current_request(args.control_key, args.comment_id, args.parent_key),
                load_jira_document=load_jira_document,
            )
        elif args.action == "publish":
            result = publish(args.manifest)
        elif args.action == "review-repositories":
            result = publish_repository_review(args.manifest, args.review)
        else:
            result = validate_draft(args.manifest, args.plan)
            if result["errors"]:
                print(json.dumps(result))
                raise SystemExit(2)
        print(json.dumps(result))
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        parser.exit(1, f"Planner: {exc}\n")
    finally:
        jira_cleanup()


if __name__ == "__main__":
    main()
