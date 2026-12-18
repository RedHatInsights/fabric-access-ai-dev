"""Render a resolver receipt from verified input and validated proposals.

The report is deliberately a pure function. Saving the record and verifying
the Jira receipt are separate operations so a failed write cannot be mistaken
for an accepted action.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy


def _line(value: object, limit: int = 500) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def prepare_report(manifest: dict, validation: dict) -> dict:
    """Assign stable receipt IDs and render only deterministically checked data."""
    if validation.get("status") != "valid":
        raise ValueError("A resolver report requires a valid classification")
    settings = manifest["settings"]
    comments = {str(comment["comment_id"]): comment for comment in manifest["comments"]}
    classes = Counter(item.get("classification") for item in validation["comments"])
    authors = Counter(comment.get("author_class") for comment in comments.values())
    lines = ["RESOLVER:", "", "Comment intake:"]
    lines.append("- " + ", ".join(f"{kind}: {authors.get(kind, 0)}" for kind in
                                  ("human", "triage", "review", "other_bot")))
    for count in manifest["counts"]:
        note = (f"- {_line(count.get('ticket'), 40)}: {count.get('new_in_page', 0)} new in the checked history, "
                f"{count.get('processed', 0)} processed, {count.get('skipped_in_page', 0)} skipped")
        if count.get("older_unchecked"):
            note += "; older comments were not checked"
        lines.append(note + ".")
    if manifest.get("unprocessed_tickets"):
        lines.append("- Not processed: " + ", ".join(_line(key, 40) for key in manifest["unprocessed_tickets"]) + ".")
    lines.append("- " + ", ".join(f"{kind}: {classes.get(kind, 0)}" for kind in
                                  ("actionable", "informational", "noise")))

    records = []
    automatic, direct, planner = [], [], []
    next_id = 1
    for original in validation["actions"]:
        action = deepcopy(original)
        auto = (action["type"] == "answer" and action["kind"] == "factual"
                and settings.get("answers") == "auto-factual")
        if auto:
            action["acceptance"] = "automatic"
            comment_citations = [citation for citation in action.get("citations", []) if citation.get("type") == "comment"]
            source = comments.get(str(comment_citations[0].get("comment_id"))) if comment_citations else None
            source_id = (str(source["comment_id"]) if source else str(comment_citations[0].get("comment_id") or "")
                         if comment_citations else str((action.get("source_comment_ids") or [""])[0]))
            action["answer_record"] = {
                "question_id": action.get("question"), "answer": action["proposal"],
                "source": "human_comment" if source and source.get("author_class") == "human" else "bot",
                "source_comment_id": source_id,
                "source_author": source.get("author", "") if source else "",
                "plan_version": manifest.get("planner_plan", {}).get("plan_version"),
            }
            automatic.append(action)
        else:
            action["receipt_id"] = f"R-{next_id}"
            next_id += 1
            action["acceptance"] = "pending"
            (direct if action["track"] == "direct" else planner).append(action)
        records.append(action)

    def describe(action: dict) -> str:
        ident = action.get("receipt_id") or action["id"]
        source_ids = action.get("source_comment_ids", [])
        sources = []
        for comment_id in source_ids:
            comment = comments.get(str(comment_id))
            if comment:
                sources.append(f"{_line(comment['ticket'], 40)} comment {comment_id} by {_line(comment.get('author'), 100) or 'unknown'}")
        citations = []
        for citation in action.get("citations", []):
            kind = citation.get("type")
            if kind == "comment":
                citations.append(f"{_line(citation.get('ticket'), 40)} comment {_line(citation.get('comment_id'), 30)} by {_line(citation.get('author'), 100) or 'unknown'}: “{_line(citation.get('quote'), 200)}”")
            elif kind == "path":
                citations.append(f"{_line(citation.get('repository'), 100)}/{_line(citation.get('path'), 200)}")
            elif kind == "jira":
                citations.append(_line(citation.get("key"), 40))
            elif kind == "pr":
                citations.append(f"{_line(citation.get('repository'), 100)} PR #{citation.get('number')}")
            elif kind == "doc":
                citations.append(_line(citation.get("ref"), 250))
        suffix = "; ".join([*sources, *citations])
        question = f" · {_line(action['question'], 40)}" if action.get("question") else ""
        return f"- {ident} · {_line(action['type'], 40)}{question} · {_line(action['ticket'], 40)}: {_line(action['proposal'])}" + (f" ({suffix})" if suffix else "")

    for heading, actions in (("Recorded automatically", automatic), ("Direct changes", direct), ("For the planner", planner)):
        lines.extend(["", heading + ":"])
        lines.extend(describe(action) for action in actions)
        if not actions:
            lines.append("- None.")
    if validation.get("dropped"):
        lines.extend(["", "Needs human review:"])
        for item in validation["dropped"]:
            lines.append(f"- {_line(item.get('action'), 30)}: {_line(item.get('reason'))}")
    if validation.get("unclassified"):
        lines.extend(["", "Unclassified comments needing human review:"])
        for ident in validation["unclassified"]:
            item = comments.get(str(ident))
            if item:
                lines.append(f"- {_line(item['ticket'], 40)} comment {_line(ident, 30)} by {_line(item.get('author'), 100) or 'unknown'}")
    if manifest.get("builtin_triage_verdicts"):
        lines.extend(["", "Built-in triage verdicts:"])
        for verdict in manifest["builtin_triage_verdicts"]:
            citation = verdict["citation"]
            lines.append(f"- {_line(verdict['key'], 40)} · {_line(verdict['verdict'], 30)}: "
                         f"{_line(verdict['reason'], 300)} · {_line(verdict['evidence'], 300)} "
                         f"(Coordinator comment {_line(citation['comment_id'], 30)})")
    fullsend_verdicts = [entry for entry in validation.get("triage_verdicts", []) if entry.get("source") == "fullsend"]
    if fullsend_verdicts:
        lines.extend(["", "Fullsend triage verdicts:"])
        for verdict in fullsend_verdicts:
            citation = verdict["citation"]
            lines.append(f"- {_line(verdict['key'], 40)} · {_line(verdict['verdict'], 30)}: {_line(verdict['reason'], 300)} "
                         f"(comment {_line(citation.get('comment_id'), 30)} by {_line(citation.get('author'), 100) or 'unknown'})")
    if validation.get("fullsend_without_verdict") or validation.get("triage_rejected"):
        lines.extend(["", "Triage input needing review:"])
        for ident in validation.get("fullsend_without_verdict", []):
            item = comments.get(str(ident))
            if item:
                lines.append(f"- {_line(item['ticket'], 40)} comment {_line(ident, 30)}: no verified verdict extracted")
        for item in validation.get("triage_rejected", []):
            lines.append(f"- {_line(item.get('key'), 40) or 'Triage verdict'}: {_line(item.get('reason'), 300)}")
    parked = manifest.get("planner_plan", {}).get("parking") or []
    if parked:
        lines.extend(["", "Parked tickets:"])
        for entry in parked:
            reason_names = ", ".join(_line(reason.get("type"), 50) for reason in entry.get("reasons", []) if isinstance(reason, dict))
            lines.append(f"- {_line(entry.get('key'), 40)}: {reason_names or 'reasons unavailable'}")
    if manifest.get("fullsend_batches"):
        lines.extend(["", "Fullsend triage progress:"])
        for batch in manifest["fullsend_batches"]:
            counts = Counter(ticket.get("status") for ticket in batch.get("tickets", []))
            lines.append(f"- Request {_line(batch.get('request_comment_id'), 30)}: "
                         + ", ".join(f"{kind} {counts.get(kind, 0)}" for kind in
                                     ("done", "in_progress", "timed_out", "not_queued")))
            for ticket in batch.get("tickets", []):
                if ticket.get("status") != "done":
                    lines.append(f"  - {_line(ticket.get('key'), 40)}: {_line(ticket.get('status'), 30)}")
    if direct or planner:
        lines.extend(["", "Use /coord accept R-1 or /coord reject R-1 <reason> to review a proposal."])
    marker = manifest["next_watermark"]
    lines.extend(["", f"[resolve-watermark: {marker['time']} · last-ids: {','.join(marker['last_ids'])}]"])
    return {"body": "\n".join(lines), "actions": records,
            "plan_version": manifest.get("planner_plan", {}).get("plan_version"),
            "comments": deepcopy(validation["comments"]), "watermark": deepcopy(marker)}
