"""Deterministic, bot-managed decision notes embedded in Jira descriptions."""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

START = "---- coordinator-updates:start ----"
END = "---- coordinator-updates:end ----"
TITLE = "Coordinator updates (managed by the bot, do not edit)"
HEADER_RE = re.compile(
    r"^\[(?P<time>[^]]+)\] Plan v(?P<version>[1-9][0-9]*) · "
    r"(?P<kind>[a-z_]+) · (?P<subject>[^·]+) · comment (?P<comment>[0-9]+) by (?P<author>.+)$"
)
REF_RE = re.compile(r"^\[ref: (plan-v[1-9][0-9]*/[A-Za-z0-9_.:-]+)\]$")
SUMMARY_RE = re.compile(
    r"^\[Summary through (?P<date>\d{4}-\d{2}-\d{2}), plans v"
    r"(?P<first>[1-9][0-9]*)–v(?P<last>[1-9][0-9]*)\] \[refs: (?P<refs>.*)\]$"
)
SUMMARY_REF_RANGE_RE = re.compile(r"^plan-v([1-9][0-9]*)…plan-v([1-9][0-9]*)$")


def strip_coordinator_updates(text: str) -> str:
    """Remove the managed block, inclusive, and normalize surrounding space."""
    if not isinstance(text, str):
        return ""
    lines = text.splitlines()
    while True:
        starts = [index for index, line in enumerate(lines) if line.strip() == START]
        ends = [index for index, line in enumerate(lines) if line.strip() == END]
        titles = [index for index, line in enumerate(lines) if line.strip() == TITLE]
        if starts or titles:
            first = starts[0] if starts else titles[0]
            end = next((index for index in ends if index > first), None)
            lines = lines[:first] + (lines[end + 1:] if end is not None else [])
            continue
        if ends:
            lines = [line for index, line in enumerate(lines) if index != ends[-1]]
            continue
        break
    return "\n".join(lines).strip()


def _timestamp(value: str | None = None) -> str:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} (?:CET|CEST)", value):
        return value
    moment = datetime.fromisoformat(value) if value else datetime.now(ZoneInfo("Europe/Prague"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo("Europe/Prague"))
    return moment.astimezone(ZoneInfo("Europe/Prague")).strftime("%Y-%m-%d %H:%M %Z")


def _parse_block(text: str) -> tuple[list[dict], dict | None, bool]:
    lines = text.splitlines()
    start_indexes = [i for i, line in enumerate(lines) if line.strip() == START]
    end_indexes = [i for i, line in enumerate(lines) if line.strip() == END]
    if not start_indexes and not end_indexes:
        return [], None, any(line.strip() == TITLE for line in lines)
    if len(start_indexes) != 1 or len(end_indexes) != 1 or start_indexes[0] >= end_indexes[0]:
        return [], None, True
    content = lines[start_indexes[0] + 1:end_indexes[0]]
    if not content or content[0].strip() != TITLE or sum(line.strip() == TITLE for line in content) != 1:
        return [], None, True
    details: list[dict] = []
    summary = None
    current = None
    malformed = False
    for line in content:
        match = HEADER_RE.fullmatch(line)
        if match:
            if summary is not None:
                return [], None, True
            if current:
                malformed = malformed or not current.get("ref")
                details.append(current)
            current = {
                "timestamp": match["time"], "plan_version": int(match["version"]),
                "type": match["kind"], "subject": match["subject"].strip(),
                "comment_id": match["comment"], "author": match["author"],
                "decision": "", "impact": "", "ref": "", "supersedes": "", "machine": "",
            }
            continue
        match = SUMMARY_RE.fullmatch(line)
        if match:
            if summary is not None:
                return [], None, True
            if current:
                malformed = malformed or not current.get("ref")
                details.append(current)
                current = None
            refs = [part.strip() for part in match["refs"].split(",") if part.strip()]
            invalid_refs = False
            for ref in refs:
                if REF_RE.fullmatch(f"[ref: {ref}]"):
                    continue
                range_match = SUMMARY_REF_RANGE_RE.fullmatch(ref)
                if not range_match or int(range_match[1]) > int(range_match[2]):
                    invalid_refs = True
                    break
            if invalid_refs or not refs:
                return [], None, True
            summary = {
                "through": match["date"], "first_version": int(match["first"]),
                "last_version": int(match["last"]), "refs": refs,
                "decisions": {}, "scope_changes": [], "superseded": [], "parking": {},
            }
            continue
        if line.startswith("[Summary through"):
            return [], None, True
        if current:
            if line.startswith("Decision: "):
                current["decision"] = line.removeprefix("Decision: ")
            elif line.startswith("Impact: "):
                current["impact"] = line.removeprefix("Impact: ")
            elif line.startswith("Supersedes: "):
                current["supersedes"] = line.removeprefix("Supersedes: ")
            elif line.startswith("[park-reasons] "):
                current["machine"] = line
            elif ref_match := REF_RE.fullmatch(line):
                current["ref"] = ref_match[1]
            elif line.startswith("[ref:"):
                malformed = True
            continue
        if summary is not None:
            if line.startswith("- ") and summary.get("section") == "decisions":
                match = re.match(r"- (Q-[1-9][0-9]*): (.*) \(v([1-9][0-9]*), comment ([0-9]+)\)$", line)
                if match:
                    summary["decisions"][match[1]] = {
                        "text": match[2], "version": int(match[3]), "comment_id": match[4],
                    }
            elif line.startswith("- ") and summary.get("section") == "scope_changes":
                summary["scope_changes"].append(line.removeprefix("- "))
            elif line.startswith("Superseded: "):
                summary["superseded"].extend(
                    part.strip() for part in line.removeprefix("Superseded: ").split("; ") if part.strip()
                )
            elif line.startswith("- ") and summary.get("section") == "parking":
                match = re.fullmatch(r"- ([A-Z][A-Z0-9_]*-[1-9][0-9]*): (\[park-reasons\].+)", line)
                if match:
                    summary["parking"][match[1]] = match[2]
            elif line == "Decisions in force:":
                summary["section"] = "decisions"
            elif line == "Scope changes:":
                summary["section"] = "scope_changes"
            elif line == "Parking in force:":
                summary["section"] = "parking"
    if current:
        malformed = malformed or not current.get("ref")
        details.append(current)
    if summary:
        summary.pop("section", None)
    if malformed or not details and summary is None:
        return [], None, True
    return details, summary, False


def _merge_summary(summary: dict | None, entry: dict) -> dict:
    if summary is None:
        summary = {
            "through": entry["timestamp"][:10], "first_version": entry["plan_version"],
            "last_version": entry["plan_version"], "refs": [],
            "decisions": {}, "scope_changes": [], "superseded": [], "parking": {},
        }
    summary["through"] = max(str(summary.get("through") or ""), entry["timestamp"][:10])
    summary["first_version"] = min(int(summary.get("first_version", entry["plan_version"])), entry["plan_version"])
    summary["last_version"] = max(int(summary.get("last_version", entry["plan_version"])), entry["plan_version"])
    ref = entry.get("ref")
    covered = False
    if isinstance(ref, str):
        version_text = ref.split("/", 1)[0].removeprefix("plan-v")
        version = int(version_text) if version_text.isdigit() else -1
        for old_ref in summary["refs"]:
            match = re.fullmatch(r"plan-v([1-9][0-9]*)…plan-v([1-9][0-9]*)", old_ref)
            if old_ref == ref or (match and int(match[1]) <= version <= int(match[2])):
                covered = True
                break
    if ref and not covered and ref not in summary["refs"]:
        summary["refs"].append(ref)
    question_id = entry.get("question_id") or (
        entry.get("subject") if re.fullmatch(r"Q-[1-9][0-9]*", str(entry.get("subject") or "")) else None
    )
    if entry.get("type") == "decision" and question_id:
        previous = summary["decisions"].get(question_id)
        if previous and previous.get("version", 0) < entry["plan_version"]:
            summary["superseded"].append(
                f"{question_id} (v{previous['version']}) → {question_id} (v{entry['plan_version']})"
            )
        summary["decisions"][question_id] = {
            "text": entry.get("decision", ""), "version": entry["plan_version"],
            "comment_id": entry.get("comment_id", ""),
        }
    else:
        change = f"{entry.get('impact') or entry.get('decision') or entry.get('type')} (v{entry['plan_version']})"
        if change not in summary["scope_changes"]:
            summary["scope_changes"].append(change)
        subject = str(entry.get("subject") or "")
        if entry.get("type") == "parked" and re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", subject):
            machine = str(entry.get("machine") or "").strip()
            if machine.startswith("[park-reasons] "):
                summary.setdefault("parking", {})[subject] = machine
        elif entry.get("type") == "unparked" and re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", subject):
            summary.setdefault("parking", {}).pop(subject, None)
    if entry.get("supersedes"):
        summary["superseded"].append(entry["supersedes"])
    summary["refs"] = sorted(set(summary["refs"]))
    summary["superseded"] = sorted(set(summary["superseded"]))
    summary["scope_changes"] = summary["scope_changes"][-20:]
    return summary


def _render_summary(summary: dict) -> list[str]:
    refs = sorted(set(summary.get("refs", [])))
    # Older plan versions can be represented as a range, while the newest
    # version stays explicit so later entries for that version remain idempotent.
    latest = int(summary.get("last_version", 1))
    old_versions = []
    current = []
    for ref in refs:
        match = re.fullmatch(r"plan-v([1-9][0-9]*)…plan-v([1-9][0-9]*)", ref)
        if match:
            old_versions.extend((int(match[1]), int(match[2])))
            continue
        version_text = ref.split("/", 1)[0].removeprefix("plan-v")
        version = int(version_text) if version_text.isdigit() else latest
        if version < latest:
            old_versions.append(version)
        else:
            current.append(ref)
    refs_text = []
    if old_versions:
        refs_text.append(f"plan-v{min(old_versions)}…plan-v{max(old_versions)}")
    refs_text.extend(current)
    lines = [
        f"[Summary through {summary['through']}, plans v{summary['first_version']}–v{summary['last_version']}] "
        f"[refs: {', '.join(refs_text)}]",
        "Decisions in force:",
    ]
    for question_id, item in sorted(summary.get("decisions", {}).items()):
        decision = str(item.get("text") or "").replace("\n", " ").strip()
        if len(decision) > 100:
            decision = decision[:97].rstrip() + "..."
        lines.append(f"- {question_id}: {decision} (v{item['version']}, comment {item['comment_id']})")
    lines.append("Scope changes:")
    for item in summary.get("scope_changes", []):
        change = str(item).replace("\n", " ").strip()
        lines.append(f"- {change[:180]}")
    if summary.get("parking"):
        lines.append("Parking in force:")
        for ticket_key, reason_line in sorted(summary["parking"].items()):
            lines.append(f"- {ticket_key}: {reason_line}")
    if summary.get("superseded"):
        lines.append("Superseded: " + "; ".join(summary["superseded"]))
    return lines


def _render_entry(entry: dict) -> list[str]:
    subject = entry.get("subject") or entry.get("question_id") or "action"
    decision = str(entry.get("decision", "")).replace("\n", " ").strip() or "Plan updated."
    impact = str(entry.get("impact", "")).replace("\n", " ").strip() or "See the approved plan."
    if len(decision) > 280:
        decision = decision[:277].rstrip() + "..."
    if len(impact) > 280:
        impact = impact[:277].rstrip() + "..."
    lines = [
        f"[{_timestamp(entry.get('timestamp'))}] Plan v{int(entry['plan_version'])} · "
        f"{entry.get('type', 'decision')} · {subject} · comment {entry.get('comment_id', '0')} by "
        f"{entry.get('author') or 'unknown'}",
        f"Decision: {decision}",
        f"Impact: {impact}",
    ]
    if entry.get("supersedes"):
        lines.append(f"Supersedes: {entry['supersedes']}")
    if entry.get("machine"):
        lines.append(str(entry["machine"]))
    lines.append(f"[ref: {entry['ref']}]")
    return lines


def append_coordinator_updates(
    description: str,
    entries: list[dict],
    *,
    plan_version: int,
    existing_description: str | None = None,
) -> str:
    """Append new idempotent entries and compact history without model output."""
    prefix = strip_coordinator_updates(description)
    details, summary, malformed = _parse_block(existing_description if existing_description is not None else description)
    if malformed:
        details, summary = [], None
        entries = [*entries, {
            "plan_version": plan_version, "type": "repair", "subject": "action",
            "timestamp": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
            "comment_id": "0", "author": "Coordinator", "decision": "Rebuilt a malformed managed block from plan data.",
            "impact": "The previous block markers were incomplete.", "ref": f"plan-v{plan_version}/repair",
        }]
    known = {entry.get("ref") for entry in details if entry.get("ref")}
    if summary:
        known.update(summary.get("refs", []))
    for entry in entries:
        ref = entry.get("ref")
        if not isinstance(ref, str) or not re.fullmatch(r"plan-v[1-9][0-9]*/[A-Za-z0-9_.:-]+", ref):
            continue
        version_text = ref.split("/", 1)[0].removeprefix("plan-v")
        version = int(version_text) if version_text.isdigit() else -1
        covered = ref in known or any(
            (match := re.fullmatch(r"plan-v([1-9][0-9]*)…plan-v([1-9][0-9]*)", old_ref))
            and int(match[1]) <= version <= int(match[2])
            for old_ref in known if isinstance(old_ref, str)
        )
        if covered:
            continue
        entry = dict(entry)
        entry["timestamp"] = _timestamp(entry.get("timestamp"))
        details.append(entry)
        known.add(ref)
    details.sort(key=lambda entry: (entry.get("timestamp", ""), entry.get("ref", "")), reverse=True)
    while len(details) > 5:
        summary = _merge_summary(summary, details.pop())
    content = [START, TITLE, ""]
    for entry in details:
        content.extend(_render_entry(entry))
        content.append("")
    if summary:
        content.extend(_render_summary(summary))
        content.append("")
    content.append(END)
    block = "\n".join(content)
    while len(block.encode("utf-8")) > 4096 and details:
        summary = _merge_summary(summary, details.pop())
        content = [START, TITLE, ""]
        for entry in details:
            content.extend(_render_entry(entry))
            content.append("")
        content.extend(_render_summary(summary))
        content.append("")
        content.append(END)
        block = "\n".join(content)
    return f"{prefix}\n\n{block}".strip() if prefix else block


__all__ = ["append_coordinator_updates", "strip_coordinator_updates"]
