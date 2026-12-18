"""Validate untrusted resolver classifications and their cited evidence."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

ACTION_ID = re.compile(r"A-[1-9][0-9]*\Z")
ACTION_TYPES = {
    "answer", "unpark", "park", "close", "create", "refine", "add_dependency",
    "remove_dependency", "reroute", "escalate",
}
DIRECT_TYPES = {"answer", "unpark", "park", "add_dependency", "remove_dependency"}


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _path_exists(manifest: dict, citation: dict) -> bool:
    repository = citation.get("repository")
    relative = citation.get("path")
    if not isinstance(repository, str) or not isinstance(relative, str) or not relative:
        return False
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        return False
    for checkout in manifest.get("repo_checkouts", []):
        if not isinstance(checkout, dict) or str(checkout.get("repo") or "").rstrip("/").split("/")[-1] != repository:
            continue
        if not isinstance(checkout.get("path"), str) or not checkout["path"]:
            continue
        root = Path(checkout["path"]).resolve()
        candidate = (root / path).resolve()
        if candidate.is_relative_to(root) and candidate.exists():
            return True
    return False


def validate_resolution(
    manifest: dict,
    resolution: dict,
    *,
    jira_exists: Callable[[str], bool],
    pr_exists: Callable[[str, int], bool],
    direct_close_verified: Callable[[dict], bool] | None = None,
    unpark_verified: Callable[[dict], tuple[bool, str]] | None = None,
    allow_unclassified: bool = False,
) -> dict:
    """Return validated classifications and actions, with rejected citations reported."""
    errors = []
    comments = {str(item["comment_id"]): item for item in manifest.get("comments", [])}
    evidence_comments = dict(comments)
    builtin_ids = set()
    for verdict in manifest.get("builtin_triage_verdicts", []):
        citation = verdict.get("citation") or {}
        ident = str(citation.get("comment_id") or "")
        if not ident or ident in comments:
            continue
        builtin_ids.add(ident)
        previous = evidence_comments.get(ident)
        body = verdict.get("receipt_body") or ""
        if previous:
            previous["body"] += "\n" + body
        else:
            evidence_comments[ident] = {"ticket": citation.get("ticket"), "comment_id": ident,
                                        "author": "Coordinator", "author_class": "triage", "body": body}
    classifications = resolution.get("comments") if isinstance(resolution, dict) else None
    actions = resolution.get("actions") if isinstance(resolution, dict) else None
    if not isinstance(classifications, list) or not isinstance(actions, list):
        return {"status": "invalid", "errors": ["Resolution requires comments and actions lists"]}
    if not isinstance(resolution.get("triage_verdicts", []), list):
        return {"status": "invalid", "errors": ["Triage verdicts must be a list"]}
    classified = {}
    for item in classifications:
        if not isinstance(item, dict):
            errors.append("Each classification must be a mapping")
            continue
        ident = str(item.get("comment_id") or "")
        if ident not in comments or ident in classified:
            errors.append(f"Unknown or duplicate comment classification {ident}")
            continue
        if item.get("ticket") != comments[ident]["ticket"]:
            errors.append(f"Comment {ident} is attributed to the wrong ticket")
        category = item.get("classification")
        refs = item.get("actions")
        if not isinstance(category, str) or category not in {"actionable", "informational", "noise"} or not isinstance(refs, list):
            errors.append(f"Comment {ident} has an invalid classification")
        elif category == "actionable" and not refs:
            errors.append(f"Actionable comment {ident} needs an action")
        elif category != "actionable" and (refs or not _text(item.get("note"))):
            errors.append(f"Comment {ident} needs a note and no actions")
        classified[ident] = item
    missing = sorted(set(comments) - set(classified), key=int)
    if missing:
        if allow_unclassified:
            for ident in missing:
                classified[ident] = {"comment_id": ident, "ticket": comments[ident]["ticket"],
                                     "classification": "informational", "actions": [],
                                     "note": "Needs human review: comment was not classified"}
        else:
            errors.append("Comments not classified: " + ", ".join(missing))

    by_action = {}
    for action in actions:
        if not isinstance(action, dict):
            errors.append("Each resolver action must be a mapping")
            continue
        ident = str(action.get("id") or "")
        if not ACTION_ID.fullmatch(ident) or ident in by_action:
            errors.append(f"Invalid or duplicate resolver action {ident}")
            continue
        action_type, kind, confidence = action.get("type"), action.get("kind"), action.get("confidence")
        if (not isinstance(action_type, str) or action_type not in ACTION_TYPES
                or not isinstance(kind, str) or kind not in {"factual", "decision"}
                or not isinstance(confidence, str) or confidence not in {"high", "medium", "low"}
                or not _text(action.get("proposal")) or not action.get("ticket")):
            errors.append(f"Resolver action {ident} is missing required fields")
        if action_type == "close" and action.get("close_reason") not in {"already_done", "duplicate", "obsolete"}:
            errors.append(f"Resolver action {ident} needs a supported close reason")
        if action_type == "close" and action.get("close_reason") == "duplicate" and not action.get("duplicate_of"):
            errors.append(f"Resolver action {ident} needs duplicate_of")
        by_action[ident] = action
    for ident, item in classified.items():
        for action_id in item.get("actions", []) if isinstance(item.get("actions"), list) else []:
            if not isinstance(action_id, str) or action_id not in by_action:
                errors.append(f"Comment {ident} references unknown action {action_id}")
    referenced = {
        action_id for item in classified.values()
        for action_id in (item.get("actions") if isinstance(item.get("actions"), list) else [])
        if isinstance(action_id, str)
    }
    for ident in by_action.keys() - referenced:
        citations = by_action[ident].get("citations")
        if not any(isinstance(citation, dict) and citation.get("type") == "comment"
                   and str(citation.get("comment_id") or "") in builtin_ids
                   for citation in (citations if isinstance(citations, list) else [])):
            errors.append(f"Resolver action {ident} is not linked to a classified comment or built-in triage receipt")
    if errors:
        return {"status": "invalid", "errors": errors, "unclassified": missing}

    questions = {str(item.get("id")): item for item in manifest.get("planner_plan", {}).get("questions", [])
                 if isinstance(item, dict)}
    docs = {str(value)
            for item in [*manifest.get("review_documents", []), *manifest.get("project_documents", [])]
            if isinstance(item, dict) for value in (item.get("url"), item.get("path")) if value}
    verified_actions = []
    dropped = []
    rejected_citations = []
    for ident, raw in by_action.items():
        action = dict(raw)
        valid_citations = []
        for citation in action.get("citations", []) if isinstance(action.get("citations"), list) else []:
            if not isinstance(citation, dict):
                continue
            kind = citation.get("type")
            valid = False
            if kind == "comment":
                comment = evidence_comments.get(str(citation.get("comment_id") or ""))
                quote = citation.get("quote")
                original_body = comment["body"].removesuffix("\n[Comment truncated]") if comment else ""
                valid = bool(comment and citation.get("ticket") == comment["ticket"]
                             and isinstance(quote, str) and 0 < len(quote) <= 200
                             and _text(quote) and _text(quote) in _text(original_body)
                             and ("author" not in citation or citation["author"] == comment.get("author")))
            elif kind == "path":
                valid = _path_exists(manifest, citation)
            elif kind == "jira":
                key = citation.get("key")
                valid = isinstance(key, str) and bool(re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", key)) and jira_exists(key)
            elif kind == "pr":
                repo, number = citation.get("repository"), citation.get("number")
                valid = isinstance(repo, str) and type(number) is int and number > 0 and pr_exists(repo, number)
            elif kind == "doc":
                valid = isinstance(citation.get("ref"), str) and citation["ref"] in docs
            if valid:
                valid_citations.append({**citation, **({"author": comment.get("author", "")} if kind == "comment" else {})})
            else:
                rejected_citations.append({"action": ident, "type": str(kind or "unknown"), "reason": "Citation could not be verified"})
        if not valid_citations:
            dropped.append({"action": ident, "reason": "No citation could be verified"})
            continue
        action["citations"] = valid_citations
        if action["type"] == "unpark":
            verified, reason = unpark_verified(action) if unpark_verified else (False, "Parking reasons were not verified")
            if not verified:
                dropped.append({"action": ident, "reason": reason or "Parking reasons are not resolved"})
                continue
        if action["type"] == "answer":
            question = questions.get(str(action.get("question") or ""))
            if not question:
                dropped.append({"action": ident, "reason": "Answer does not reference an open question"})
                continue
            if (action["kind"] == "factual" and (action["confidence"] != "high"
                    or question.get("scope", "epic") == "epic")):
                action["kind"] = "decision"
        elif action["type"] in {"create", "refine", "reroute", "escalate"} or (
            action["type"] == "close" and action.get("close_reason") == "obsolete"
        ):
            action["kind"] = "decision"
        action["source_comment_ids"] = sorted(
            (comment_id for comment_id, item in classified.items() if ident in item.get("actions", [])), key=int,
        )
        action["track"] = "direct" if action["type"] in DIRECT_TYPES else "planner"
        if (action["type"] == "close" and action.get("close_reason") in {"already_done", "duplicate"}
                and direct_close_verified is not None and direct_close_verified(action)):
            action["track"] = "direct"
        verified_actions.append(action)
    builtin = {item.get("key"): item for item in manifest.get("builtin_triage_verdicts", []) if isinstance(item, dict)}
    triage_verdicts = []
    triage_rejected = []
    seen_verdicts = set()
    for item in resolution.get("triage_verdicts", []):
        if not isinstance(item, dict):
            triage_rejected.append({"reason": "Triage verdict is not an object"})
            continue
        key, verdict, source, citation = item.get("key"), item.get("verdict"), item.get("source"), item.get("citation")
        valid = (isinstance(key, str) and isinstance(verdict, str)
                 and verdict in {"ready", "clarify", "split", "close"}
                 and isinstance(source, str) and source in {"builtin", "fullsend"}
                 and isinstance(item.get("reason"), str) and bool(item["reason"].strip())
                 and isinstance(citation, dict) and citation.get("type") == "comment")
        comment = evidence_comments.get(str(citation.get("comment_id") or "")) if isinstance(citation, dict) else None
        quote = citation.get("quote") if isinstance(citation, dict) else None
        valid = bool(valid and comment and citation.get("ticket") == comment["ticket"]
                     and isinstance(quote, str) and 0 < len(quote) <= 200 and _text(quote)
                     and _text(quote) in _text(comment["body"]))
        if valid and source == "fullsend":
            valid = (comment.get("author_class") == "triage" and comment["ticket"] == key
                     and str(citation["comment_id"]) in comments and bool(manifest.get("fullsend_account_id"))
                     and comment.get("author_id") == manifest.get("fullsend_account_id"))
        elif valid:
            trusted = builtin.get(key) or {}
            valid = trusted.get("verdict") == verdict and str((trusted.get("citation") or {}).get("comment_id")) == str(citation["comment_id"])
        if valid and verdict == "close":
            valid = isinstance(item.get("close_reason"), str) and item["close_reason"] in {"already_done", "duplicate", "obsolete"}
            if valid and source == "builtin":
                valid = str((builtin.get(key) or {}).get("reason") or "").startswith(item["close_reason"] + ": ")
        if not valid or (key, source) in seen_verdicts:
            triage_rejected.append({"key": str(key or ""), "reason": "Triage verdict or its citation could not be verified"})
            continue
        seen_verdicts.add((key, source))
        triage_verdicts.append({**item, "extracted": source == "fullsend",
                                "citation": {**citation, "author": comment.get("author", "")}})
    for key, item in builtin.items():
        if (key, "builtin") not in seen_verdicts:
            fallback = {"key": key, "verdict": item["verdict"], "reason": item["reason"],
                        "source": "builtin", "extracted": False, "citation": item["citation"]}
            if item["verdict"] == "close":
                fallback["close_reason"] = item["reason"].split(":", 1)[0]
            triage_verdicts.append(fallback)
    fullsend_without_verdict = [ident for ident, comment in comments.items()
                               if comment.get("author_class") == "triage"
                               and not any(str(item["citation"].get("comment_id") or "") == ident
                                           for item in triage_verdicts if item.get("source") == "fullsend")]
    return {"status": "valid", "comments": list(classified.values()), "actions": verified_actions,
            "dropped": dropped, "rejected_citations": rejected_citations,
            "unclassified": missing,
            "unanswered_questions": resolution.get("unanswered_questions", []),
            "parked": resolution.get("parked", []), "triage_verdicts": triage_verdicts,
            "triage_rejected": triage_rejected, "fullsend_without_verdict": fullsend_without_verdict}
