"""RESOLVER: comment rendering, validation and application."""

from __future__ import annotations

from _actions_late import actions as _actions
import hashlib
import json
import re
from coordinator_helpers import value
from datetime import datetime




def verified_resolver_receipt(issue: dict, comment_id: str, watermark_marker: str, run_marker: str) -> bool:
    """Confirm Jira returned the exact Coordinator receipt before watermark advance."""
    comment = next((item for item in _actions.resolve_issue_comments(issue)
                    if str(item.get("id") or "") == comment_id), None)
    body = _actions.comment_body(comment) if comment else ""
    if not comment or not _actions.is_bot_authored(comment):
        return False
    if not body.lstrip().startswith("RESOLVER:"):
        return False
    # mcp-atlassian re-renders the posted Jira wiki markup to markdown on
    # read (for example it strips the brackets around the watermark line),
    # so exact substring comparison against the posted text can fail.
    # Verify the receipt by parsing the rendering-stable marker lines and
    # comparing the values the publisher wrote.
    expected_run = _actions.RUN_LINE_RE.fullmatch(run_marker.strip())
    expected_watermark = _actions.RESOLVE_WATERMARK_RE.fullmatch(watermark_marker.strip())
    if not expected_run or not expected_watermark:
        return False
    expected_ids = {part for part in expected_watermark.group("ids").split(",") if part}
    found_run = found_watermark = False
    for line in body.splitlines():
        stripped = line.strip()
        run_match = _actions.RUN_LINE_RE.fullmatch(stripped)
        if run_match and run_match.group("hash") == expected_run.group("hash"):
            found_run = True
        watermark_match = _actions.RESOLVE_WATERMARK_RE.fullmatch(stripped)
        if watermark_match and watermark_match.group("time") == expected_watermark.group("time") and (
            {part for part in watermark_match.group("ids").split(",") if part} == expected_ids
        ):
            found_watermark = True
    return bool(found_run and found_watermark)




def _intake_source_line(ticket_key: str, counts: dict, authors: str, per_issue_cap: int) -> str:
    """Render one per-ticket intake line; saturated tickets report R-F6 wording."""
    if counts.get("saturated"):
        return (
            f"- {ticket_key}: more than {per_issue_cap} new, "
            f"latest {counts.get('selected', 0)} processed; authors: {authors}."
        )
    return (
        f"- {ticket_key}: {counts.get('new', 0)} new, latest {counts.get('selected', 0)} processed, "
        f"{counts.get('skipped', 0)} skipped; authors: {authors}."
    )


def resolve_publish(request: dict, config: tuple[str, str, str]) -> dict:
    """Validate and publish one Resolver result, advancing its comment watermark."""
    control = _actions.checked_resolver_control(request["control_key"], config)
    control_key = _actions.key_of(control)
    manifest = request.get("manifest")
    resolution = request.get("resolution")
    if not isinstance(manifest, dict) or not isinstance(resolution, dict):
        raise ValueError("resolve-publish requires the collected manifest and resolution mapping")
    expected_control = manifest.get("control_key")
    if expected_control != control_key or manifest.get("request_comment_id") != str(request.get("request_comment_id") or ""):
        raise ValueError("Resolver manifest does not match this control ticket and request")
    supplied_hash = str(manifest.get("manifest_sha256") or "")
    unhashed = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    actual_hash = hashlib.sha256(json.dumps(
        unhashed, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{64}", supplied_hash) or supplied_hash != actual_hash:
        raise ValueError("Resolver manifest hash is invalid; recollect comments")

    class_errors = _actions.validate_resolver_classifications(manifest, resolution)
    allow_unclassified = request.get("allow_unclassified") is True
    if class_errors and not allow_unclassified:
        return {"status": "retry_required", "errors": class_errors[:30], "manifest_sha256": supplied_hash}
    if any(
        error.startswith("unknown comment IDs:") or "classified more than once" in error
        or "names the wrong ticket" in error or "unknown actions" in error
        for error in class_errors
    ):
        return {"status": "needs_human_review", "errors": class_errors[:30], "manifest_sha256": supplied_hash}
    if allow_unclassified:
        classified_ids = {
            str(item.get("comment_id")) for item in resolution.get("comments", []) if isinstance(item, dict)
        }
        resolution = dict(resolution)
        resolution["comments"] = list(resolution.get("comments", [])) + [
            {"comment_id": str(item.get("comment_id")), "ticket": item.get("ticket"),
             "classification": "informational", "actions": [],
             "note": "Unclassified after one validation retry; needs human review."}
            for item in manifest.get("comments", [])
            if str(item.get("comment_id")) not in classified_ids
        ]
    actions, action_errors = _actions._resolver_action_validation(manifest, resolution)
    triage_verdicts, triage_errors = _actions.validate_resolver_triage_verdicts(manifest, resolution)
    action_errors.extend(triage_errors)
    if any("duplicated" in error or "invalid classification" in error for error in action_errors):
        return {"status": "needs_human_review", "errors": action_errors[:30], "manifest_sha256": supplied_hash}
    comments_in = manifest.get("comments", [])
    if not isinstance(comments_in, list):
        raise ValueError("Resolver manifest comments must be a list")
    manifest_comments = {
        (str(item.get("ticket")), str(item.get("comment_id"))): item
        for item in comments_in if isinstance(item, dict)
    }
    start = datetime.fromisoformat(str(manifest["run_started"]).replace("Z", "+00:00"))
    source_lines = []
    stats = manifest.get("ticket_stats") if isinstance(manifest.get("ticket_stats"), dict) else {}
    per_issue_cap = int(manifest.get("limits", {}).get("per_issue_read_cap", 50))
    source_lines.append(
        f"Scanned {manifest.get('total_selected', 0)} new comments; "
        f"{manifest.get('total_skipped', 0)} were skipped by limits."
    )
    author_counts = {}
    ticket_author_counts = {}
    for item in manifest.get("comments", []):
        if isinstance(item, dict):
            author_class_name = str(item.get("author_class") or "other_bot")
            author_counts[author_class_name] = author_counts.get(author_class_name, 0) + 1
            ticket_counts = ticket_author_counts.setdefault(str(item.get("ticket") or ""), {})
            ticket_counts[author_class_name] = ticket_counts.get(author_class_name, 0) + 1
    source_lines.append(
        "By author: " + ", ".join(
            f"{name} {count}" for name, count in sorted(author_counts.items())
        ) if author_counts else "By author: none"
    )
    for ticket_key, counts in sorted(stats.items()):
        if not isinstance(counts, dict):
            continue
        # Only tickets with new comments get an intake line; zero-activity
        # tickets would bury the summary in noise.
        if not counts.get("new", 0):
            continue
        author_summary = ticket_author_counts.get(ticket_key, {})
        authors = ", ".join(f"{name} {count}" for name, count in sorted(author_summary.items())) or "none"
        source_lines.append(_intake_source_line(ticket_key, counts, authors, per_issue_cap))
    not_processed = [
        ticket_key for ticket_key, counts in sorted(stats.items())
        if isinstance(counts, dict) and counts.get("new", 0) and not counts.get("selected", 0)
    ]
    if not_processed:
        source_lines.append("Tickets not processed: " + ", ".join(not_processed) + ".")
    auto_factual = manifest.get("resolve_settings", {}).get("resolve-answers", "auto-factual") == "auto-factual"
    public_actions = {}
    for index, action in enumerate(actions, start=1):
        recorded_automatically = (
            auto_factual and action.get("type") == "answer"
            and action.get("kind") == "factual" and action.get("confidence") == "high"
            and action.get("application_track") == "direct"
        )
        public_actions[f"R-{index}"] = {
            **action,
            "model_action_id": action["id"],
            "status": "accepted" if recorded_automatically else "proposed",
            **({"answer_record": {
                "question_id": action.get("question"),
                "scope": next((
                    item.get("scope", "epic") for item in manifest.get("open_questions", [])
                    if isinstance(item, dict) and item.get("id") == action.get("question")
                ), "epic"),
                "ticket_ids": next((
                    item.get("ticket_ids", []) for item in manifest.get("open_questions", [])
                    if isinstance(item, dict) and item.get("id") == action.get("question")
                ), []),
                "answer": str(action.get("summary") or action.get("decision") or action.get("proposal") or "").strip()[:500],
                "comment_id": str(next((
                    citation.get("comment_id") for citation in action.get("citations", [])
                    if citation.get("type") == "comment"
                ), "")),
                "ticket": next((
                    citation.get("ticket") for citation in action.get("citations", [])
                    if citation.get("type") == "comment"
                ), None),
                "source_author": next((
                    manifest_comments.get((str(citation.get("ticket")), str(citation.get("comment_id"))), {}).get("author")
                    for citation in action.get("citations", []) if citation.get("type") == "comment"
                ), "unknown"),
                "source": "human_comment" if next((
                    manifest_comments.get((str(citation.get("ticket")), str(citation.get("comment_id"))), {}).get("author_class")
                    for citation in action.get("citations", []) if citation.get("type") == "comment"
                ), None) == "human" else "bot",
            }} if action.get("type") == "answer" else {}),
            **({
                "accepted_by": "Coordinator (auto-factual)",
                "accepted_at": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
            } if recorded_automatically else {}),
        }
    public_id_by_model_id = {
        action["model_action_id"]: public_id for public_id, action in public_actions.items()
    }
    comment_audit = _actions._resolver_comment_audit(manifest, resolution, public_id_by_model_id)
    by_comment_action = {
        str(item.get("comment_id")): item.get("actions", [])
        for item in resolution.get("comments", []) if isinstance(item, dict)
    }
    resolver_state = __import__("resolver_state")
    state_data = resolver_state.read(control_key)
    plan_before_publish = _actions._read_coordinator_plan_state(control)
    previously_parked = (
        _actions.plan_parked_ticket_ids(plan_before_publish.get("plan", {}))
        if isinstance(plan_before_publish, dict) else set()
    )
    runs = dict(state_data.get("runs") or {})
    run = runs.get(supplied_hash, {})
    if run.get("status") == "prepared":
        watermark_range = run.get("watermark_range")
        request_comment_id = str(run.get("request_comment_id") or "")
        if isinstance(watermark_range, dict) and _actions.is_resolver_request_id(request_comment_id):
            try:
                boundary = datetime.fromisoformat(str(watermark_range.get("to") or "").replace("Z", "+00:00"))
                boundary_ids = [
                    str(item) for item in watermark_range.get("boundary_comment_ids", [])
                    if isinstance(item, str) and item.isdigit()
                ]
                watermark_marker = _actions.resolver_watermark_line(boundary, boundary_ids)
            except (TypeError, ValueError):
                watermark_marker = ""
            marker = f"Resolver run: {request_comment_id} {supplied_hash}"
            if watermark_marker:
                recent_control = _actions.get_resolver_issue(
                    control_key, fields="comment", comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
                )
                recovered = next((
                    item for item in reversed(_actions.resolve_issue_comments(recent_control))
                    if marker in _actions.comment_body(item).splitlines()
                    and _actions.verified_resolver_receipt(recent_control, str(item.get("id") or ""), watermark_marker, marker)
                ), None)
            else:
                recovered = None
        else:
            recovered = None
        if recovered is None:
            return {
                "status": "publication_needs_review", "control_key": control_key,
                "manifest_sha256": supplied_hash,
                "reason": "A prior write has no verified Jira comment receipt; inspect the recent Resolver comment before retrying.",
            }
        run = {**run, "status": "published", "published_comment_id": str(recovered.get("id"))}
        runs[supplied_hash] = run
        resolver_state.write(
            control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
            {"control_key": control_key, "runs": runs},
        )
    if run.get("status") == "published":
        pending_direct_ids = [
            action_id for action_id, action in (run.get("actions") or {}).items()
            if isinstance(action, dict) and action.get("status") == "accepted"
            and action.get("application_track") == "direct"
            and action.get("type") in {
                "answer", "park", "unpark", "add_dependency", "remove_dependency", "close",
            }
            and action.get("application_status") != "applied"
        ]
        application_warning = None
        if pending_direct_ids:
            retried_actions = dict(run.get("actions") or {})
            warnings = []
            for apply_action, prefix_args in (
                (_actions.apply_direct_resolver_answers, (supplied_hash, run)),
                (_actions.apply_direct_resolver_parking, (run,)),
                (_actions.apply_direct_resolver_dependencies, (run,)),
                (_actions.apply_direct_resolver_closures, (run,)),
            ):
                retried_actions, warning = apply_action(
                    control, *prefix_args, retried_actions, pending_direct_ids, config,
                )
                if warning:
                    warnings.append(warning)
            application_warning = "; ".join(dict.fromkeys(warnings)) or None
            if retried_actions != run.get("actions"):
                runs[supplied_hash] = {**run, "actions": retried_actions}
                resolver_state.write(
                    control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
                    {"control_key": control_key, "runs": runs},
                )
        after_plan_state = _actions._read_coordinator_plan_state(control)
        currently_parked = (
            _actions.plan_parked_ticket_ids(after_plan_state.get("plan", {}))
            if isinstance(after_plan_state, dict) else previously_parked
        )
        handoff_result = (
            _actions._handoff_newly_unparked(
                control, config,
                _actions.unpark_handoff_candidates(previously_parked, currently_parked, run),
            )
            if run.get("plan_applied") else {"handed_off": [], "failures": [], "skipped": []}
        )
        return {
            "status": "already_published", "control_key": control_key,
            "comment_id": run.get("published_comment_id"), "manifest_sha256": supplied_hash,
            "application_warning": application_warning, "handoff_result": handoff_result,
        }
    selected_comments = comments_in
    if manifest.get("total_cap_hit") and selected_comments:
        latest_selected = max(
            selected_comments,
            key=lambda item: (str(item.get("created") or ""), int(str(item.get("comment_id") or "0"))),
        )
        boundary = datetime.fromisoformat(str(latest_selected["created"]).replace("Z", "+00:00"))
        boundary_ids = [
            str(item["comment_id"]) for item in selected_comments
            if item.get("created") == latest_selected.get("created")
        ]
    else:
        boundary = start
        boundary_ids = []
    watermark_marker = _actions.resolver_watermark_line(boundary, boundary_ids)
    stored_run = {
        **run,
        "status": "prepared",
        "request_comment_id": str(manifest["request_comment_id"]),
        "plan_version": (manifest.get("plan") or {}).get("plan_version"),
        "plan_applied": manifest.get("plan_application_already_applied") is True,
        "parked_ticket_ids_at_publish": sorted(previously_parked),
        "actions": public_actions,
        "comment_audit": comment_audit,
        "triage_verdicts": triage_verdicts,
        "unanswered_questions": list(resolution.get("unanswered_questions") or []),
        "created_at": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "watermark_range": {
            "from": str(manifest.get("watermark") or ""),
            "to": boundary.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "boundary_comment_ids": sorted(boundary_ids, key=int),
        },
    }
    runs[supplied_hash] = stored_run
    runs = dict(sorted(runs.items(), key=lambda item: str(item[1].get("created_at", ""))))
    resolver_state.write(
        control_key, str(manifest["parent_key"]),
        str(value(control, "summary") or control_key),
        {"control_key": control_key, "runs": runs},
    )
    lines = ["RESOLVER: Coordinator update - Comment resolution", "", "**Comment intake**", *source_lines]
    triage_batch = manifest.get("triage_completion")
    if isinstance(triage_batch, dict) and isinstance(triage_batch.get("items"), list):
        items = [item for item in triage_batch["items"] if isinstance(item, dict)]
        done_count = sum(item.get("status") == "done" for item in items)
        timed_out_count = sum(item.get("status") == "timed_out" for item in items)
        lines.extend([
            "", "**Fullsend triage completion**",
            f"Batch {triage_batch.get('batch_id')}: {done_count} done, {timed_out_count} timed out.",
        ])
        no_result = [item for item in items if item.get("status") == "timed_out"]
        if no_result:
            lines.append("No Fullsend triage result: " + ", ".join(str(item.get("ticket")) for item in no_result))
    if triage_verdicts:
        lines.extend(["", "**Triage verdicts**"])
        for verdict in triage_verdicts:
            citation = verdict.get("citation") if isinstance(verdict.get("citation"), dict) else {}
            source_text = (
                f"Fullsend comment {citation.get('comment_id')}"
                if verdict.get("source") == "fullsend"
                else f"Coordinator receipt comment {citation.get('comment_id')}"
            )
            lines.append(
                f"- {verdict.get('key')}: {verdict.get('verdict')} · {verdict.get('reason')} · "
                f"{verdict.get('evidence') or citation.get('quote') or 'No additional evidence'} ({source_text})"
            )
    source_read_errors = manifest.get("read_errors") if isinstance(manifest.get("read_errors"), list) else []
    evidence_warnings = (
        manifest.get("source_context_warnings")
        if isinstance(manifest.get("source_context_warnings"), list) else []
    )
    if source_read_errors or evidence_warnings:
        lines.extend(["", "**Sources that could not be read**"])
        lines.extend(
            f"- {item['ticket']}: {item['error']}" for item in source_read_errors
            if isinstance(item, dict) and item.get("ticket") and item.get("error")
        )
        lines.extend(f"- {str(item)[:300]}" for item in evidence_warnings if isinstance(item, str))
    automatic_actions = [
        (public_id, action) for public_id, action in public_actions.items()
        if action.get("status") == "accepted"
    ]
    lines.extend(["", "**Recorded automatically**"])
    if automatic_actions:
        for public_id, action in automatic_actions:
            citation = next((item for item in action.get("citations", []) if item.get("type") == "comment"), {})
            lines.append(
                f"- {public_id} · {action['type']} · {action.get('ticket', 'unspecified ticket')} · "
                f"source {citation.get('ticket', '?')} comment {citation.get('comment_id', '?')}: "
                f"{str(action.get('summary') or action.get('decision') or action.get('proposal') or 'Verified factual answer').replace(chr(10), ' ')[:300]}"
            )
    else:
        lines.append("None.")
    pending_actions = [
        (public_id, action) for public_id, action in public_actions.items()
        if action.get("status") == "proposed"
    ]
    for heading, track in (("**Direct changes**", "direct"), ("**For the Planner**", "planner")):
        track_actions = [item for item in pending_actions if item[1].get("application_track") == track]
        lines.extend(["", heading])
        if track_actions:
            for public_id, action in track_actions:
                citation = next((item for item in action.get("citations", []) if item.get("type") == "comment"), {})
                lines.append(
                    f"- {public_id} · {action['type']} · {action.get('ticket', 'unspecified ticket')} · "
                    f"source {citation.get('ticket', '?')} comment {citation.get('comment_id', '?')}: "
                    f"{str(action.get('proposal') or action.get('summary') or 'Review proposed action').replace(chr(10), ' ')[:300]}"
                )
        else:
            lines.append("None.")

    escalations = [
        (public_id, action) for public_id, action in public_actions.items()
        if action.get("type") == "escalate"
    ]
    lines.extend(["", "**New questions (proposed escalations)**"])
    if escalations:
        for public_id, action in escalations:
            citation = next((item for item in action.get("citations", []) if item.get("type") == "comment"), {})
            lines.append(
                f"- {public_id} · {action.get('ticket', 'project scope')} · "
                f"source {citation.get('ticket', '?')} comment {citation.get('comment_id', '?')}: "
                f"{str(action.get('proposal') or action.get('summary') or 'Blocking question needs human review').replace(chr(10), ' ')[:300]}"
            )
    else:
        lines.append("None.")

    open_questions = [
        item for item in manifest.get("open_questions", []) if isinstance(item, dict)
    ]
    unanswered_ids = {
        str(item) for item in resolution.get("unanswered_questions", [])
        if isinstance(item, str)
    }
    if unanswered_ids:
        lines.extend(["", "**Questions still unanswered**"])
        for question in open_questions:
            question_id = str(question.get("id") or "")
            if question_id in unanswered_ids:
                ticket_scope = ", ".join(question.get("ticket_ids", [])) if isinstance(question.get("ticket_ids"), list) else ""
                lines.append(
                    f"- {question_id} · {question.get('scope', 'epic')}"
                    f"{f' · {ticket_scope}' if ticket_scope else ''}: "
                    f"{str(question.get('question') or '')[:300]}"
                )

    parked_assessments = {
        str(item.get("key") or item.get("ticket_id") or ""): item
        for item in resolution.get("parked", []) if isinstance(item, dict)
    } if isinstance(resolution.get("parked", []), list) else {}
    current_parked = [
        item for item in manifest.get("parked_tickets", []) if isinstance(item, dict)
    ]
    lines.extend(["", "**Parked tickets**"])
    if current_parked:
        for item in current_parked:
            ticket_key = str(item.get("ticket_id") or item.get("key") or "")
            reasons = item.get("reasons") if isinstance(item.get("reasons"), list) else []
            assessment = parked_assessments.get(ticket_key, {})
            resolved = assessment.get("reasons_resolved", []) if isinstance(assessment, dict) else []
            remaining = assessment.get("reasons_remaining", []) if isinstance(assessment, dict) else []
            if not isinstance(resolved, list):
                resolved = []
            if not isinstance(remaining, list):
                remaining = reasons
            lines.append(
                f"- {ticket_key}: Resolver assessment — resolved: {_actions._parking_reason_text(resolved) if resolved else 'none'}; "
                f"remaining: {_actions._parking_reason_text(remaining) if remaining else 'none'}; "
                f"proposal: {assessment.get('proposal', 'keep') if isinstance(assessment, dict) else 'keep'}."
            )
    else:
        lines.append("None.")
    lines.extend(["", "**Comments needing human review**"])
    classified = {str(item.get("comment_id")): item for item in resolution.get("comments", []) if isinstance(item, dict)}
    informational = [
        (item, classified.get(str(item.get("comment_id")), {}))
        for item in comments_in
        if classified.get(str(item.get("comment_id")), {}).get("classification") in {"informational", "noise"}
    ]
    lines.extend([
        "",
        f"**Informational and noise comments** ({len(informational)})",
    ])
    if informational:
        for source, result in informational[:30]:
            lines.append(
                f"- {source['ticket']} comment {source['comment_id']} ({result.get('classification')}): "
                f"{str(result.get('note') or 'No action proposed').replace(chr(10), ' ')[:180]}"
            )
        if len(informational) > 30:
            lines.append(f"- {len(informational) - 30} more omitted.")
    else:
        lines.append("None.")
    needs_review = []
    for item in comments_in:
        result = classified.get(str(item.get("comment_id")), {})
        if result.get("note", "").startswith("Unclassified") or result.get("classification") == "actionable" and not by_comment_action.get(str(item.get("comment_id"))):
            needs_review.append(item)
    if needs_review:
        lines.extend(f"- {item['ticket']} comment {item['comment_id']} by {item['author']}: needs human review" for item in needs_review)
    else:
        lines.append("None.")
    if action_errors:
        lines.extend(["", "**Dropped or downgraded proposals**"])
        lines.extend(f"- {error}" for error in action_errors[:20])

    if public_actions:
        lines.extend(["", "Reply `/coord accept all` or `/coord accept R-1,R-2` to apply selected proposals."])
    lines.append("Reply `/coord reject R-1 <reason>` to reject a proposal.")
    marker = f"Resolver run: {manifest['request_comment_id']} {supplied_hash}"
    body = "\n".join(lines) + f"\n\n{watermark_marker}\n{marker}"
    result = _actions.call_write("jira_add_comment", {"issue_key": control_key, "comment": body})
    comment_id = str(result.get("id") or "")
    if not comment_id.isdigit():
        raise RuntimeError("Jira did not confirm the Resolver publication comment ID")
    verified_control = _actions.get_resolver_issue(
        control_key, fields="comment", comment_limit=_actions.RESOLVE_COMMENT_LIMIT,
    )
    if not _actions.verified_resolver_receipt(verified_control, comment_id, watermark_marker, marker):
        raise RuntimeError("Resolver publication comment was not verified from Jira; watermark was not advanced")
    stored_run.update({"status": "published", "published_comment_id": comment_id})
    runs[supplied_hash] = stored_run
    resolver_state.write(
        control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
        {"control_key": control_key, "runs": runs},
    )
    direct_answer_ids = [
        action_id for action_id, action in public_actions.items()
        if action.get("status") == "accepted" and action.get("application_track") == "direct"
        and action.get("type") == "answer"
    ]
    application_warning = None
    handoff_result = {"handed_off": [], "failures": [], "skipped": []}
    if direct_answer_ids:
        applied_actions, application_warning = _actions.apply_direct_resolver_answers(
            control, supplied_hash, stored_run, dict(public_actions), direct_answer_ids, config,
        )
        if applied_actions != public_actions:
            stored_run = {**stored_run, "actions": applied_actions}
            runs[supplied_hash] = stored_run
            resolver_state.write(
                control_key, str(manifest["parent_key"]), str(value(control, "summary") or control_key),
                {"control_key": control_key, "runs": runs},
            )
        after_plan_state = _actions._read_coordinator_plan_state(control)
        currently_parked = (
            _actions.plan_parked_ticket_ids(after_plan_state.get("plan", {}))
            if isinstance(after_plan_state, dict) else previously_parked
        )
        if stored_run.get("plan_applied"):
            handoff_result = _actions._handoff_newly_unparked(
                control, config, previously_parked - currently_parked,
            )
    return {
        "status": "published", "control_key": control_key, "comment_id": comment_id,
        "manifest_sha256": supplied_hash, "action_ids": sorted(public_actions),
        "action_errors": action_errors[:30], "watermark": watermark_marker,
        "direct_answer_ids": direct_answer_ids, "application_warning": application_warning,
        "handoff_result": handoff_result,
    }
