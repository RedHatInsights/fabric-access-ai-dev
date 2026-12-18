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
    COMMAND_HELP_FOOTER, bot_registry, comment_control, coordinator_repositories, coordinator_trigger_label,
    delegated_handoff_labels, implementation_bot, report_coordinator_failure, require_config,
)
from jira_mcp import jira_call, jira_cleanup  # noqa: E402
from coordinator_helpers import (  # noqa: E402
    PLANNER_HEADING,
    PLANNER_PUBLICATION_INPUT,
    PLANNER_RECEIPT,
    acceptance_criteria_fields,
    bot_team_config,
    comment_body,
    comments,
    delegated_implementations,
    get_issue_with_history,
    is_bot_authored,
    is_complete,
    is_planning_ticket,
    is_plan_repo_label,
    jira_author_id,
    key_of,
    labels,
    load_project_repos,
    parent_key,
    planner_focus,
    planner_question_answers,
    planner_receipt,
    pending_reset_request,
    planner_receipt_input,
    implementation_children,
    is_control_ticket,
    linked_issues,
    planner_ticket_snapshot,
    requires_placement,
    search_all,
    status_name,
    ticket_plan_digest,
    team_id,
    value,
)
from coordinator_agent_routes import DEFAULT_AGENTS, alternative_agents  # noqa: E402
from plan_contract import (  # noqa: E402
    excluded_from_execution, load_plan, parked_ticket_ids, render_approval_sections, validate_plan,
)
from planner_memory_tools import InactiveCoordinatorTask, require_active_task  # noqa: E402
from planner_task_document_state import ensure_task_record, read_state, store_state  # noqa: E402
import placement  # noqa: E402
from repository_review import render_review, render_team_suggestions, validate_review  # noqa: E402

REVIEW_AGENT = Path(__file__).resolve().parents[4] / "rbac-config-review" / "agent"
PARENT_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*")


class PlannerRequestChanged(RuntimeError):
    """The queued request is obsolete or the draft needs to be refreshed."""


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
    ignored_labels.update(route["label"] for route in data.get("delegated_implementations", {}).values())

    def planning_labels(raw):
        if not isinstance(raw, list):
            return raw
        return sorted(
            label for label in raw
            if isinstance(label, str)
            and label not in ignored_labels
            and not label.startswith("dev-bot-coordinator:")
            # Qualified repo labels are external trigger metadata, not planner routes.
            and not (label.startswith("repo:") and not is_plan_repo_label(label))
        )

    inputs = dict(data)
    for key in ("control", "parent"):
        item = inputs.get(key)
        if isinstance(item, dict):
            inputs[key] = {**item, "labels": planning_labels(item.get("labels"))}
    tickets = inputs.get("implementation_tickets")
    if isinstance(tickets, list):
        inputs["implementation_tickets"] = [
            {**item, "labels": planning_labels(item.get("labels"))}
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
    if comments:
        issue = get_issue_with_history(key, fields, jira_call)
    else:
        issue = call("jira_get_issue", {"issue_key": key, "fields": fields, "comment_limit": 0})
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


def receipt_matches_draft(item: dict, request_comment_id: str, state: dict | None) -> bool:
    if planner_receipt(item) != request_comment_id:
        return False
    publication_input = planner_receipt_input(item)
    if publication_input is None:
        return True  # historical Jira receipts, before input-bound publication
    if not state or state.get("request_comment_id") != request_comment_id:
        return False
    if state.get("status") == "published":
        return str(item.get("id") or "") == state.get("published_comment_id")
    return state.get("status") == "prepared" and state.get("publication_input") == publication_input


def recover_prepared_publication(
    control_key: str, state: dict | None, items: list[dict], comment_id: str,
) -> dict | None:
    """Finalize a receipt that names the exact prepared technical plan."""
    if not state or state["status"] != "prepared" or state["request_comment_id"] != comment_id:
        return None
    matches = [
        item for item in items
        if receipt_matches_draft(item, comment_id, state)
        and planner_receipt_input(item) == state.get("publication_input")
        and comment_body(item).strip().splitlines()[0].lstrip("#").strip().casefold().startswith(
            PLANNER_HEADING.casefold()
        )
    ]
    if len(matches) > 1:
        raise RuntimeError("Multiple Jira comments already contain this planner request receipt")
    if not matches:
        return None
    receipt_id = str(matches[0].get("id") or "")
    # The plan was already posted. Finalize exactly what was validated and prepared,
    # rather than requiring the live Jira inputs to match that earlier publication.
    published = finalize_published_document(state, receipt_id)
    saved = store_state(control_key, published)
    mark_resolver_planner_actions_published(
        control_key, state["parent_key"], control_key,
        int(state.get("resolver_plan_source_version") or 0),
        state.get("resolver_plan_action_refs") or [], receipt_id,
    )
    return {"status": "published", "control_key": control_key, "comment_id": receipt_id,
            "recovered": True, "task_document_revision": saved["revision"]}


def carry_resolutions(plan: dict, inputs: dict, prior_questions: list[dict]) -> list[dict]:
    """Keep the original evidence outside the current request's answer window."""
    questions = {item["id"]: item for item in inputs.get("prior_questions", [])}
    evidence = {
        (item["question_id"], str(item["comment_id"])): item
        for item in [
            *(record["answer"] for record in inputs.get("carried_question_resolutions", [])),
            *inputs.get("answers", []),
        ]
    }
    carried = []
    for resolution in plan.get("question_resolutions", []):
        question_id = resolution["question_id"]
        answer = evidence[(question_id, str(resolution["answer_comment_id"]))]
        prior_questions.append(questions[question_id])
        carried.append({"resolution": resolution, "answer": answer})
    return carried


def accepted_resolver_answers(control_key: str, plan_version: int, question_ids: set[str]) -> dict[str, dict]:
    """Load accepted, cited Resolver answers for the exact published plan version."""
    try:
        import resolver_state
    except ImportError:
        return {}
    try:
        state = resolver_state.read(control_key)
    except Exception:
        # Resolver state is optional. If it cannot be verified, do not turn a
        # comment into planner evidence; the question remains open for review.
        return {}
    accepted = {}
    runs = state.get("runs") if isinstance(state, dict) else None
    for run in sorted(
        (item for item in (runs or {}).values() if isinstance(item, dict)),
        key=lambda item: str(item.get("created_at") or ""),
    ):
        if run.get("status") != "published" or run.get("plan_version") != plan_version:
            continue
        actions = run.get("actions") if isinstance(run.get("actions"), dict) else {}
        for action in actions.values():
            if not isinstance(action, dict) or action.get("type") != "answer" or action.get("status") != "accepted":
                continue
            record = action.get("answer_record")
            if not isinstance(record, dict):
                continue
            question_id = str(record.get("question_id") or "")
            comment_id = str(record.get("comment_id") or "")
            answer = str(record.get("answer") or "").strip()
            if (
                question_id not in question_ids or not re.fullmatch(r"Q-[1-9][0-9]*", question_id)
                or not re.fullmatch(r"[1-9][0-9]*", comment_id) or not answer
                or record.get("source") not in {"bot", "human_comment"}
            ):
                continue
            accepted[question_id] = {
                "question_id": question_id,
                "answer": answer,
                "comment_id": comment_id,
                "source": record["source"],
                "source_ticket": record.get("ticket"),
                "accepted_by": action.get("accepted_by") or action.get("decision_author"),
            }
    return accepted


def accepted_resolver_planner_actions(control_key: str, plan_version: int) -> list[dict]:
    """Read human-accepted Planner-track actions for the exact current plan."""
    import resolver_state
    data = resolver_state.read(control_key)
    actions = []
    for run_hash, run in sorted(
        (data.get("runs") or {}).items(),
        key=lambda item: str((item[1] or {}).get("created_at") or ""),
    ):
        if not isinstance(run, dict) or run.get("status") != "published" or run.get("plan_version") != plan_version:
            continue
        for action_id, action in (run.get("actions") or {}).items():
            if (
                not isinstance(action, dict) or action.get("status") != "accepted"
                or action.get("application_track") != "planner"
                or action.get("application_status") == "plan_published"
            ):
                continue
            actions.append({**action, "id": action_id, "run_hash": run_hash})
    return actions


def mark_resolver_planner_actions_published(
    control_key: str, parent_key_value: str, title: str,
    plan_version: int, action_refs: list[dict], comment_id: str,
) -> None:
    """Consume the exact accepted Planner actions included in a published revision."""
    if not action_refs:
        return
    import resolver_state

    data = resolver_state.read(control_key)
    runs = dict(data.get("runs") or {})
    wanted = {
        (str(ref.get("run_hash") or ""), str(ref.get("action_id") or ""))
        for ref in action_refs if isinstance(ref, dict)
    }
    present: set[tuple[str, str]] = set()
    changed = False
    for run_hash, run in list(runs.items()):
        if not isinstance(run, dict) or run.get("plan_version") != plan_version:
            continue
        actions = dict(run.get("actions") or {})
        for expected_run_hash, action_id in wanted:
            if expected_run_hash != run_hash:
                continue
            action = actions.get(action_id)
            if not isinstance(action, dict):
                continue
            present.add((run_hash, action_id))
            if action.get("status") != "accepted" or action.get("application_track") != "planner":
                raise RuntimeError("Resolver action is no longer an accepted Planner action")
            if action.get("application_status") == "plan_published":
                if action.get("plan_comment_id") != comment_id:
                    raise RuntimeError("Resolver action was already consumed by a different Planner publication")
                continue
            actions[action_id] = {
                **action,
                "application_status": "plan_published",
                "plan_comment_id": comment_id,
            }
            changed = True
        runs[run_hash] = {**run, "actions": actions}
    if not wanted <= present:
        raise RuntimeError("Published Planner revision references missing Resolver actions")
    if changed:
        resolver_state.write(
            control_key,
            parent_key_value,
            title,
            {"control_key": control_key, "runs": runs},
        )


def strip_incremental_guard(manifest: dict) -> dict:
    """Remove draft-only bounds after publication so later direct changes can proceed."""
    cleaned = dict(manifest)
    cleaned.pop("incremental_plan_guard", None)
    return cleaned


def finalize_published_document(document: dict, comment_id: str) -> dict:
    """Drop one-draft-only bounds from durable state once the plan is published."""
    published = {**document, "status": "published", "published_comment_id": comment_id}
    published["validation_manifest"] = strip_incremental_guard(document["validation_manifest"])
    review = document.get("repository_review")
    if isinstance(review, dict):
        published["repository_review"] = {
            **review,
            "validation_manifest": strip_incremental_guard(review["validation_manifest"]),
        }
    return published


def incremental_plan_guard(
    saved_state: dict | None, current_snapshot_hash: str, resolver_actions: list[dict],
    *, force_full: bool = False,
) -> dict | None:
    """Prepare deterministic ticket and criterion bounds for an accepted incremental revision."""
    if not resolver_actions or not isinstance(saved_state, dict) or saved_state.get("status") != "published":
        return None
    plan = saved_state.get("plan") if isinstance(saved_state.get("plan"), dict) else {}
    tickets = [item for item in plan.get("tickets", []) if isinstance(item, dict) and item.get("id")]
    by_id = {str(item["id"]): item for item in tickets}
    accepted_questions = {str(item.get("question")) for item in resolver_actions if item.get("question")}
    open_epic_questions = [
        item for item in plan.get("questions", [])
        if isinstance(item, dict) and item.get("scope", "epic") == "epic"
        and str(item.get("id") or "") not in accepted_questions
    ]
    active = set(by_id)
    active -= parked_ticket_ids(plan)
    active = {key for key in active if not excluded_from_execution(by_id[key])}
    neighbors = {key: set() for key in by_id}
    for key, item in by_id.items():
        for dependency in item.get("dependencies", []) if isinstance(item.get("dependencies"), list) else []:
            if isinstance(dependency, str):
                neighbors.setdefault(key, set()).add(dependency)
                neighbors.setdefault(dependency, set()).add(key)
    affected: set[str] = set()
    create_actions = 0
    for action in resolver_actions:
        if action.get("type") == "create":
            create_actions += 1
        for field in ("ticket", "blocker", "duplicate_of"):
            value = action.get(field)
            if isinstance(value, str) and value in by_id:
                affected.add(value)
        for citation in action.get("citations", []) if isinstance(action.get("citations"), list) else []:
            if isinstance(citation, dict) and citation.get("type") == "jira":
                key = str(citation.get("key") or "")
                if key in by_id:
                    affected.add(key)
    allowed = affected | {
        other for key in affected for other in neighbors.get(key, set()) if other in active
    }
    old_hashes = {
        str(item["id"]): hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        for item in tickets
    }
    hashes_without_phase = {
        str(item["id"]): hashlib.sha256(json.dumps(
            {key: value for key, value in item.items() if key != "phase"},
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        for item in tickets
    }
    criteria = {
        str(item.get("id")): item
        for item in plan.get("criteria", []) if isinstance(item, dict) and item.get("id")
    }
    allowed_criteria = {
        str(criterion_id) for key in allowed if key in by_id
        for criterion_id in by_id[key].get("criterion_ids", [])
    }
    for action in resolver_actions:
        for criterion_id in action.get("criterion_ids", []) if isinstance(action.get("criterion_ids"), list) else []:
            if isinstance(criterion_id, str):
                allowed_criteria.add(criterion_id)
        if action.get("criterion_id"):
            allowed_criteria.add(str(action["criterion_id"]))
    reasons = []
    if force_full:
        reasons.append("A human requested /coord plan, which starts a full planning run.")
    if saved_state.get("input_snapshot_hash") != current_snapshot_hash:
        reasons.append("The approved plan is not current against Jira.")
    if open_epic_questions:
        reasons.append("An unanswered Epic-scoped question requires a full Planner run.")
    if not affected and not create_actions:
        reasons.append("Accepted actions do not identify a bounded ticket set.")
    if active and len(allowed & active) > len(active) / 2:
        reasons.append("Affected tickets and their direct neighbours exceed half of active work.")
    mode = "full" if reasons else "incremental"
    guard = {
        "mode": mode,
        "fallback_reason": "; ".join(reasons) if reasons else None,
        "plan_version": saved_state.get("plan_version"),
        "action_ids": sorted(str(item.get("id")) for item in resolver_actions),
        "action_refs": [
            {"run_hash": str(item.get("run_hash") or ""), "action_id": str(item.get("id") or "")}
            for item in resolver_actions if item.get("run_hash") and item.get("id")
        ],
        "actions": resolver_actions,
        "affected_ticket_ids": sorted(affected),
        "allowed_ticket_ids": sorted(allowed),
        "baseline_ticket_ids": sorted(by_id),
        "baseline_ticket_hashes": old_hashes,
        "baseline_ticket_hashes_without_phase": hashes_without_phase,
        "baseline_criteria": criteria,
        "allowed_criterion_ids": sorted(allowed_criteria),
        "max_new_tickets": create_actions,
    }
    return guard


def current_request(
    control_key: str,
    comment_id: str,
    expected_parent: str | None = None,
    *,
    recover_publication: bool = False,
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
    require_active_task(control_key)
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
        raise PlannerRequestChanged(f"{control_key}: the control label or parent changed after preflight")
    items = comments(control)
    if pending_reset_request(items):
        raise PlannerRequestChanged(f"{control_key}: wait for the Coordinator to complete the reset")
    matched = [item for item in items if str(item.get("id") or "") == comment_id]
    focus = planner_focus(matched[0]) if len(matched) == 1 else None
    resolver_planner_request = False
    team = bot_team_config("rbac-project-coordinator")
    team_field_id = team["jira_team_field_id"]
    if control_key.split("-", 1)[0] != team["jira-project"]:
        raise ValueError("Control ticket project differs from the bot catalog")
    if not placement.enabled() and team_id(control, team_field_id) != team["jira_team_id"]:
        raise ValueError("Control ticket Team ID differs from the bot catalog")
    ensure_task_record(
        control_key,
        str(value(control, "summary") or control_key),
        parent,
    )
    saved_plan = read_state(control_key, parent)
    saved_state = saved_plan["data"] if saved_plan else None
    if recover_publication:
        recovered = recover_prepared_publication(control_key, saved_state, items, comment_id)
        if recovered is not None:
            return recovered
    pending_resolver_actions = []
    if saved_state is not None and saved_state.get("status") == "published":
        consumed = {
            (str(item.get("run_hash") or ""), str(item.get("action_id") or ""))
            for item in saved_state.get("resolver_plan_action_refs", [])
            if isinstance(item, dict)
        }
        pending_resolver_actions = [
            action for action in accepted_resolver_planner_actions(
                control_key, int(saved_state.get("plan_version") or 0),
            )
            if (str(action.get("run_hash") or ""), str(action.get("id") or "")) not in consumed
        ]
        if focus is None and len(matched) == 1 and any(
            str(action.get("decision_comment_id") or "") == comment_id
            and str(action.get("decision_author_id") or "") == jira_author_id(matched[0])
            for action in pending_resolver_actions
        ):
            resolver_planner_request = True
            focus = "Accepted Resolver actions: " + ", ".join(
                str(action.get("id")) for action in pending_resolver_actions
            )
    staged_guard = None
    if (
        saved_state is not None and saved_state.get("status") in {"mapping", "prepared"}
        and saved_state.get("request_comment_id") == comment_id
    ):
        if saved_state.get("status") == "mapping":
            pending_review = saved_state.get("pending_repository_review") or {}
            saved_manifest = pending_review.get("validation_manifest") or saved_state.get("validation_manifest") or {}
        else:
            saved_manifest = saved_state.get("validation_manifest") or {}
        candidate_guard = saved_manifest.get("incremental_plan_guard")
        if isinstance(candidate_guard, dict) and len(matched) == 1 and any(
            isinstance(action, dict) and str(action.get("decision_comment_id") or "") == comment_id
            and str(action.get("decision_author_id") or "") == jira_author_id(matched[0])
            for action in candidate_guard.get("actions", [])
        ):
            staged_guard = candidate_guard
            if focus is None:
                resolver_planner_request = True
                focus = "Accepted Resolver actions: " + ", ".join(candidate_guard.get("action_ids", []))
    if focus is None:
        raise PlannerRequestChanged(f"{control_key}: planner or accepted Resolver command was removed or changed")
    has_receipt = any(receipt_matches_draft(item, comment_id, saved_state) for item in items)
    if has_receipt and not (
        saved_plan is not None
        and saved_plan["data"]["request_comment_id"] == comment_id
        and saved_plan["data"]["status"] == "prepared"
    ):
        raise PlannerRequestChanged(f"{control_key}: that planner command already has a published plan")
    command_index = items.index(matched[0])
    if not has_receipt and any(planner_focus(item) is not None for item in items[command_index + 1:]):
        raise PlannerRequestChanged(f"{control_key}: a newer planner command superseded this request")
    previous_plan_index = None
    previous_plan = {}
    previous_review = None
    prior_questions = []
    answers: dict[str, dict] = {}
    carried_resolutions = []
    if saved_plan is not None:
        state = saved_plan["data"]
        if state["status"] in {"mapping", "prepared"}:
            if state["request_comment_id"] != comment_id and any(
                receipt_matches_draft(item, state["request_comment_id"], state) for item in items
            ):
                raise PlannerRequestChanged(f"{control_key}: recover the earlier published plan receipt first")
            plan_version = state["plan_version"]
            prior_review = state.get("previous_repository_review")
            if prior_review:
                previous_review = repository_review_payload(prior_review)
            saved_inputs = state["validation_manifest"]
            prior_questions = saved_inputs.get("prior_questions", [])
            answers = {answer["question_id"]: answer for answer in saved_inputs.get("answers", [])}
            carried_resolutions = saved_inputs.get("carried_question_resolutions", [])
            if state["request_comment_id"] != comment_id:
                previous_plan_index = next((
                    index for index, item in enumerate(items[:command_index])
                    if str(item.get("id") or "") == state["request_comment_id"]
                ), None)
        else:
            if state["request_comment_id"] == comment_id:
                raise PlannerRequestChanged(f"{control_key}: that planner command already has a published plan")
            pending_review = state.get("pending_repository_review")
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
            if len(prior_indexes) != 1:
                raise RuntimeError(f"{control_key}: saved planner state has no matching published Jira comment")
            previous_plan_index = prior_indexes[0]
            # A newer command can arrive while the older plan's receipt is in flight.
            # Verify the older human request; the receipt index still bounds the answer window.
            if previous_plan_index >= command_index and not any(
                str(item.get("id") or "") == state["request_comment_id"] and planner_focus(item) is not None
                for item in items[:command_index]
            ):
                raise RuntimeError(f"{control_key}: saved planner request does not precede this command")
    else:
        # A missing task document is a fresh baseline only after preflight has
        # confirmed that this is a new task or an explicit re-initialization.
        plan_version = 1
    if previous_plan_index is not None:
        recorded_answers = {}
        earlier_question_ids = set()
        previously_closed_ids: set[str] = set()
        if previous_plan:
            prior_questions = [
                item for item in previous_plan.get("questions", [])
                if isinstance(item, dict) and re.fullmatch(r"Q-[1-9][0-9]*", str(item.get("id") or ""))
            ]
            earlier_inputs = saved_state.get("validation_manifest", {})
            recorded_answers = {
                str(item["question_id"]): str(item["comment_id"])
                for item in earlier_inputs.get("answers", [])
                if item.get("question_id") and item.get("comment_id")
            }
            earlier_question_ids = {
                str(item["id"]) for item in earlier_inputs.get("prior_questions", []) if item.get("id")
            }
            carried_resolutions = carry_resolutions(previous_plan, earlier_inputs, prior_questions)
            previously_closed_ids = {
                record["resolution"]["question_id"]
                for record in [*carried_resolutions, *earlier_inputs.get("carried_question_resolutions", [])]
            }
        prior_question_ids = {item["id"] for item in prior_questions}
        resolver_answers = accepted_resolver_answers(
            control_key, saved_state.get("plan_version", 0), prior_question_ids,
        ) if saved_state and saved_state.get("status") == "published" else {}
        answers.update(resolver_answers)
        recorded_answers.update({
            question_id: str(answer["comment_id"])
            for question_id, answer in resolver_answers.items()
        })
        missed_question_ids = (
            (prior_question_ids & earlier_question_ids) - recorded_answers.keys() - previously_closed_ids
        )
        recorded_comment_ids = set(recorded_answers.values())
        for index, answer_comment in enumerate(items[:command_index]):
            answer_id = str(answer_comment.get("id") or "")
            before_receipt = index <= previous_plan_index
            if before_receipt and answer_id not in recorded_comment_ids:
                continue
            parsed = planner_question_answers(answer_comment)
            question_ids = prior_question_ids
            if before_receipt:
                # The legacy parser read the first answer only. A recovered
                # sibling cannot serve as evidence of a legacy parse next time.
                if not parsed or recorded_answers.get(parsed[0]["question_id"]) != answer_id:
                    continue
                question_ids = missed_question_ids
            for answer in parsed:
                if answer["question_id"] in question_ids:
                    answers[answer["question_id"]] = {**answer, "comment_id": answer_id}
    carried_resolutions = [
        record for record in carried_resolutions if record["resolution"]["question_id"] not in answers
    ]
    parent_issue = get_issue(parent, fields="summary,description,labels,priority,issuetype,issuelinks")
    parent_context = issue_context(parent_issue, team_field_id)
    control_context = issue_context(control, team_field_id)
    implementation_tickets = []
    deferred_placement_keys = []
    split_recommendations = {}
    external_dependencies = {}
    ticket_snapshot_hash = ""
    ticket_snapshot = {}
    if re.fullmatch(r"customfield_\d+", team_field_id):
        siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
        children = implementation_children(siblings, control, team_field_id, control_label)
        control_keys = {key_of(control)} | {
            key_of(item) for item in siblings
            if parent_key(item) == parent and is_control_ticket(item, control_label)
        }
        planning_children = [item for item in children if is_planning_ticket(item)]
        if placement.enabled():
            try:
                confirmation = placement.require_accepted(
                    control, comment_id, children, team_field_id,
                    placement.catalog_pairs(bot_registry(), load_project_repos(), team_field_id, team["jira-project"]),
                )
            except placement.PlacementConfirmationError as exc:
                if exc.command_id is not None:
                    comment_control({
                        "control_key": control_key,
                        "action_id": f"placement-result-{comment_id}-{exc.command_id}",
                        "comment_type": "Ticket placement",
                        "body": str(exc),
                        "next_steps": ["Review the Jira Team and repo labels, then post /coord placement status."],
                    }, require_config())
                raise
            verified = confirmation["rows"]
            live = placement.assignments(children, team_field_id)
            split_recommendations = {
                key: split for key, split in confirmation.get("split_recommendations", {}).items()
                if key in live
            }
            deferred_placement_keys = sorted(live.keys() - verified.keys() - split_recommendations.keys())
            planning_children = [
                item for item in planning_children
                if not requires_placement(item) or key_of(item) in verified or key_of(item) in split_recommendations
            ]
        planning_keys = {key_of(item) for item in planning_children}
        epic_children = implementation_children(siblings, control, team_field_id, control_label, team_scoped=False)
        skipped_keys = {key_of(item) for item in epic_children} - planning_keys
        completed_keys = {key_of(item) for item in epic_children if is_complete(item)}
        obsolete_questions = {
            item["id"] for item in prior_questions
            if item.get("ticket_ids") and (
                control_keys.issuperset(item["ticket_ids"])
                or skipped_keys.intersection(item["ticket_ids"])
            )
        }
        prior_questions = [item for item in prior_questions if item["id"] not in obsolete_questions]
        answers = {key: answer for key, answer in answers.items() if key not in obsolete_questions}
        carried_resolutions = [
            record for record in carried_resolutions
            if record["resolution"]["question_id"] not in obsolete_questions
        ]
        implementation_tickets = [issue_context(item, team_field_id, team) for item in planning_children]
        epic_children_by_key = {key_of(item): item for item in epic_children}
        for child in planning_children:
            child_key = key_of(child)
            for blocker_key in sorted(linked_issues(child)[0] - planning_keys):
                blocker = epic_children_by_key.get(blocker_key)
                in_epic = blocker is not None
                if blocker is None:
                    blocker = get_issue(blocker_key, fields="status,parent")
                external_dependencies.setdefault(child_key, []).append({
                    "key": blocker_key,
                    "status": status_name(blocker) or "Unknown",
                    "in_epic": in_epic,
                })
        for context in [parent_context, control_context, *implementation_tickets]:
            context["blockers"] = [key for key in context["blockers"] if key not in completed_keys]
            context["related"] = [key for key in context["related"] if key not in skipped_keys]
        ticket_snapshot = planner_ticket_snapshot(planning_children, team_field_id)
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
    catalog = bot_registry()
    placement_teams = {}
    scope_team = control_context.get("team_id")
    if placement.enabled():
        for (owner_id, repo), name in placement.catalog_pairs(
            catalog, load_project_repos(), team_field_id, team["jira-project"],
        ).items():
            if not scope_team or owner_id == scope_team:
                placement_teams.setdefault(repo, {})[owner_id] = name
    agent_name = next(name for name, agent in catalog["agents"].items() if agent == implementation)
    native_repositories = set(load_project_repos()) & coordinator_repositories() & {
        repo["name"] for repo in implementation["repositories"]
    }
    child_teams = {ticket["team_id"] for ticket in implementation_tickets if ticket.get("team_id")}
    delegated = {}
    warnings = []
    for repository, route in delegated_implementations().items():
        if route["team_id"] not in child_teams and route["team_id"] not in placement_teams.get(repository, {}):
            continue
        try:
            delegated_handoff_labels(repository, route, catalog)
        except ValueError as error:
            warnings.append(str(error))
        else:
            delegated[repository] = route
    agent_routes = {
        name: {"agent": agent_name, "config_path": implementation["config_path"],
               "trigger": implementation["trigger"]}
        for name in sorted(native_repositories)
    }
    for name, route in delegated.items():
        agent = catalog["agents"][route["agent"]]
        agent_routes[name] = {**route, "config_path": agent["config_path"], "trigger": agent["trigger"]}
    available_repositories = native_repositories | delegated.keys()
    available_repositories.update(placement_teams.keys() & repo_catalog.keys())
    if placement.enabled():
        available_repositories.update(
            label[5:] for ticket in implementation_tickets for label in ticket["repo_labels"]
        )
    data = {
        "control_key": control_key,
        "comment_id": comment_id,
        **({"placement_required": True, "placement_teams": placement_teams} if placement.enabled() else {}),
        "plan_version": plan_version,
        **({"deferred_placement_keys": deferred_placement_keys} if deferred_placement_keys else {}),
        **({"split_recommendations": split_recommendations} if split_recommendations else {}),
        "control": control_context,
        "parent": parent_context,
        "implementation_tickets": implementation_tickets,
        **({"external_dependencies": external_dependencies} if external_dependencies else {}),
        "ticket_snapshot": ticket_snapshot,
        "ticket_snapshot_hash": ticket_snapshot_hash,
        "available_repositories": sorted(available_repositories),
        "repository_context": repository_context,
        "previous_repository_review": previous_review,
        "team": team,
        "agent_routes": agent_routes,
        **({"delegated_implementations": delegated} if delegated else {}),
        "focus": focus,
        "prior_questions": prior_questions,
        "answers": [answers[key] for key in sorted(answers)],
        **({"carried_question_resolutions": carried_resolutions} if carried_resolutions else {}),
        "docs_base": docs_base,
        "docs_glob": os.getenv("BOT_PLANNER_DOCS_GLOB", "").strip() or "*.md",
        "docs_allowed_repositories": sorted(docs_repos),
        "warnings": warnings,
    }
    if staged_guard is not None:
        data["incremental_plan_guard"] = staged_guard
    elif saved_state is not None and saved_state.get("status") == "published":
        guard = incremental_plan_guard(
            saved_state, ticket_snapshot_hash, pending_resolver_actions,
            force_full=bool(pending_resolver_actions and not resolver_planner_request),
        )
        if guard:
            data["incremental_plan_guard"] = guard
    request_id = planner_request_id(data, implementation["trigger"]["jira"]["labels"][0])
    browse_url = str(control.get("browse_url") or "")
    browse_base, _, browse_key = browse_url.rpartition("/browse/")
    if browse_key != control_key:
        browse_base = str(control.get("url") or "").rpartition("/rest/api/")[0]
    return {**data, "request_id": request_id, "jira_browse_base": browse_base}


def validate_draft(manifest_path: Path, plan_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plan = load_plan(plan_path.read_text(encoding="utf-8"))
    errors = validate_plan(plan, manifest)
    return {"status": "valid" if not errors else "invalid", "errors": errors}


def current_manifest_request(manifest: dict) -> dict:
    parent = manifest.get("parent") or {}
    request = current_request(manifest["control_key"], manifest["comment_id"], manifest.get("parent_key") or parent.get("key"))
    if manifest["request_id"] != request["request_id"]:
        raise PlannerRequestChanged(f"{manifest['control_key']}: the planner inputs changed after the review was drafted")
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


def planner_validation_manifest(manifest: dict) -> dict:
    parent = manifest.get("parent") or {}
    return {
        "plan_version": manifest["plan_version"],
        "control_team_id": (manifest.get("team") or {}).get("jira_team_id", ""),
        **({"placement_required": True} if manifest.get("placement_required") else {}),
        **({"placement_teams": manifest["placement_teams"]} if "placement_teams" in manifest else {}),
        **({"deferred_placement_keys": manifest["deferred_placement_keys"]} if "deferred_placement_keys" in manifest else {}),
        **({"split_recommendations": manifest["split_recommendations"]} if "split_recommendations" in manifest else {}),
        "parent": {"key": manifest.get("parent_key") or parent.get("key")},
        "ticket_snapshot_hash": manifest["ticket_snapshot_hash"],
        "implementation_tickets": manifest.get("implementation_tickets", []),
        "available_repositories": manifest.get("available_repositories", []),
        "agent_routes": manifest.get("agent_routes", {}),
        **({"external_dependencies": manifest["external_dependencies"]}
           if manifest.get("external_dependencies") else {}),
        **({"manual_parking": manifest["manual_parking"]}
           if manifest.get("manual_parking") else {}),
        **({"delegated_implementations": manifest["delegated_implementations"]}
           if manifest.get("delegated_implementations") else {}),
        "context_available": manifest.get("context_available", True),
        "answers": manifest.get("answers", []),
        "prior_questions": manifest.get("prior_questions", []),
        **({"carried_question_resolutions": manifest["carried_question_resolutions"]}
           if manifest.get("carried_question_resolutions") else {}),
        **({"incremental_plan_guard": manifest["incremental_plan_guard"]}
           if manifest.get("incremental_plan_guard") else {}),
    }


def repository_review_record(manifest: dict, review: dict, needs_info: list[str], comment_id: str | None) -> dict:
    return {
        "request_comment_id": str(manifest["comment_id"]),
        "request_id": manifest["request_id"],
        "plan_version": manifest["plan_version"],
        "ticket_snapshot_hash": manifest["ticket_snapshot_hash"],
        "ticket_snapshot": manifest.get("ticket_snapshot", {}),
        "validation_manifest": planner_validation_manifest(manifest),
        "repository_label_hints": sorted(repository_label_hints(manifest)),
        "tickets": review["tickets"],
        "needs_info": sorted(needs_info),
        "comment_id": comment_id,
    }


def stage_repository_review(manifest: dict, record: dict) -> dict:
    control_key = manifest["control_key"]
    parent_key_value = record["validation_manifest"]["parent"]["key"]
    ensure_task_record(control_key, control_key, parent_key_value)
    saved = read_state(control_key, (manifest.get("parent") or {}).get("key"))
    restart_from = None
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
        existing = state.get("repository_review") if state["status"] == "prepared" else state.get("pending_repository_review")
        if existing and existing["request_id"] == record["request_id"]:
            def mapping_inputs(review: dict) -> dict:
                return {
                    **{key: val for key, val in review.items() if key not in {"comment_id", "validation_manifest", "tickets"}},
                    "assignments": {item["ticket_id"]: item["repository"] for item in review["tickets"]},
                }

            if mapping_inputs(existing) != mapping_inputs(record) or (
                existing["comment_id"] is not None and record["comment_id"] not in {None, existing["comment_id"]}
            ):
                raise ValueError("A different repository review is already saved for these planner inputs")
            record = {**existing, "comment_id": existing["comment_id"] or record["comment_id"]}
            if state["status"] == "prepared":
                return state
        elif existing:
            if record["comment_id"] is not None or existing["plan_version"] != record["plan_version"]:
                raise ValueError("Stage the refreshed repository review before recording its receipt")
            live = get_issue(control_key, comments=True)
            if any(receipt_matches_draft(item, existing["request_comment_id"], state) for item in comments(live)):
                raise ValueError("A technical plan receipt already exists; recover the published plan first")
            restart_from = saved
        elif state["status"] != "published" or record["plan_version"] != state["plan_version"] + 1:
            raise ValueError("Repository review does not follow the saved planner state")
        state["pending_repository_review"] = record
        if state["status"] != "published":
            state.pop("publication_input", None)
            state.update(
                status="mapping", request_comment_id=record["request_comment_id"], plan=None,
                repository_review=None, validation_manifest=record["validation_manifest"],
                ticket_snapshot=record["ticket_snapshot"], input_snapshot_hash=record["ticket_snapshot_hash"],
            )
    store_state(control_key, state, restart_from=restart_from)
    return state


def publish_repository_review(manifest_path: Path, review_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    request = current_manifest_request(manifest)
    if request.get("placement_required"):
        return {"status": "skipped", "reason": "placement_confirmed"}
    review = load_plan(review_path.read_text(encoding="utf-8"))
    errors = validate_review(review, manifest)
    if errors:
        raise ValueError("Repository review invalid: " + "; ".join(errors))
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
    staged = stage_repository_review(manifest, record)
    effective = staged.get("pending_repository_review") or staged["repository_review"]
    control = get_issue(manifest["control_key"], comments=True)
    marker = f"Repository review request: {manifest['comment_id']}"
    input_marker = f"Repository review input: {manifest['request_id']}"
    matches = []
    for item in comments(control):
        if not is_bot_authored(item):
            continue
        body = comment_body(item)
        if marker in body.splitlines() and (
            str(item.get("id") or "") == effective["comment_id"]
            or input_marker in body.splitlines()
        ):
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
    body += render_review({"tickets": effective["tickets"]})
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
        f"\n\n{input_marker}\n{marker}"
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
        if excluded_from_execution(ticket):
            continue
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
    control_key, comment_id = manifest["control_key"], manifest["comment_id"]
    manifest_parent = manifest.get("parent")
    expected_parent = manifest.get("parent_key")
    if not expected_parent and isinstance(manifest_parent, dict):
        expected_parent = manifest_parent.get("key")
    request = current_request(control_key, comment_id, expected_parent, recover_publication=True)
    if request.get("recovered"):
        return {**request, "warnings": manifest["warnings"]}
    if manifest["request_id"] != request["request_id"]:
        raise PlannerRequestChanged(f"{control_key}: the planner inputs changed after the plan was drafted")
    parent_key_value = request["parent"]["key"]
    saved = read_state(control_key, parent_key_value)
    current = saved["data"] if saved else None
    placed = request.get("placement_required", False)
    same_request = current is not None and current["request_comment_id"] == str(comment_id)
    same_prepared_input = (
        same_request and current["status"] == "prepared"
        and current.get("publication_input", manifest["request_id"]) == manifest["request_id"]
    )
    if not placed:
        repository_review = require_repository_review(manifest, plan_data)
    elif same_prepared_input:
        # Preserve a draft prepared before repository review became optional for placed tickets.
        repository_review = current["repository_review"]
    else:
        repository_review = None
    if saved is None:
        previous_repository_review = None
    elif current["status"] != "published":
        previous_repository_review = current.get("previous_repository_review")
    else:
        previous_repository_review = current.get("repository_review")
    validation_manifest = planner_validation_manifest({**manifest, **request} if placed else manifest)
    document = {
        "schema_version": 1,
        "task_key": control_key,
        "control_key": control_key,
        "parent_key": parent_key_value,
        "request_comment_id": str(comment_id),
        "published_comment_id": None,
        "publication_input": manifest["request_id"],
        "status": "prepared",
        "plan_version": manifest["plan_version"],
        "input_snapshot_hash": manifest["ticket_snapshot_hash"],
        "ticket_snapshot": manifest.get("ticket_snapshot", {}),
        "validation_manifest": (
            repository_review["validation_manifest"] if repository_review else validation_manifest
        ),
        "repository_review": repository_review,
        "previous_repository_review": previous_repository_review,
        "pending_repository_review": None,
        "plan": plan_data,
        **({
            "resolver_plan_action_refs": manifest["incremental_plan_guard"].get("action_refs", []),
            "resolver_plan_source_version": manifest["incremental_plan_guard"].get("plan_version"),
        } if manifest.get("incremental_plan_guard") else {}),
    }
    if same_request:
        if current["status"] == "published":
            raise PlannerRequestChanged(f"{control_key}: that planner command already has a published plan")
        live_comments = comments(get_issue(control_key, comments=True))
        recovered = recover_prepared_publication(control_key, current, live_comments, comment_id)
        if recovered is not None:
            return {**recovered, "warnings": manifest["warnings"]}
        if current["status"] == "prepared" and (not placed or same_prepared_input):
            if "publication_input" not in current:
                document.pop("publication_input")
            if current != document:
                raise RuntimeError("Saved prepared planner document differs from the validated draft")
        if not placed and current["status"] == "mapping" and current.get("pending_repository_review") != repository_review:
            raise RuntimeError("Saved repository review differs from the validated draft")
        if any(receipt_matches_draft(item, comment_id, current) for item in live_comments):
            raise RuntimeError("A Jira publication receipt exists without a matching prepared plan")
    warnings = manifest["warnings"]
    parent = request["parent"]["key"]
    plan_body = render_approval_sections(
        plan_data, manifest, jira_browse_base=request.get("jira_browse_base", ""),
    )
    team_suggestions = render_team_suggestions(manifest)
    if team_suggestions:
        plan_body += "\n\n" + team_suggestions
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
            f"- {offer} with /coord triage {selection}. "
            "Use /coord triage all to check every direct Epic child.\n"
        )
    if plan_data.get("questions"):
        body += (
            "- Answer blocking questions in one comment with a line like answer Q-1: <answer> "
            "for each question. Then request /coord plan to publish the revised plan.\n"
        )
    if plan_data.get("diff"):
        body += (
            "- After all blocking questions are resolved, approve all proposed changes with /coord plan approve all, "
            "or select changes by ID with /coord plan approve D1,D2.\n"
            "- The coordinator applies approved changes and dispatches unblocked agent tickets.\n"
        )
    elif not plan_data.get("questions"):
        if plan_data.get("tickets"):
            body += "- Post /coord plan approve all to apply the plan and start eligible implementation work.\n"
        else:
            body += "- Provide project scope and request /coord plan again.\n"
    if plan_data.get("tickets"):
        catalog = bot_registry()
        implementations = alternative_agents(catalog, "implementation", plan_data["tickets"])
        reviewers = alternative_agents(catalog, "review", plan_data["tickets"])
        default_implementation = DEFAULT_AGENTS["implementation"]
        default_review = DEFAULT_AGENTS["review"]
        body += f"- **Implementation** defaults to `{default_implementation}` for the control Team's tickets."
        if implementations:
            commands = ", ".join(f"implementation: {name}" for name in implementations)
            body += f" Add {commands} below your approval to choose an alternative."
        body += f"\n- **Review** defaults to `{default_review}`."
        body += " Use /coord steps to view or change this control ticket’s Review setting."
        if reviewers:
            commands = ", ".join(f"review: {name}" for name in reviewers)
            body += (
                f" Add {commands} below your approval to choose another reviewer, "
                f"or use review: {default_review}, {reviewers[0]} to run both on the same PR."
            )
        body += "\n"
    body += "\n"
    body += f"\n{COMMAND_HELP_FOOTER}\n\n"
    if document.get("publication_input"):
        body += f"{PLANNER_PUBLICATION_INPUT} {document['publication_input']}\n"
    body += f"{PLANNER_RECEIPT} {comment_id}"
    # Store the validated plan before publishing its readable Jira summary.
    # The task document is the durable source; Jira carries the request receipt.
    store_state(control_key, document, restart_from=saved if placed and current != document else None)
    comment = call("jira_add_comment", {"issue_key": control_key, "comment": body})
    published_comment_id = str(comment.get("id") or "")
    published = finalize_published_document(document, published_comment_id)
    stored = store_state(control_key, published)
    mark_resolver_planner_actions_published(
        control_key, parent_key_value, str(request["control"].get("summary") or control_key),
        int(document.get("resolver_plan_source_version") or 0),
        document.get("resolver_plan_action_refs") or [], published_comment_id,
    )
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
    control_key = getattr(args, "control_key", None)
    try:
        if args.action in {"publish", "review-repositories"}:
            control_key = json.loads(args.manifest.read_text(encoding="utf-8"))["control_key"]
        if args.action == "build":
            from build_planner_context import build_context

            result = current_request(args.control_key, args.comment_id, args.parent_key, recover_publication=True)
            if not result.get("recovered"):
                result = build_context(result, load_jira_document=load_jira_document)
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
    except placement.PlacementConfirmationPending:
        print(json.dumps({"status": "waiting_for_placement"}))
    except InactiveCoordinatorTask:
        print(json.dumps({"status": "skipped", "reason": "inactive_task"}))
    except (PlannerRequestChanged, ValueError, KeyError) as exc:
        parser.exit(1, f"Planner: {exc}\n")
    except Exception as exc:
        report_coordinator_failure(control_key, f"planner {args.action}", exc)
        parser.exit(1, f"Planner: {exc}\n")
    finally:
        jira_cleanup()


if __name__ == "__main__":
    main()
