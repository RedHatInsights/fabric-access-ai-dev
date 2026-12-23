"""Deterministic comment intake and validation for Coordinator resolve runs."""

from __future__ import annotations

import re
from datetime import datetime, timezone

WATERMARK_RE = re.compile(
    # Brackets are optional and whitespace is tolerant: mcp-atlassian
    # re-renders posted Jira wiki markup to markdown and strips the
    # brackets from the watermark line (leaving a trailing space), so the
    # raw (preflight) and rendered (mcp) forms must both parse.
    r"^\[?resolve-watermark: (?P<time>\d{4}-\d{2}-\d{2}T[^ ]+) · last-ids:\s*(?P<ids>[0-9,]*)\]?\s*$"
)
RUN_LINE_RE = re.compile(r"^Resolver run: \S+ (?P<hash>[0-9a-f]{64})$")
JIRA_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9_]*-[1-9][0-9]*\b")
QUESTION_RE = re.compile(r"\bQ-[1-9][0-9]*\b", re.IGNORECASE)
RESOLVE_COMMAND_RE = re.compile(
    r"/coord[ \t]+resolve(?:[ \t]+([A-Z][A-Z0-9_]*-[1-9][0-9]*)[ \t]+all)?",
    re.IGNORECASE,
)
COORD_COMMAND_RE = re.compile(r"/coord[ \t]+[a-z][a-z0-9-]*(?:[ \t].*)?", re.IGNORECASE)
ACCEPT_COMMAND_RE = re.compile(r"/coord[ \t]+accept[ \t]+(all|R-[1-9][0-9]*(?:[ \t]*,[ \t]*R-[1-9][0-9]*)*)", re.IGNORECASE)
REJECT_COMMAND_RE = re.compile(r"/coord[ \t]+reject[ \t]+(R-[1-9][0-9]*)[ \t]+(.{1,500})", re.IGNORECASE | re.DOTALL)
DEFAULT_LIMITS = {"control": 30, "epic": 20, "child": 10, "external": 5, "total": 100}
MAX_COMMENTS_PER_ISSUE = 50
MAX_COMMENT_BODY = 4000
RESOLVER_REQUEST_ID_RE = re.compile(
    r"(?:[1-9][0-9]*|auto-(?:unblock|comments|triage)-[0-9a-f]{20})\Z"
)


def valid_request_id(value: object) -> bool:
    return isinstance(value, str) and RESOLVER_REQUEST_ID_RE.fullmatch(value) is not None


def comment_time(comment: dict) -> datetime | None:
    raw = comment.get("created") or comment.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def issue_comments(issue: dict) -> list[dict]:
    direct = issue.get("comments")
    if isinstance(direct, list):
        return direct
    nested = issue.get("fields") if isinstance(issue.get("fields"), dict) else issue
    field = nested.get("comment") if isinstance(nested, dict) else None
    return list(field.get("comments") or []) if isinstance(field, dict) else []


def parse_watermark(comments: list[dict], *, is_bot_authored, comment_body) -> tuple[datetime | None, set[str]]:
    """Read the latest verified RESOLVER watermark from a bounded control history."""
    for item in reversed(comments):
        if not is_bot_authored(item):
            continue
        body = comment_body(item).strip()
        if not body.startswith("RESOLVER:"):
            continue
        for line in body.splitlines():
            match = WATERMARK_RE.fullmatch(line.strip())
            if not match:
                continue
            try:
                boundary = datetime.fromisoformat(match["time"].replace("Z", "+00:00"))
            except ValueError:
                continue
            if boundary.tzinfo is None:
                continue
            ids = {part for part in match["ids"].split(",") if part}
            if any(not part.isdigit() for part in ids):
                continue
            return boundary.astimezone(timezone.utc), ids
    return None, set()


def watermark_line(boundary: datetime, ids: list[str]) -> str:
    if boundary.tzinfo is None:
        raise ValueError("Resolve watermark must be timezone-aware")
    # Preserve Jira's milliseconds so comments created during a scan remain
    # newer than the published watermark.
    stamp = boundary.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    values = sorted({item for item in ids if isinstance(item, str) and item.isdigit()}, key=int)
    return f"[resolve-watermark: {stamp} · last-ids: {','.join(values)}]"


def truncate_body(body: str) -> str:
    if len(body) <= MAX_COMMENT_BODY:
        return body
    return body[: MAX_COMMENT_BODY - 24].rstrip() + "\n[comment truncated]"


def author_class(comment: dict, catalog: dict) -> str:
    """Classify authors using Jira identity metadata and configured route names."""
    author = comment.get("author") if isinstance(comment, dict) else None
    if not isinstance(author, dict):
        return "other_bot"
    identity = " ".join(str(author.get(key) or "") for key in (
        "accountId", "account_id", "name", "key", "displayName", "display_name", "emailAddress",
    )).casefold()
    account_type = str(author.get("accountType") or author.get("account_type") or "").casefold()
    agents = catalog.get("agents") if isinstance(catalog, dict) else {}
    routed_names = {
        name.casefold() for name, item in (agents.items() if isinstance(agents, dict) else [])
        if isinstance(item, dict) and item.get("role") in {"triage", "reviewer"}
    }
    if any(name and name in identity for name in routed_names):
        role = next((
            item.get("role") for name, item in agents.items()
            if isinstance(item, dict) and item.get("role") in {"triage", "reviewer"}
            and name.casefold() in identity
        ), None)
        return "triage" if role == "triage" else "review"
    if "triage" in identity or "fullsend" in identity:
        return "triage"
    if "review" in identity or "reviewer" in identity:
        return "review"
    if account_type in {"app", "bot", "addon"} or "bot" in identity:
        return "other_bot"
    return "human"


def comment_author_identity(comment: dict) -> str:
    """Return Jira author fields used to verify configured bot hints."""
    author = comment.get("author") if isinstance(comment, dict) else None
    author = author if isinstance(author, dict) else {}
    values = [
        comment.get("authorName"), comment.get("author_name"),
        comment.get("authorId"), comment.get("author_id"),
        author.get("accountId"), author.get("account_id"), author.get("displayName"),
        author.get("display_name"), author.get("name"), author.get("key"),
        author.get("emailAddress"),
    ] if isinstance(comment, dict) else []
    return " ".join(str(value) for value in values if isinstance(value, str)).casefold()


def is_resolver_input(comment: dict, *, is_own_comment, comment_body) -> bool:
    body = comment_body(comment).strip()
    if not body or is_own_comment(comment):
        return False
    if COORD_COMMAND_RE.fullmatch(body.splitlines()[0].strip()):
        return False
    if body.startswith("RESOLVER:") or body.startswith("COORDINATOR: Coordinator update -"):
        return False
    return True


def collect_manifest_comments(
    sources: list[dict],
    *,
    watermark: datetime,
    boundary_ids: set[str],
    run_started: datetime,
    limits: dict[str, int] | None = None,
    is_own_comment,
    comment_body,
    catalog: dict,
    unlimited_ticket: str | None = None,
) -> dict:
    """Apply per-ticket and total caps, taking the newest available comments."""
    caps = {**DEFAULT_LIMITS, **(limits or {})}
    rows = []
    source_stats = {}
    for source in sources:
        key, role = source["ticket"], source["role"]
        items = []
        for comment in source.get("comments", []):
            ident = str(comment.get("id") or "")
            created = comment_time(comment)
            if (
                not ident.isdigit() or ident in boundary_ids or created is None
                or created < watermark or created >= run_started
            ):
                continue
            if not is_resolver_input(comment, is_own_comment=is_own_comment, comment_body=comment_body):
                continue
            items.append((created, ident, comment))
        items.sort(key=lambda entry: (entry[0], int(entry[1])), reverse=True)
        limit_key = role if role in {"control", "epic", "external"} else "child"
        keep = items if key == unlimited_ticket else items[: caps[limit_key]]
        source_stats[key] = {"new": len(items), "selected": len(keep), "skipped": max(0, len(items) - len(keep))}
        for created, ident, comment in keep:
            author = comment.get("author") if isinstance(comment.get("author"), dict) else {}
            body = comment_body(comment)
            rows.append({
                "ticket": key,
                "role": role,
                "comment_id": ident,
                "author": str(author.get("displayName") or author.get("display_name") or author.get("accountId") or "unknown"),
                "author_id": str(author.get("accountId") or author.get("account_id") or ""),
                "author_class": author_class(comment, catalog),
                "created": created.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "body": truncate_body(body),
                "question_ids": sorted({value.upper() for value in QUESTION_RE.findall(body)}),
                "jira_keys": sorted(set(JIRA_KEY_RE.findall(body))),
                "_priority": source.get("priority", 99),
            })

    # Within each source limit we already kept the newest. The total cap favors
    # control, Epic, questioned tickets, parked tickets, external blockers, then
    # remaining children by most recent activity.
    rows.sort(key=lambda item: item["created"], reverse=True)
    rows.sort(key=lambda item: item["_priority"])
    selected = rows[: caps["total"]]
    selected_ids = {item["comment_id"] for item in selected}
    for item in rows:
        item.pop("_priority", None)
    for key, stats in source_stats.items():
        total_skipped = sum(1 for item in rows[caps["total"]:] if item["ticket"] == key)
        stats["skipped"] += total_skipped
        stats["selected"] -= total_skipped
    return {
        "comments": selected,
        "ticket_stats": source_stats,
        "total_selected": len(selected),
        "total_skipped": len(rows) - len(selected),
        "total_cap_hit": len(rows) > caps["total"],
        "watermark": watermark.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "run_started": run_started.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "boundary_ids": sorted(boundary_ids, key=int),
        "selected_ids": sorted(selected_ids, key=int),
    }


def validate_classifications(manifest: dict, resolution: dict) -> list[str]:
    errors = []
    manifest_comments = {
        str(item.get("comment_id")): item
        for item in manifest.get("comments", []) if isinstance(item, dict)
    }
    expected = set(manifest_comments)
    classified = {}
    for item in resolution.get("comments", []) if isinstance(resolution, dict) else []:
        if not isinstance(item, dict):
            errors.append("each comment classification must be a mapping")
            continue
        ident = str(item.get("comment_id") or "")
        if ident in classified:
            errors.append(f"comment {ident} was classified more than once")
        classified[ident] = item
        source = manifest_comments.get(ident)
        if source and str(item.get("ticket") or "") != str(source.get("ticket") or ""):
            errors.append(f"comment {ident} names the wrong ticket")
        if item.get("classification") not in {"actionable", "informational", "noise"}:
            errors.append(f"comment {ident} has an invalid classification")
        actions = item.get("actions", [])
        if not isinstance(actions, list):
            errors.append(f"comment {ident} actions must be a list")
        elif item.get("classification") != "actionable" and actions:
            errors.append(f"non-actionable comment {ident} cannot name actions")
        elif item.get("classification") == "actionable" and not actions:
            errors.append(f"actionable comment {ident} must name an action")
        if item.get("classification") in {"informational", "noise"} and not str(item.get("note") or "").strip():
            errors.append(f"comment {ident} needs a note when it is {item.get('classification')}")
    unknown = set(classified) - expected
    missing = expected - set(classified)
    if unknown:
        errors.append("unknown comment IDs: " + ", ".join(sorted(unknown)))
    if missing:
        errors.append("unclassified comment IDs: " + ", ".join(sorted(missing)))
    action_ids = {
        str(item.get("id")) for item in resolution.get("actions", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    } if isinstance(resolution, dict) else set()
    referenced = {
        str(action_id)
        for item in resolution.get("comments", []) if isinstance(item, dict)
        for action_id in item.get("actions", []) if isinstance(action_id, str)
    } if isinstance(resolution, dict) else set()
    if referenced - action_ids:
        errors.append("comment classifications reference unknown actions: " + ", ".join(sorted(referenced - action_ids)))
    if action_ids - referenced:
        errors.append("actions are not linked to a comment classification: " + ", ".join(sorted(action_ids - referenced)))
    return errors

