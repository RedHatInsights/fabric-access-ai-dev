"""Read, render, and compact the Coordinator-owned Jira description footer."""

from __future__ import annotations

import base64
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

START = "---- coordinator-updates:start ----"
END = "---- coordinator-updates:end ----"
TITLE = "Coordinator updates (managed by the bot, do not edit)"
MAX_DETAILS = 5
BLOCK_TARGET = 4000
JIRA_DESCRIPTION_LIMIT = 32_767
PARK_REASONS = "[park-reasons] "
PARK_DATA = "[park-data] "
REF = r"plan-v([1-9]\d*)/([A-Za-z0-9_-]+)"
REF_LINE = re.compile(rf"\[ref: ({REF})\]")
SUMMARY_LINE = re.compile(r"\[Summary through (.+), plans .+\] \[refs: (.*)\]")
DETAIL_HEADER = re.compile(r"\[([^\n]+)\] Plan v[1-9]\d* · (.+)")
SUMMARY_DECISION = re.compile(r"- (Q-[1-9]\d*): (.*) \(v([1-9]\d*), (comment [1-9]\d*|no comment)(?:, (AC-[1-9]\d*))?\)")


def split_updates(text: str) -> tuple[str, list[str], bool]:
    """Separate the human description, tolerating a missing footer marker."""
    lines = text.split("\n")
    markers = [line.strip() for line in lines]
    start = next((i for i, line in enumerate(markers) if line in (START, TITLE)), None)
    end = next((i for i, line in enumerate(markers) if line == END and (start is None or i > start)), None)
    if start is None and end is None:
        return text, [], False
    if start is None:
        start = next((i for i, line in enumerate(markers[:end])
                      if DETAIL_HEADER.fullmatch(line) or SUMMARY_LINE.fullmatch(line)), end)
    before = "\n".join(lines[:start]).rstrip()
    after = "\n".join(lines[end + 1:]).lstrip() if end is not None else ""
    base = "\n\n".join(part for part in (before, after) if part)
    valid = markers[start] == START and end is not None and TITLE in markers[start:end]
    return base, markers[start:end], not valid


def strip_coordinator_updates(text: str) -> str:
    return split_updates(text)[0]


def footer_parking_reasons(text: str) -> list[dict] | None:
    """Read a lossless parking fallback from the managed footer."""
    _, lines, _ = split_updates(text)
    encoded = next((line[len(PARK_DATA):] for line in reversed(lines) if line.startswith(PARK_DATA)), None)
    if encoded is None:
        return None
    try:
        reasons = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("Malformed parking reasons in Coordinator updates") from None
    if not isinstance(reasons, list) or any(not isinstance(reason, dict) for reason in reasons):
        raise ValueError("Malformed parking reasons in Coordinator updates")
    return reasons


def with_parking_reasons(text: str, reasons: list[dict]) -> str:
    """Store readable and lossless reason markers in an existing managed block."""
    base, lines, malformed = split_updates(text)
    if malformed or not lines:
        raise ValueError("Coordinator updates block must exist before storing parking reasons")
    lines = [line for line in lines if not line.startswith((PARK_REASONS, PARK_DATA))]
    if reasons:
        parts = []
        for reason in reasons:
            kind = reason["type"]
            if kind == "question":
                detail = ",".join(reason["question_ids"])
            elif kind == "external_dependency":
                detail = f"{reason['blocker']}({reason['status']})"
            elif kind == "dependent_of":
                detail = ",".join(reason["ancestors"])
            elif kind == "no_implementation_agent":
                detail = f"{reason['repository']}({reason['team']})"
            elif kind == "manual":
                detail = one_line(reason.get("reason"))
            else:
                raise ValueError(f"Unknown parking reason {kind}")
            parts.append(f"{kind}={detail}")
        payload = json.dumps(reasons, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
        lines.extend([PARK_REASONS + "; ".join(parts), PARK_DATA + encoded])
    result = "\n\n".join(part for part in (base, "\n".join([*lines, END])) if part)
    if len(result.encode("utf-16-le")) // 2 > JIRA_DESCRIPTION_LIMIT:
        raise ValueError("Parking reasons exceed Jira's description limit")
    return result


def one_line(value: object, width: int = 180) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= width else text[:width - 1].rstrip() + "…"


@dataclass(frozen=True)
class Update:
    version: int
    action: str
    stamp: str
    decision: str
    impact: str = ""
    comment: str = ""
    author: str = ""
    criterion: str = ""

    @property
    def ref(self) -> str:
        return f"plan-v{self.version}/{self.action}"


def prague_timestamp(created: object) -> str:
    try:
        date = datetime.fromisoformat(str(created))
        if date.tzinfo is None:
            raise ValueError("Missing Jira timezone")
    except ValueError:
        date = datetime.now(ZoneInfo("Europe/Prague"))
    return date.astimezone(ZoneInfo("Europe/Prague")).strftime("%Y-%m-%d %H:%M %Z")


def expand_refs(text: str) -> set[str]:
    refs = set()
    for item in text.split(", "):
        match = re.fullmatch(r"plan-v([1-9]\d*)(?:\.\.v([1-9]\d*))?/([A-Za-z0-9_-]+)", item)
        if match:
            first, last = int(match[1]), int(match[2] or match[1])
            if first <= last <= first + 10_000:
                refs.update(f"plan-v{version}/{match[3]}" for version in range(first, last + 1))
    return refs


def compact_refs(refs: set[str]) -> str:
    actions = defaultdict(list)
    for ref in refs:
        version, action = REF_RE.fullmatch(ref).groups()
        actions[action].append(int(version))
    ranges = []
    for action, versions in sorted(actions.items()):
        first = last = min(versions)
        for version in sorted(versions)[1:]:
            if version != last + 1:
                ranges.append((first, last, action))
                first = version
            last = version
        ranges.append((first, last, action))
    return ", ".join(
        f"plan-v{first}{f'..v{last}' if last != first else ''}/{action}"
        for first, last, action in sorted(ranges)
    )


REF_RE = re.compile(REF)


@dataclass
class History:
    refs: set[str]
    compacted: set[str]
    details: list[Update]
    decisions: list[Update]
    scope: list[str]
    superseded: list[str]
    through: str = ""


def read_history(lines: list[str]) -> History:
    history = History(set(), set(), [], [], [], [])
    detail: dict = {}
    section = ""
    for line in lines:
        if match := SUMMARY_LINE.fullmatch(line):
            history.through = match[1]
            history.compacted.update(expand_refs(match[2]))
        elif match := DETAIL_HEADER.fullmatch(line):
            stamp, label = match.groups()
            comment = re.search(r"\bcomment ([1-9]\d*)\b", label)
            detail = {"stamp": stamp}
            if comment:
                detail["comment"] = comment[1]
                detail["author"] = label.partition(" by ")[2]
        elif match := REF_LINE.fullmatch(line):
            history.refs.add(match[1])
            if detail.get("decision"):
                history.details.append(Update(int(match[2]), match[3], **detail))
            detail = {}
        elif detail and line.startswith(("Decision: ", "Impact: ", "Criterion: ")):
            key, _, value = line.partition(": ")
            detail[key.lower()] = value
        elif line in {"Decisions in force:", "Scope changes:"}:
            section = line
        elif line.startswith("Superseded: "):
            history.superseded.append(line.removeprefix("Superseded: "))
        elif section == "Decisions in force:" and (match := SUMMARY_DECISION.fullmatch(line)):
            action, decision, version, comment, criterion = match.groups()
            history.decisions.append(Update(
                int(version), action, history.through, decision,
                comment=comment.removeprefix("comment ") if comment != "no comment" else "",
                criterion=criterion or "",
            ))
        elif section == "Scope changes:" and line.startswith("- "):
            history.scope.append(line[2:])
    history.refs.update(history.compacted)
    return history


def render_detail(entry: Update, control_url: str) -> str:
    source = f"comment {entry.comment}"
    if entry.comment and control_url:
        source = f"[{source}]({control_url}?focusedCommentId={entry.comment})"
    attribution = f" · {source} by {entry.author or 'Jira user'}" if entry.comment else ""
    lines = [f"[{entry.stamp}] Plan v{entry.version} · {entry.action}{attribution}", f"Decision: {entry.decision}"]
    if entry.impact:
        lines.append(f"Impact: {entry.impact}")
    if entry.criterion:
        lines.append(f"Criterion: {entry.criterion}")
    lines.append(f"[ref: {entry.ref}]")
    return "\n".join(lines)


def render_summary(history: History, details: list[Update]) -> str:
    if not history.compacted:
        return ""
    effective = {}
    for entry in sorted(history.decisions + [e for e in details if e.action.startswith("Q-")],
                        key=lambda item: item.version):
        key = entry.criterion or entry.action
        previous = effective.get(key)
        if previous and entry.ref != previous.ref:
            note = f"{previous.action} (v{previous.version}) → {entry.action} (v{entry.version})"
            if note not in history.superseded:
                history.superseded.append(note)
        effective[key] = entry
    versions = sorted(int(REF_RE.fullmatch(ref)[1]) for ref in history.compacted)
    result = [f"[Summary through {history.through}, plans v{versions[0]}–v{versions[-1]}] "
              f"[refs: {compact_refs(history.compacted)}]"]
    active = [entry for entry in effective.values() if entry.ref in history.compacted]
    if active:
        result.append("Decisions in force:")
        for entry in active:
            source = f"comment {entry.comment}" if entry.comment else "no comment"
            criterion = f", {entry.criterion}" if entry.criterion else ""
            result.append(f"- {entry.action}: {entry.decision} (v{entry.version}, {source}{criterion})")
    if history.scope:
        result.extend(["Scope changes:", *[f"- {change}" for change in history.scope]])
    result.extend(f"Superseded: {note}" for note in history.superseded)
    return "\n".join(result)


def append_updates(description: str, existing: str, updates: list[Update], control_url: str = "") -> tuple[str, set[str], str]:
    """Preserve the human text and all recorded refs while bounding detail."""
    base = strip_coordinator_updates(description)
    _, lines, malformed = split_updates(existing)
    history = read_history(lines)
    recorded_answers = {(entry.action, entry.comment) for entry in history.details + history.decisions if entry.comment}
    incoming = {
        entry.ref: entry for entry in updates
        if entry.ref not in history.refs
        and (not entry.action.startswith("Q-") or (entry.action, entry.comment) not in recorded_answers)
    }
    if not incoming and not malformed:
        block = "\n".join(lines + [END]) if lines else ""
        return "\n\n".join(part for part in (base, block) if part), history.refs, ""
    details = sorted([*incoming.values(), *history.details], key=lambda entry: entry.version, reverse=True)
    older, details = details[MAX_DETAILS:], details[:MAX_DETAILS]
    history.compacted.update(history.refs - {entry.ref for entry in details})
    if older:
        history.through = older[0].stamp
        for entry in reversed(older):
            history.compacted.add(entry.ref)
            if entry.action.startswith("Q-"):
                history.decisions.append(entry)
            else:
                history.scope.append(f"{one_line(entry.impact or entry.decision, 110)} (v{entry.version})")
    if history.compacted and not history.through:
        history.through = details[-1].stamp if details else prague_timestamp(None)
    rendered = [render_detail(entry, control_url) for entry in details]
    history.scope = history.scope[-8:]
    history.superseded = history.superseded[-12:]
    summary = render_summary(history, details)
    parking = [line for line in lines if line.startswith((PARK_REASONS, PARK_DATA))]
    block = "\n\n".join([f"{START}\n{TITLE}", *rendered, *([summary] if summary else []), *parking, END])
    while len(block.encode()) > BLOCK_TARGET and history.scope:
        history.scope.pop(0)
        summary = render_summary(history, details)
        block = "\n\n".join([f"{START}\n{TITLE}", *rendered, summary, *parking, END])
    result = "\n\n".join(part for part in (base, block) if part)
    refs = history.refs | incoming.keys()
    if read_history(split_updates(result)[1]).refs != refs:
        return description, history.refs, "Could not verify the Coordinator updates references"
    if len(result.encode("utf-16-le")) // 2 > JIRA_DESCRIPTION_LIMIT:
        old_block = "\n".join(lines + [END]) if lines else ""
        return "\n\n".join(part for part in (base, old_block) if part), history.refs, "Coordinator updates exceed Jira's description limit"
    return result, refs, "Rebuilt a malformed Coordinator updates block" if malformed else ""


def plan_updates(
    plan: dict, comments: list[dict], approval_id: str,
    *, completed: set[str] | None = None, previous_dod: dict[str, str] | None = None,
) -> dict[str, list[Update]]:
    """Collect public, ticket-scoped entries from the validated approval package."""
    updates = defaultdict(list)
    version = plan.get("plan_version")
    if not isinstance(version, int) or version < 1:
        return updates
    history = {str(item.get("id") or ""): item for item in comments}
    approved = history.get(approval_id, {})
    stamp = prague_timestamp(approved.get("created"))
    tickets = {ticket["id"]: ticket for ticket in plan.get("tickets", []) if isinstance(ticket, dict) and ticket.get("id")}
    inactive = (completed or set()) | set(plan.get("excluded_ticket_keys", []))
    previous_dod = previous_dod or {}
    questions = {q["id"]: q for q in plan.get("prior_questions", []) if isinstance(q, dict) and q.get("id")}
    original = plan.get("input_ticket_snapshot") or {}
    diffs = {(item["ticket_id"], item["operation"]): item.get("summary")
             for item in plan.get("diff", []) if isinstance(item, dict) and item.get("ticket_id") and item.get("operation")}

    def make(action, decision, impact, source_id=approval_id, criterion=""):
        source = history.get(source_id, {})
        author = source.get("author") or {}
        return Update(
            version, action, prague_timestamp(source["created"]) if source.get("created") else stamp,
            one_line(decision), one_line(impact), source_id if source_id.isdecimal() else "",
            one_line(author.get("display_name") or author.get("displayName") or author.get("name"), 80),
            criterion,
        )

    for resolution in plan.get("question_resolutions", []):
        question_id = str(resolution.get("question_id") or "")
        if not re.fullmatch(r"Q-[1-9]\d*", question_id) or not resolution.get("summary"):
            continue
        question = questions.get(question_id, {})
        criterion = str(resolution.get("criterion_id") or question.get("criterion_id") or "")
        affected = resolution.get("ticket_ids") or question.get("ticket_ids") or [
            key for key, ticket in tickets.items() if criterion and criterion in ticket.get("criterion_ids", [])
        ]
        for key in sorted((set(affected) & tickets.keys()) - inactive):
            ticket = tickets[key]
            change = diffs.get((key, ticket.get("action"))) or "Applies to this ticket's approved scope."
            updates[key].append(make(
                question_id, resolution["summary"], change, str(resolution.get("answer_comment_id") or ""), criterion,
            ))
    for key, ticket in tickets.items():
        if key in inactive:
            continue
        action = ticket.get("action")
        if action in {"refine", "split", "remove_from_epic"}:
            updates[key].append(make(
                "scope" if action == "remove_from_epic" else action,
                diffs.get((key, action)) or ticket.get("summary"),
                {
                    "refine": "Approved ticket scope refined.",
                    "split": "Part of the approved scope moves to child work.",
                    "remove_from_epic": "Approved scope moves out of this Epic.",
                }[action],
            ))
        if action == "create" and ticket.get("parent_id"):
            updates[key].append(make("split", ticket.get("summary"), f"Scope split from {ticket['parent_id']}."))
        added = sorted(set(ticket.get("dependencies", [])) - set(original.get(key, {}).get("blockers", [])) - inactive)
        if added:
            updates[key].append(make("dependency", diffs.get((key, "link")) or "Approved prerequisite added.",
                                     "Depends on " + ", ".join(added)))
        done = ticket.get("definition_of_done") or []
        verification = ticket.get("verification") or []
        if done and verification:
            checklist = "\n".join(f"- {item}" for item in done)
            if previous_dod.get(key) != checklist:
                updates[key].append(make(
                    "dod", "Definition of Done updated.", "See the approved checklist in this ticket's comments.",
                ))
    return updates
