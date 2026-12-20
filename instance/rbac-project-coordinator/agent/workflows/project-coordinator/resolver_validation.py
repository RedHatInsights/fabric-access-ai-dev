"""Resolver resolution schema, citation checks and track tagging."""

from __future__ import annotations

import actions as _actions
import re
from pathlib import Path




def _resolver_citation_is_verified(citation: dict, manifest: dict) -> bool:
    """Verify a model citation against the bounded Resolver evidence package."""
    kind = citation.get("type")
    if kind == "jira":
        key = str(citation.get("key") or "")
        keys = {
            str(item.get("key")) for item in manifest.get("ticket_snapshots", [])
            if isinstance(item, dict) and item.get("key")
        }
        keys.update(str(item) for item in manifest.get("jira_documents", []) if isinstance(item, str))
        return key in keys
    if kind == "pr":
        repository = str(citation.get("repository") or "")
        number = str(citation.get("number") or "")
        return any(
            isinstance(item, dict)
            and number == str(item.get("number"))
            and repository in {
                str(item.get("repository") or ""),
                str(item.get("upstream") or ""),
                str(item.get("url") or "").removeprefix("https://github.com/").split("/pull/", 1)[0],
            }
            for item in manifest.get("pull_requests", [])
        )
    if kind == "doc":
        reference = str(citation.get("ref") or "")
        documents = [
            item for field_name in ("project_documents", "review_documents")
            for item in manifest.get(field_name, []) if isinstance(item, dict)
        ]
        return any(reference in {
            str(item.get("url") or ""), str(item.get("path") or ""),
            str(item.get("jira_key") or ""), str(item.get("id") or ""),
        } for item in documents)
    if kind == "path":
        repository = str(citation.get("repository") or "")
        relative = str(citation.get("path") or "")
        if not repository or not relative or relative.startswith("/") or "\\" in relative:
            return False
        if any(part in {"", ".", ".."} for part in relative.split("/")):
            return False
        for snapshot in manifest.get("repository_snapshots", []):
            if not isinstance(snapshot, dict):
                continue
            slug = str(snapshot.get("repo") or "")
            root_value = snapshot.get("path")
            aliases = {slug, slug.rsplit("/", 1)[-1]}
            aliases.update(
                str(item) for item in snapshot.get("repository_names", []) if isinstance(item, str)
            )
            if repository not in aliases and repository not in {
                str(item) for item in snapshot.get("relationships", [])
            }:
                continue
            if not isinstance(root_value, str):
                continue
            try:
                root = Path(root_value).resolve(strict=True)
                target = (root / relative).resolve(strict=True)
                target.relative_to(root)
            except (OSError, RuntimeError, ValueError):
                continue
            if target.is_file():
                return True
        return False
    return False




RESOLVE_ACTION_TYPES = {
    "answer", "unpark", "park", "close", "create", "refine", "add_dependency",
    "remove_dependency", "reroute", "escalate",
}




def _resolver_action_validation(manifest: dict, resolution: dict) -> tuple[list[dict], list[str]]:
    errors = _actions.validate_resolver_classifications(manifest, resolution)
    if any(error.startswith("unknown comment IDs:") for error in errors):
        return [], errors
    if any("was classified more than once" in error or "invalid classification" in error for error in errors):
        return [], errors
    actions = resolution.get("actions") if isinstance(resolution, dict) else None
    if not isinstance(actions, list):
        return [], errors + ["actions must be a list"]
    manifest_comments = {
        (str(item.get("ticket")), str(item.get("comment_id"))): item
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    known_ids = {str(item.get("comment_id")) for item in manifest.get("comments", []) if isinstance(item, dict)}
    references = {
        str(action_id)
        for item in resolution.get("comments", []) if isinstance(item, dict)
        for action_id in item.get("actions", []) if isinstance(action_id, str)
    }
    comment_role = {
        str(item.get("comment_id")): str(item.get("role") or "")
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    action_source_roles: dict[str, set[str]] = {}
    for item in resolution.get("comments", []) if isinstance(resolution, dict) else []:
        if not isinstance(item, dict):
            continue
        role = comment_role.get(str(item.get("comment_id") or ""), "")
        for aid in item.get("actions", []) if isinstance(item.get("actions"), list) else []:
            if isinstance(aid, str):
                action_source_roles.setdefault(aid, set()).add(role)
    parked_reason_types = {
        str(item.get("ticket_id") or item.get("key") or ""): {
            str(reason.get("type")) for reason in item.get("reasons", []) if isinstance(reason, dict)
        }
        for item in manifest.get("parked_tickets", []) if isinstance(item, dict)
    }
    valid = []
    action_ids = set()
    for action in actions:
        if not isinstance(action, dict):
            errors.append("each action must be a mapping")
            continue
        action_id = str(action.get("id") or "")
        if not re.fullmatch(r"A-[1-9][0-9]*", action_id) or action_id in action_ids:
            errors.append(f"action ID is invalid or duplicated: {action_id or '(empty)'}")
            continue
        action_ids.add(action_id)
        if action.get("type") not in _actions.RESOLVE_ACTION_TYPES:
            errors.append(f"{action_id} has an unsupported action type")
            continue
        if action_id not in references:
            errors.append(f"{action_id} is not referenced by a classified comment")
            continue
        citations = action.get("citations")
        if not isinstance(citations, list) or not citations:
            errors.append(f"{action_id} has no verified comment citation and needs human review")
            continue
        verified_citations = []
        has_human_comment = False
        for citation in citations:
            if not isinstance(citation, dict):
                continue
            if citation.get("type") == "comment":
                source = manifest_comments.get((str(citation.get("ticket")), str(citation.get("comment_id"))))
                quote = " ".join(str(citation.get("quote") or "").split())
                body = " ".join(str(source.get("body") or "").split()) if source else ""
                if (
                    source and str(citation.get("comment_id")) in known_ids and quote
                    and len(quote) <= 200 and quote in body
                    and str(citation.get("author") or source.get("author")) == str(source.get("author"))
                ):
                    verified_citations.append(citation)
                    if str(source.get("author_class") or "") == "human":
                        has_human_comment = True
            elif citation.get("type") == "jira":
                if _actions._resolver_citation_is_verified(citation, manifest):
                    verified_citations.append(citation)
            elif citation.get("type") in {"path", "pr", "doc"}:
                if _actions._resolver_citation_is_verified(citation, manifest):
                    verified_citations.append(citation)
            else:
                continue
        if not verified_citations:
            errors.append(f"{action_id} has no valid citation; it will be held for human review")
            continue
        if action.get("kind") not in {None, "factual", "decision"}:
            errors.append(f"{action_id} has an invalid action kind")
            continue
        if action.get("type") in {"add_dependency", "remove_dependency"}:
            ticket_key = str(action.get("ticket") or "")
            blocker_key = str(action.get("blocker") or "")
            snapshot_keys = {
                str(item.get("key")) for item in manifest.get("ticket_snapshots", [])
                if isinstance(item, dict) and item.get("key")
            }
            if (
                not _actions.ISSUE_KEY_RE.fullmatch(ticket_key) or not _actions.ISSUE_KEY_RE.fullmatch(blocker_key)
                or ticket_key == blocker_key or ticket_key not in snapshot_keys or blocker_key not in snapshot_keys
            ):
                errors.append(f"{action_id} dependency edits must name two distinct planned Jira tickets")
                continue
        if action.get("type") == "close":
            close_reason = action.get("close_reason")
            if close_reason not in {"already_done", "duplicate", "obsolete"}:
                errors.append(f"{action_id} has an invalid close reason")
                continue
            if (close_reason == "already_done" and action.get("resolution", "Done") != "Done") or (
                close_reason == "duplicate" and action.get("resolution", "Duplicate") != "Duplicate"
            ) or (close_reason == "obsolete" and action.get("resolution", "Done") != "Done"):
                errors.append(f"{action_id} close reason and resolution do not match")
                continue
            if close_reason == "duplicate":
                duplicate_key = str(action.get("duplicate_of") or "")
                snapshot_keys = {
                    str(item.get("key")) for item in manifest.get("ticket_snapshots", [])
                    if isinstance(item, dict) and item.get("key")
                }
                if not _actions.ISSUE_KEY_RE.fullmatch(duplicate_key) or duplicate_key not in snapshot_keys:
                    errors.append(f"{action_id} duplicate closure must identify another ticket in the plan")
                    continue
        if action.get("type") == "answer":
            open_questions = {
                str(item.get("id")): item for item in manifest.get("open_questions", [])
                if isinstance(item, dict) and item.get("id")
            }
            if action.get("question") not in open_questions:
                errors.append(f"{action_id} must answer a currently open question")
                continue
            if not str(action.get("summary") or action.get("decision") or action.get("proposal") or "").strip():
                errors.append(f"{action_id} needs a concise answer summary")
                continue
        # R-H5: a comment on the Epic always yields a decision, enforced by the
        # source role rather than relying on the subagent prompt.
        if "epic" in action_source_roles.get(action_id, set()):
            action = {**action, "kind": "decision"}
        # D1 / R-H4: a factual answer is auto-recorded only when its key citation
        # is a verified human comment; code/PR/doc/bot-backed answers become
        # decisions (published as R-N recommendations needing /coord accept).
        if action.get("type") == "answer" and action.get("kind") == "factual" and (
            action.get("confidence") != "high" or not has_human_comment
        ):
            action = {**action, "kind": "decision"}
        action_type = action.get("type")
        direct_close = action_type == "close" and action.get("close_reason") in {"already_done", "duplicate"}
        answer_question = next((
            item for item in manifest.get("open_questions", [])
            if isinstance(item, dict) and item.get("id") == action.get("question")
        ), {}) if action_type == "answer" else {}
        # D2 / R-K1 / R-K4: unparking for a question reason runs the incremental
        # planner track; every other unpark reason stays on the direct track and
        # restores the planned lane.
        question_unpark = action_type == "unpark" and "question" in parked_reason_types.get(
            str(action.get("ticket") or ""), set()
        )
        track = "direct" if (
            (action_type == "answer" and answer_question.get("scope", "epic") == "tickets")
            or action_type in {"park", "add_dependency", "remove_dependency"}
            or (action_type == "unpark" and not question_unpark)
            or direct_close
        ) else "planner"
        valid.append({**action, "application_track": track, "citations": verified_citations})
    return valid, errors




def _resolver_comment_audit(
    manifest: dict, resolution: dict, public_action_ids: dict[str, str] | None = None,
) -> list[dict]:
    """Persist the exact classification and source identity for every intake comment."""
    comments = {
        str(item.get("comment_id")): item
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    classified = {
        str(item.get("comment_id")): item
        for item in resolution.get("comments", []) if isinstance(item, dict)
    }
    if set(comments) != set(classified):
        raise ValueError("Resolver classifications must cover every collected comment exactly once")
    audit = []
    for comment_id, source in comments.items():
        result = classified[comment_id]
        if str(result.get("ticket") or "") != str(source.get("ticket") or ""):
            raise ValueError(f"Resolver classification for comment {comment_id} names the wrong ticket")
        action_ids = result.get("actions") if isinstance(result.get("actions"), list) else []
        audit.append({
            "ticket": str(source.get("ticket") or ""),
            "comment_id": comment_id,
            "author": str(source.get("author") or "unknown")[:200],
            "author_id": str(source.get("author_id") or "")[:200],
            "author_class": str(source.get("author_class") or "other_bot"),
            "created": str(source.get("created") or ""),
            "classification": str(result.get("classification") or ""),
            "note": str(result.get("note") or "")[:500],
            "action_ids": sorted({str(item) for item in action_ids if isinstance(item, str)}),
            "recommendation_ids": sorted({
                public_action_ids[item] for item in action_ids
                if isinstance(item, str) and item in (public_action_ids or {})
            }),
            "question_ids": sorted({str(item) for item in source.get("question_ids", []) if isinstance(item, str)}),
            "jira_keys": sorted({str(item) for item in source.get("jira_keys", []) if isinstance(item, str)}),
        })
    return audit




def validate_resolver_triage_verdicts(manifest: dict, resolution: dict) -> tuple[list[dict], list[str]]:
    """Keep built-in receipts intact and accept only quoted Fullsend verdicts."""
    errors: list[str] = []
    result = [
        item for item in manifest.get("triage_verdicts", [])
        if isinstance(item, dict) and item.get("source") == "builtin"
    ]
    comments = {
        (str(item.get("ticket")), str(item.get("comment_id"))): item
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    known_keys = {
        str(item.get("id")) for item in (manifest.get("plan") or {}).get("tickets", [])
        if isinstance(item, dict) and item.get("id")
    } if isinstance(manifest.get("plan"), dict) else set()
    raw = resolution.get("triage_verdicts", []) if isinstance(resolution, dict) else []
    if not isinstance(raw, list):
        return result, ["triage_verdicts must be a list"]
    seen = {(str(item.get("key")), item.get("source")) for item in result}
    for item in raw:
        if not isinstance(item, dict):
            errors.append("a triage verdict is not a mapping")
            continue
        key = str(item.get("key") or item.get("ticket") or "")
        verdict = item.get("verdict")
        source_kind = item.get("source")
        reason = str(item.get("reason") or "").strip()
        evidence = str(item.get("evidence") or "").strip()
        citation = item.get("citation")
        if key not in known_keys or verdict not in {"ready", "clarify", "split", "close"} or not reason:
            errors.append(f"triage verdict for {key or '(unknown)'} has invalid ticket, outcome, or reason")
            continue
        if verdict == "close" and reason not in {"already_done", "duplicate", "obsolete"}:
            errors.append(f"close triage verdict for {key} needs an allowed close reason")
            continue
        if source_kind == "builtin":
            if any(
                prior.get("key") == key and prior.get("verdict") == verdict
                and prior.get("reason") == reason for prior in result
            ):
                continue
            errors.append(f"built-in triage verdict for {key} does not match its recorded receipt")
            continue
        if source_kind != "fullsend" or item.get("extracted") is not True or not isinstance(citation, dict):
            errors.append(f"triage verdict for {key} has an unsupported source or extraction marker")
            continue
        cited_ticket = str(citation.get("ticket") or key)
        comment_id = str(citation.get("comment_id") or "")
        source = comments.get((cited_ticket, comment_id))
        quote = " ".join(str(citation.get("quote") or "").split())
        body = " ".join(str(source.get("body") or "").split()) if source else ""
        if (
            cited_ticket != key or not source or source.get("author_class") != "triage"
            or not comment_id.isdigit() or not quote or len(quote) > 200 or quote not in body
        ):
            errors.append(f"Fullsend triage verdict for {key} has no verified quoted Fullsend comment")
            continue
        if (key, source_kind) in seen:
            errors.append(f"duplicate Fullsend triage verdict for {key}")
            continue
        result.append({
            "key": key, "verdict": verdict, "reason": reason[:300],
            "evidence": evidence[:500], "source": "fullsend", "extracted": True,
            "citation": {"ticket": cited_ticket, "comment_id": comment_id, "quote": quote},
        })
        seen.add((key, source_kind))
    return result, errors
