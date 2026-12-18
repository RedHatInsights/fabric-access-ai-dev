"""Read the resolver's bounded Epic comment snapshot from preflight."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime

RESOLVE = re.compile(
    r"(?:COORDINATOR:[ \t]*)?/coord[ \t]+resolve(?:[ \t]+[A-Z][A-Z0-9_]*-[1-9][0-9]*[ \t]+all)?\Z",
    re.IGNORECASE,
)
MAX_INPUT_BYTES = 1_048_576


def _timestamp(value: object) -> bool:
    try:
        return isinstance(value, str) and datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _project_from_preflight(control_key: str, epic_key: str, request_id: str) -> dict:
    """Authenticate the dispatcher input and locate the requested control."""
    if os.getenv("REHOR_INPUT_SOURCE") != "sandbox":
        raise RuntimeError("Resolver Epic comments require a dispatcher preflight")
    path = os.getenv("REHOR_INPUT_FILE", "/tmp/rehor-input.json")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("unsafe input file")
            raw = stream.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("input too large")
        envelope = json.loads(raw)
        metadata = envelope["metadata"]
        if (envelope.get("schemaVersion") != 1 or metadata.get("action") != "start"
                or not any(item.get("name") == "fabric-project-state" and item.get("status") == "start"
                           for item in metadata.get("scripts", []))):
            raise ValueError("invalid preflight metadata")
        # This profile uses one preflight, whose start content is a JSON object.
        payload = json.loads(envelope["prompt"])
        projects = [item for item in payload.get("projects", []) if item.get("control_key") == control_key]
        if len(projects) != 1:
            raise ValueError("control ticket is absent or ambiguous")
        project = projects[0]
        if project.get("parent_key") != epic_key:
            raise ValueError("Epic does not match the preflight")
        commands = [item for item in project.get("new_comments", []) if str(item.get("id")) == request_id]
        if (len(commands) != 1 or not isinstance(commands[0].get("body"), str)
                or not RESOLVE.fullmatch(commands[0]["body"].strip().splitlines()[0])):
            raise ValueError("resolve request is absent or changed")
        return project
    except (OSError, AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError(f"Could not read verified resolver preflight: {error}") from error


def epic_comments_from_preflight(control_key: str, epic_key: str, request_id: str) -> dict:
    """Return the authenticated bounded Epic comment page."""
    project = _project_from_preflight(control_key, epic_key, request_id)
    try:
        snapshot = project["resolve_epic_comments"]
        entries = snapshot["comments"]
        if (snapshot.get("ticket") != epic_key or not _timestamp(snapshot.get("started_at"))
                or not isinstance(snapshot.get("total"), int) or not isinstance(entries, list)
                or len(entries) > 50 or snapshot["total"] < len(entries)):
            raise ValueError("invalid bounded Epic comment snapshot")
        ids = set()
        for entry in entries:
            if (not isinstance(entry, dict) or not re.fullmatch(r"[1-9][0-9]*", str(entry.get("id") or ""))
                    or not isinstance(entry.get("body"), str) or not _timestamp(entry.get("created"))):
                raise ValueError("invalid Epic comment")
            if entry["id"] in ids:
                raise ValueError("duplicate Epic comment")
            ids.add(entry["id"])
        return snapshot
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError(f"Invalid resolver Epic comments: {error}") from error


def resolver_context_from_preflight(control_key: str, epic_key: str, request_id: str) -> dict:
    """Return the bounded, dispatcher-collected comments and project context."""
    project = _project_from_preflight(control_key, epic_key, request_id)
    try:
        intake = project["resolve_intake"]
        items = intake["comments"]
        watermark = intake["watermark"]
        next_watermark = intake["next_watermark"]
        epic = intake["epic"]
        children = intake["children"]
        counts = intake["counts"]
        settings = intake["settings"]
        limits = settings["limits"]
        if (not isinstance(limits, list) or len(limits) != 5
                or any(type(limit) is not int or limit < 1 or limit > 9_007_199_254_740_991 for limit in limits)
                or limits[1] > 50):
            raise ValueError("invalid resolver comment limits")
        if (intake.get("request_comment_id") != request_id or not _timestamp(intake.get("started_at"))
                or not isinstance(items, list) or len(items) > limits[4]
                or not isinstance(epic, dict) or epic.get("key") != epic_key
                or not isinstance(children, list) or not isinstance(counts, list)
                or settings.get("answers") not in {"auto-factual", "confirm-all"}
                or any(type(settings.get(key)) is not bool for key in ("after_triage", "on_unblock", "on_comments"))):
            raise ValueError("invalid resolver intake")
        for marker in (watermark, next_watermark):
            if (not isinstance(marker, dict) or not _timestamp(marker.get("time"))
                    or not isinstance(marker.get("last_ids"), list)
                    or any(not re.fullmatch(r"[1-9][0-9]*", str(value)) for value in marker["last_ids"])
                    or len(set(marker["last_ids"])) != len(marker["last_ids"])):
                raise ValueError("invalid resolver watermark")
        start = datetime.fromisoformat(intake["started_at"].replace("Z", "+00:00"))
        previous = datetime.fromisoformat(watermark["time"].replace("Z", "+00:00"))
        following = datetime.fromisoformat(next_watermark["time"].replace("Z", "+00:00"))
        if not previous <= following <= start:
            raise ValueError("resolver watermark is outside the scan")
        ids = set()
        for item in items:
            if (not isinstance(item, dict) or not re.fullmatch(r"[1-9][0-9]*", str(item.get("comment_id") or ""))
                    or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", str(item.get("ticket") or ""))
                    or not isinstance(item.get("body"), str) or not _timestamp(item.get("created"))
                    or item.get("author_class") not in {"human", "triage", "review", "other_bot"}):
                raise ValueError("invalid resolver comment")
            if item["comment_id"] in ids:
                raise ValueError("duplicate resolver comment")
            ids.add(item["comment_id"])
        if any(not isinstance(item, dict) or not isinstance(item.get("processed"), int)
               or item["processed"] < 0 for item in counts) or sum(item["processed"] for item in counts) != len(items):
            raise ValueError("resolver comment counts do not match the manifest")
        verdicts = intake.get("builtin_triage_verdicts", [])
        if not isinstance(verdicts, list):
            raise ValueError("invalid built-in triage verdicts")
        child_keys = {child.get("key") for child in children if isinstance(child, dict)}
        verdict_keys = set()
        for verdict in verdicts:
            citation = verdict.get("citation") if isinstance(verdict, dict) else None
            if (not isinstance(verdict, dict) or verdict.get("source") != "builtin"
                    or not isinstance(verdict.get("key"), str) or verdict["key"] not in child_keys
                    or not isinstance(verdict.get("verdict"), str) or verdict["verdict"] not in {"ready", "clarify", "split", "close"}
                    or not isinstance(verdict.get("reason"), str) or not verdict["reason"].strip()
                    or not isinstance(verdict.get("evidence"), str) or not verdict["evidence"].strip()
                    or not isinstance(verdict.get("receipt_body"), str) or not isinstance(citation, dict)
                    or verdict.get("receipt_author") != "Coordinator" or verdict["key"] in verdict_keys
                    or verdict["receipt_body"] != f"[triage-verdict] {verdict['key']}: {verdict['verdict']} · {verdict['reason']} · {verdict['evidence']}"
                    or citation.get("type") != "comment" or citation.get("ticket") != control_key
                    or not re.fullmatch(r"[1-9][0-9]*", str(citation.get("comment_id") or ""))
                    or not isinstance(citation.get("quote"), str) or not citation["quote"]
                    or len(citation["quote"]) > 200 or citation["quote"] not in verdict["receipt_body"]):
                raise ValueError("invalid built-in triage verdict")
            verdict_keys.add(verdict["key"])
        batches = intake.get("fullsend_batches", [])
        account = intake.get("fullsend_account_id")
        if account is not None and (not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", account)):
            raise ValueError("invalid Fullsend account identity")
        if not isinstance(batches, list):
            raise ValueError("invalid Fullsend batch progress")
        for batch in batches:
            if (not isinstance(batch, dict) or not re.fullmatch(r"[1-9][0-9]*", str(batch.get("request_comment_id") or ""))
                    or not re.fullmatch(r"[0-9a-f]{16}", str(batch.get("batch_id") or ""))
                    or type(batch.get("complete")) is not bool or not isinstance(batch.get("tickets"), list)):
                raise ValueError("invalid Fullsend batch progress")
            seen_tickets = set()
            for ticket in batch["tickets"]:
                if (not isinstance(ticket, dict)
                        or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", str(ticket.get("key") or ""))
                        or ticket.get("status") not in {"done", "in_progress", "timed_out", "not_queued"}
                        or (ticket.get("status") == "not_queued" and ticket.get("queued_at") is not None)
                        or (ticket.get("status") != "not_queued" and not _timestamp(ticket.get("queued_at")))
                        or ticket["key"] in seen_tickets):
                    raise ValueError("invalid Fullsend batch ticket")
                seen_tickets.add(ticket["key"])
            if batch["complete"] != all(ticket["status"] in {"done", "timed_out"} for ticket in batch["tickets"]):
                raise ValueError("inconsistent Fullsend batch completion")
        details = intake.get("plan_details", {})
        if not isinstance(details, dict) or any(key not in {"criteria", "parking", "question_resolutions"}
                                               or not isinstance(value, list) for key, value in details.items()):
            raise ValueError("invalid resolver plan details")
        return {"control_key": control_key, "epic_key": epic_key, **intake,
                "planner_plan": {**project.get("planner_plan", {}), **details},
                "tickets": project.get("tickets", []),
                "open_pull_requests": project.get("open_pull_requests", {})}
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError(f"Invalid resolver intake: {error}") from error
