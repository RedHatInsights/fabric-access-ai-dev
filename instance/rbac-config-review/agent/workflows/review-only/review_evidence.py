#!/usr/bin/env python3
"""Validate review evidence and verifier decisions, then render a review body."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from html import escape as html_escape
from pathlib import Path
from urllib.parse import quote

from impact_analysis import changed_lines
from merge_review_results import merge_results
from public_comment_safety import ensure_public_content


class EvidenceError(ValueError):
    pass


_SEVERITIES = {"blocking", "suggestion", "nit", "question"}
_REFERENCE_ID = re.compile(r"R[1-9]\d*")
def required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvidenceError(f"{field} must be non-empty text")
    return value.strip()


def contains_in_order(text: str, values: list[str]) -> bool:
    cursor = 0
    for value in values:
        cursor = text.find(value, cursor)
        if cursor < 0:
            return False
        cursor += len(value)
    return True


def dimension_label(finding: dict) -> str:
    """Show recorded pass provenance without inventing it for older ledger entries."""
    names = finding.get("source_dimensions") or []
    return ", ".join(names) if names else "not recorded in prior review"


def source_root(manifest: dict, repo: str, sha: str) -> Path:
    pr = manifest["pr"]
    if repo == pr["repo"] and sha == pr["head_sha"]:
        return Path(pr["checkout_path"])
    for related in manifest["related"]:
        if related.get("repo") == repo and related.get("sha") == sha and related.get("path"):
            return Path(related["path"])
    raise EvidenceError(f"Source is not pinned in this snapshot: {repo}@{sha}")


def configured_document(ref: dict, manifest: dict) -> dict | None:
    """Resolve a document citation only to the exact configured pinned file."""
    return next((
        doc for doc in manifest.get("docs", [])
        if not doc.get("error")
        and doc.get("repo") == ref["repo"]
        and doc.get("sha") == ref["sha"]
        and doc.get("file") == ref["file"]
        and isinstance(doc.get("path"), str)
    ), None)


def is_related_code_ref(ref: dict, manifest: dict) -> bool:
    """Cross-repository evidence must resolve to a configured code checkout."""
    if configured_document(ref, manifest):
        return False
    return any(
        related.get("repo") == ref["repo"]
        and related.get("sha") == ref["sha"]
        and isinstance(related.get("path"), str)
        for related in manifest.get("related", [])
    )


def validate_ref(ref: object, manifest: dict) -> dict:
    if not isinstance(ref, dict):
        raise EvidenceError("Evidence reference must be an object")
    repo = required_text(ref.get("repo"), "ref.repo")
    sha = required_text(ref.get("sha"), "ref.sha")
    file = required_text(ref.get("file"), "ref.file")
    line = ref.get("line")
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        raise EvidenceError("ref.line must be a positive integer")
    pr = manifest["pr"]
    document = configured_document(ref, manifest)
    if not document and repo == pr["repo"] and sha == pr["base_sha"]:
        removed = next((item for item in changed_lines(Path(pr["diff_path"]).read_text())
                        if item["side"] == "removed" and item["file"] == file and item["line"] == line), None)
        if removed is None:
            raise EvidenceError(f"Removed evidence line is not in the PR diff: {file}:{line}")
        return {"repo": repo, "sha": sha, "file": file, "line": line, "text": removed["text"]}
    if document:
        path = Path(document["path"]).resolve()
        snapshot = Path(pr["diff_path"]).resolve().parent
        if not path.is_relative_to(snapshot) or not path.is_file():
            raise EvidenceError(f"Configured document snapshot is unavailable: {repo}:{file}")
    else:
        root = source_root(manifest, repo, sha).resolve()
        path = (root / file).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise EvidenceError(f"Evidence file is outside the pinned checkout: {repo}:{file}")
    try:
        selected = path.read_text().splitlines()[line - 1]
    except (UnicodeError, IndexError) as exc:
        raise EvidenceError(f"Evidence line unavailable: {repo}:{file}:{line}") from exc
    return {"repo": repo, "sha": sha, "file": file, "line": line, "text": selected}


def validate_scenario(value: object, field: str) -> list[str]:
    if (not isinstance(value, list) or not 2 <= len(value) <= 8
            or any(not isinstance(step, str) or not step.strip() for step in value)):
        raise EvidenceError(f"{field} must contain 2 to 8 concrete sequential steps")
    return [step.strip() for step in value]


def validate_evidence(value: object, manifest: dict, field: str) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("refs"), list):
        raise EvidenceError(f"{field} must contain an explanation and references")
    explanation = required_text(value.get("explanation"), f"{field}.explanation")
    refs = []
    for ref in value["refs"]:
        if not isinstance(ref, dict) or not isinstance(ref.get("id"), str) or not _REFERENCE_ID.fullmatch(ref["id"]):
            raise EvidenceError(f"Each {field} reference needs an id such as R1")
        validated_ref = validate_ref(ref, manifest)
        refs.append({**validated_ref, "id": ref["id"],
                     "url": _ref_url(manifest, validated_ref)})
    ref_ids = {ref["id"] for ref in refs}
    cited_ids = set(re.findall(r"\[(R[1-9]\d*)\]", explanation))
    if not refs or len(ref_ids) != len(refs) or cited_ids != ref_ids:
        raise EvidenceError(f"{field}.explanation must cite each unique reference ID in its text")
    return {**value, "explanation": explanation, "refs": refs}


def context_question_id(question: str) -> str:
    normalized = re.sub(r"\s+", " ", question.strip()).casefold()
    return "Q-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def validate_context_questions(data: object, manifest: dict, update_count: int = 0) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
        raise EvidenceError("Expected context questions array")
    questions = []
    ids: set[str] = set()
    for item in data["questions"]:
        if not isinstance(item, dict):
            raise EvidenceError("Context question must be an object")
        question = required_text(item.get("question"), "question.question")
        if question.count("?") != 1 or not question.endswith("?"):
            raise EvidenceError("Each context question must contain exactly one direct question")
        revision = manifest.get("pr", {})
        scope = str(revision.get("head_sha", "")) + ":" + str(revision.get("base_sha", "")) + ":" + str(update_count)
        ident = context_question_id(scope + " " + question)
        if ident in ids:
            raise EvidenceError("Context questions must be unique")
        ids.add(ident)
        questions.append({
            "id": ident,
            "question": question,
            "why_needed": required_text(item.get("why_needed"), "question.why_needed"),
            "impact": required_text(item.get("impact"), "question.impact"),
            "scenario": validate_scenario(item.get("scenario"), "question.scenario"),
            "evidence": validate_evidence(item.get("evidence"), manifest, "question.evidence"),
        })
    return questions


def render_context_question_comments(questions: list[dict]) -> list[dict]:
    comments = []
    for question in questions:
        ident = question["id"]
        body = "\n\n".join([
            f"**Question {ident}:** {question['question']}",
            "**Severity:** question",
            "**Dimension:** missing-context-detector",
            f"**Why I need this context:** {question['why_needed']}",
            "**Scenario:**\n" + "\n".join(
                f"{index}. {step}" for index, step in enumerate(question["scenario"], 1)
            ),
            f"**Impact:** {question['impact']}",
            f"**Evidence:** {link_evidence(question['evidence']['explanation'], question['evidence']['refs'])}",
            f"Please reply with `Answer {ident}: ...`. This is a context request; no defect is assumed.",
            f"<!-- dev-review-bot:missing-context:{ident} -->",
        ])
        comments.append({"id": ident, "body": body})
    return comments


def validate_context_responses(data: object, manifest: dict) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("responses"), list):
        raise EvidenceError("Expected context responses array")
    responses = []
    answer_keys: set[tuple[str, int]] = set()
    for item in data["responses"]:
        if not isinstance(item, dict):
            raise EvidenceError("Context response must be an object")
        question_id = required_text(item.get("question_id"), "response.question_id")
        answer_id = item.get("answer_id")
        if (not re.fullmatch(r"Q-[0-9a-f]{12}", question_id)
                or not isinstance(answer_id, int) or isinstance(answer_id, bool) or answer_id <= 0):
            raise EvidenceError("Context response needs a question ID and positive answer comment ID")
        key = (question_id, answer_id)
        if key in answer_keys:
            raise EvidenceError("Duplicate context response")
        answer_keys.add(key)
        decision = item.get("decision")
        if decision not in {"action_required", "no_change", "needs_more_context"}:
            raise EvidenceError("Unsupported context answer decision")
        severity = item.get("severity")
        if severity not in _SEVERITIES:
            raise EvidenceError("Context response severity must be blocking, suggestion, nit, or question")
        instruction = item.get("instruction")
        if decision == "action_required":
            instruction = required_text(instruction, "response.instruction")
            expected_result = required_text(item.get("expected_result"), "response.expected_result")
            actual_result = required_text(item.get("actual_result"), "response.actual_result")
            if severity not in {"blocking", "suggestion", "nit"}:
                raise EvidenceError("An action-required response needs blocking, suggestion, or nit severity")
        elif decision == "no_change":
            instruction = "No code change is indicated by this answer."
            expected_result = actual_result = None
            if severity != "question":
                raise EvidenceError("A no-change response must use question severity")
        else:
            instruction = required_text(item.get("follow_up_question"), "response.follow_up_question")
            expected_result = actual_result = None
            if instruction.count("?") != 1 or not instruction.endswith("?") or severity != "question":
                raise EvidenceError("A follow-up response must contain one question and question severity")
        responses.append({
            "question_id": question_id,
            "answer_id": answer_id,
            "decision": decision,
            "severity": severity,
            "summary": required_text(item.get("summary"), "response.summary"),
            "why_or_how": required_text(item.get("why_or_how"), "response.why_or_how"),
            "impact": required_text(item.get("impact"), "response.impact"),
            "example": (required_text(item["example"], "response.example")
                        if item.get("example") is not None else None),
            "instruction": instruction,
            "expected_result": expected_result,
            "actual_result": actual_result,
            "scenario": validate_scenario(item.get("scenario"), "response.scenario"),
            "evidence": validate_evidence(item.get("evidence"), manifest, "response.evidence"),
        })
    return responses


def render_context_response_comments(responses: list[dict]) -> list[dict]:
    comments = []
    for response in responses:
        question_id, answer_id = response["question_id"], response["answer_id"]
        parts = [
            f"**Answer ({question_id}):** {response['summary']}",
            f"**Why or how:** {response['why_or_how']}",
            f"**Reasoning:** {link_evidence(response['evidence']['explanation'], response['evidence']['refs'])}",
            f"**Impact:** {response['impact']}",
        ]
        if response["example"]:
            parts.append(f"**Example:** {response['example']}")
        if response["decision"] == "needs_more_context":
            follow_up_id = context_question_id(question_id + " " + response["instruction"])
            parts.extend([
                "**Implication:** The answer does not resolve the review question; more context is needed.",
                f"**Severity:** {response['severity']}",
                "**Dimension:** missing-context-detector",
                "**Scenario:**\n" + "\n".join(
                    f"{index}. {step}" for index, step in enumerate(response["scenario"], 1)
                ),
            ])
        else:
            parts.extend([
                f"**Implication:** {response['instruction']}",
                f"**Severity:** {response['severity']}",
                "**Dimension:** missing-context-detector",
                "**Scenario:**\n" + "\n".join(
                    f"{index}. {step}" for index, step in enumerate(response["scenario"], 1)
                ),
            ])
            if response["decision"] == "action_required":
                parts.extend([
                    f"**Expected result:** {response['expected_result']}",
                    f"**Actual result:** {response['actual_result']}",
                ])
        parts.append(f"<!-- dev-review-bot:context-response:{question_id}:{answer_id} -->")
        body = "\n\n".join(parts)
        comments.append({"id": f"{question_id}:{answer_id}", "body": body})
        if response["decision"] == "needs_more_context":
            comments.append({
                "id": follow_up_id,
                "body": "\n\n".join([
                    f"**Question {follow_up_id}:** {response['instruction']}",
                    "**Severity:** question",
                    "**Dimension:** missing-context-detector",
                    f"**Impact:** {response['impact']}",
                    "**Scenario:**\n" + "\n".join(
                        f"{index}. {step}" for index, step in enumerate(response["scenario"], 1)
                    ),
                    f"**Evidence:** {link_evidence(response['evidence']['explanation'], response['evidence']['refs'])}",
                    f"Please reply with `Answer {follow_up_id}: ...`. This is a context request; no defect is assumed.",
                    f"<!-- dev-review-bot:missing-context:{follow_up_id} -->",
                ]),
            })
    return comments


def validate_findings(data: object, manifest: dict, impact: dict) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise EvidenceError("Expected findings array")
    findings = data["findings"]
    if len(findings) > 7:
        raise EvidenceError("At most seven findings may be proposed")
    ids: set[str] = set()
    validated: list[dict] = []
    for finding in findings:
        if not isinstance(finding, dict):
            raise EvidenceError("Finding must be an object")
        ident = required_text(finding.get("id"), "finding.id")
        if not re.fullmatch(r"F[1-9]\d*", ident):
            raise EvidenceError("finding.id must use the F1, F2, ... format")
        if ident in ids:
            raise EvidenceError(f"Duplicate finding id: {ident}")
        ids.add(ident)
        category = required_text(finding.get("category"), "finding.category")
        if category not in {"cross_repo", "contract", "deploy", "invariant", "local"}:
            raise EvidenceError(f"Unsupported finding category: {category}")
        severity = required_text(finding.get("severity"), "finding.severity")
        if severity not in _SEVERITIES - {"question"}:
            raise EvidenceError("Finding severity must be blocking, suggestion, or nit")
        if manifest.get("review_plan") or manifest.get("format") == "custom":
            dimensions = finding.get("source_dimensions")
            planned = {item["name"] for item in manifest.get("review_plan", {}).get("passes", [])}
            if (not isinstance(dimensions, list) or not dimensions
                    or any(not isinstance(name, str) or name not in planned for name in dimensions)
                    or len(set(dimensions)) != len(dimensions)):
                raise EvidenceError("Findings need unique source_dimensions from the review plan")
        for field in ("claim", "trigger", "impact", "suggested_fix"):
            required_text(finding.get(field), f"finding.{field}")
        expected_result = required_text(finding.get("expected_result"), "finding.expected_result")
        actual_result = required_text(finding.get("actual_result"), "finding.actual_result")
        scenario = validate_scenario(finding.get("scenario"), "finding.scenario")
        location = finding.get("location")
        if not isinstance(location, dict):
            raise EvidenceError("finding.location must be an object")
        if location.get("repo") != manifest["pr"]["repo"]:
            raise EvidenceError("Finding location must be in the PR repository")
        if location.get("file") not in impact["changed_files"]:
            raise EvidenceError("Finding location must be a changed file")
        side = location.get("side", "added")
        if side not in {"added", "removed"}:
            raise EvidenceError("finding.location.side must be added or removed")
        if not any(
            item["file"] == location["file"] and item["line"] == location.get("line")
            and item["side"] == side
            for item in changed_lines(Path(manifest["pr"]["diff_path"]).read_text())
        ):
            raise EvidenceError("Finding location must be a changed PR line")
        location_sha = manifest["pr"]["base_sha"] if side == "removed" else manifest["pr"]["head_sha"]
        location_ref = validate_ref({**location, "sha": location_sha}, manifest)
        location_ref["side"] = side
        evidence = validate_evidence(finding.get("evidence"), manifest, "finding.evidence")
        refs = evidence["refs"]
        if category == "cross_repo" and not any(
            ref["repo"] != manifest["pr"]["repo"] and is_related_code_ref(ref, manifest)
            for ref in finding["evidence"]["refs"]
        ):
            raise EvidenceError("Cross-repository finding needs a related-repository code reference")
        validated.append({**finding, "severity": severity,
                          "expected_result": expected_result,
                          "actual_result": actual_result,
                          "scenario": [step.strip() for step in scenario],
                          "location": location_ref, "refs": refs,
                          "evidence": evidence})
    return validated


def expected_feedback_comments(manifest: dict, ledger: list[dict],
                               reconsider_keys: set[str] | None = None) -> dict[str, dict]:
    reconsider_keys = reconsider_keys or set()
    comments = manifest.get("participant_comments", [])
    if not isinstance(comments, list):
        raise EvidenceError("manifest.participant_comments must be an array")
    by_key = {}
    for comment in comments:
        if not isinstance(comment, dict):
            raise EvidenceError("Participant comment must be an object")
        key = required_text(comment.get("comment_key"), "participant comment_key")
        if key in by_key:
            raise EvidenceError(f"Duplicate participant comment: {key}")
        by_key[key] = comment
    prior = {entry.get("source_comment_key"): entry for entry in ledger
             if isinstance(entry, dict) and isinstance(entry.get("source_comment_key"), str)}
    return {
        key: comment for key, comment in by_key.items()
        if (key not in prior or prior[key].get("source_comment_updated_at") != comment.get("updated_at")
            or (key in reconsider_keys and prior[key].get("status") == "informational"
                and not prior[key].get("human_decision")))
    }


def validate_review_coverage(manifest: dict, results: object, ledger: list[dict]) -> None:
    """Require every suppressed duplicate to remain visible as an open comment."""
    plan = manifest.get("review_plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("passes"), list) or not plan["passes"]:
        raise EvidenceError("A full review needs a non-empty review plan")
    merged = merge_results(plan, results)
    if not merged["completed_dimensions"]:
        raise EvidenceError("No review dimension completed")
    if merged["failed_dimensions"]:
        raise EvidenceError("Cannot publish a review with failed dimensions: "
                            + ", ".join(merged["failed_dimensions"]))
    comments = {item["comment_key"]: item for item in manifest.get("participant_comments", [])}
    for key in merged["duplicate_comment_keys"]:
        comment = comments.get(key)
        if comment is None or not isinstance(comment.get("updated_at"), str) or not any(
            entry.get("source_comment_key") == key
            and entry.get("source_comment_updated_at") == comment.get("updated_at")
            and entry.get("status") == "open"
            for entry in ledger
        ):
            raise EvidenceError(f"Suppressed duplicate {key} must be tracked as an open comment")


def human_decision_target(comment: dict, manifest: dict, ledger: list[dict]) -> dict | None:
    """Bind a human decision to the inline review comment it directly replies to."""
    parent_finding_id = comment.get("parent_finding_id")
    if (isinstance(parent_finding_id, str)
            and re.fullmatch(r"F[1-9]\d*", parent_finding_id)
            and any(entry.get("id") == parent_finding_id for entry in ledger)):
        return {"finding_id": parent_finding_id}
    parent_id = comment.get("in_reply_to_id")
    if type(parent_id) is not int or parent_id < 1:
        return None
    parent_key = f"review-comment:{parent_id}"
    if any(entry.get("source_comment_key") == parent_key for entry in ledger):
        return {"comment_key": parent_key}
    participant_keys = {
        item.get("comment_key") for item in manifest.get("participant_comments", [])
        if isinstance(item, dict)
    }
    if parent_key in participant_keys:
        return {"comment_key": parent_key}
    review_context = manifest.get("review_context") or {}
    threads = review_context.get("finding_threads", []) if isinstance(review_context, dict) else []
    for thread_comment in threads:
        if not isinstance(thread_comment, dict) or thread_comment.get("id") != parent_id:
            continue
        body = thread_comment.get("body")
        if isinstance(body, str):
            match = re.search(r"<!-- dev-review-bot:fabric-access-finding:(F[1-9]\d*) -->", body)
            if match and any(entry.get("id") == match.group(1) for entry in ledger):
                return {"finding_id": match.group(1)}
    return None


def validate_participant_feedback(data: object, manifest: dict, ledger: list[dict],
                                  reconsider_keys: set[str] | None = None) -> list[dict]:
    """Require a disposition for each new, edited, or reconsidered comment."""
    if not isinstance(data, dict) or not isinstance(data.get("participant_feedback"), list):
        raise EvidenceError("Expected participant_feedback array")
    expected = expected_feedback_comments(manifest, ledger, reconsider_keys)
    by_key = {}
    for item in data["participant_feedback"]:
        if not isinstance(item, dict):
            raise EvidenceError("Participant feedback entry must be an object")
        key = required_text(item.get("comment_key"), "participant_feedback.comment_key")
        if key not in expected or key in by_key:
            raise EvidenceError(f"Unexpected or duplicate participant feedback: {key}")
        disposition = item.get("disposition")
        if disposition not in {"accepted", "addressed", "rejected", "informational", "follow-up"}:
            raise EvidenceError(f"Unsupported participant feedback disposition: {disposition}")
        summary = required_text(item.get("summary"), "participant_feedback.summary")
        if len(summary) > 500:
            raise EvidenceError("Participant feedback summary exceeds 500 characters")
        reason = required_text(item.get("reason"), "participant_feedback.reason")
        if len(reason) > 1200:
            raise EvidenceError("Participant feedback reason exceeds 1200 characters")
        human_decision = item.get("human_decision")
        decision_target = None
        if human_decision is not None:
            if not isinstance(human_decision, str) or human_decision not in {"accepted", "rejected"}:
                raise EvidenceError("participant_feedback.human_decision must be accepted or rejected")
            source_comment = expected[key]
            author = source_comment.get("author")
            if (source_comment.get("author_type") != "User"
                    or not isinstance(author, str) or author.casefold().endswith("[bot]")):
                raise EvidenceError("Only a human-authored comment can accept or reject a suggestion")
            decision_target = human_decision_target(source_comment, manifest, ledger)
            if decision_target is None:
                raise EvidenceError("A human decision must reply directly to a tracked inline review comment")
        refs = []
        if disposition == "addressed":
            raw_refs = item.get("refs")
            if not isinstance(raw_refs, list) or not raw_refs:
                raise EvidenceError("Addressed participant feedback needs pinned code references")
            refs = [validate_ref(ref, manifest) for ref in raw_refs]
        elif item.get("refs") not in (None, []):
            raise EvidenceError("Only addressed participant feedback may include refs")
        by_key[key] = {
            "comment_key": key, "disposition": disposition,
            "summary": summary, "reason": reason, "refs": refs,
            "human_decision": human_decision,
            "decision_target": decision_target,
        }
    if set(by_key) != set(expected):
        missing = sorted(set(expected) - set(by_key))
        raise EvidenceError("Every new or edited participant comment needs a disposition: "
                            + ", ".join(missing[:10]))
    return list(by_key.values())


def classify_participant_feedback(feedback: list[dict], data: object) -> list[dict]:
    """Independently check each new or edited comment disposition."""
    if not isinstance(data, dict) or not isinstance(data.get("feedback_verdicts"), list):
        raise EvidenceError("Expected feedback_verdicts array")
    expected = {item["comment_key"]: item for item in feedback}
    by_key = {}
    for verdict in data["feedback_verdicts"]:
        if not isinstance(verdict, dict):
            raise EvidenceError("Participant feedback verdict must be an object")
        key = required_text(verdict.get("comment_key"), "feedback_verdict.comment_key")
        status = verdict.get("status")
        if key not in expected or key in by_key or status not in {"confirmed", "refuted", "uncertain"}:
            raise EvidenceError(f"Unexpected or invalid participant feedback verdict: {key}")
        required_text(verdict.get("refutation_check"), "feedback_verdict.refutation_check")
        required_text(verdict.get("reason"), "feedback_verdict.reason")
        by_key[key] = verdict
    if set(by_key) != set(expected):
        raise EvidenceError("Verifier must return exactly one verdict per new or edited participant comment")
    result = []
    for item in feedback:
        verdict = by_key.get(item["comment_key"])
        disposition = item["disposition"]
        status_note = item["reason"]
        status = {
            "accepted": "open", "addressed": "addressed",
            # The model's assessment is not a human rejection. Keep the source
            # comment open until a human rejects it or code verifies it fixed.
            "rejected": "open", "informational": "informational",
            "follow-up": "open",
        }[disposition]
        if verdict:
            if verdict["status"] == "confirmed":
                status_note = verdict["reason"]
            elif verdict["status"] == "refuted":
                status = "open"
                disposition = "follow-up"
                status_note = "Independent verification did not confirm the proposed disposition: " + verdict["reason"]
            else:
                status = "open"
                disposition = "follow-up"
                status_note = "Independent verification was uncertain; follow-up is required: " + verdict["reason"]
        # A verified human's explicit decision is authoritative; the verifier
        # assesses the comment's technical disposition, not the human's intent.
        human_decision = item.get("human_decision")
        result.append({**item, "disposition": disposition, "status": status,
                       "status_note": status_note, "human_decision": human_decision})
    return result


def merge_participant_feedback(ledger: list[dict], feedback: list[dict], manifest: dict) -> list[dict]:
    comments = {item["comment_key"]: item for item in manifest.get("participant_comments", [])}
    existing = {item.get("source_comment_key"): item for item in ledger
                if isinstance(item, dict) and isinstance(item.get("source_comment_key"), str)}
    next_id = max((int(item["id"][1:]) for item in ledger
                   if isinstance(item.get("id"), str) and re.fullmatch(r"C[1-9]\d*", item["id"])), default=0) + 1
    updated = list(ledger)
    indexes = {item.get("source_comment_key"): index for index, item in enumerate(updated)
               if isinstance(item, dict) and isinstance(item.get("source_comment_key"), str)}
    # Human decisions expire when either the decision comment is edited/deleted
    # or the comment it addressed changes. Legacy automated rejections become
    # open items because only a human decision may reject participant feedback.
    for entry in updated:
        decision = entry.get("human_decision")
        if isinstance(decision, dict):
            decision_comment = comments.get(decision.get("comment_key"))
            source_key = entry.get("source_comment_key")
            source_comment = comments.get(source_key)
            if (decision_comment is None
                    or decision_comment.get("updated_at") != decision.get("updated_at")
                    or (source_key is not None and (
                        source_comment is None
                        or source_comment.get("updated_at") != entry.get("source_comment_updated_at")
                    ))):
                if entry.get("status") == "rejected":
                    entry["status"] = "open"
                entry.pop("human_decision", None)
        if (entry.get("category") == "participant_feedback"
                and entry.get("status") == "rejected"
                and not entry.get("human_decision")):
            entry["status"] = "open"
    for item in feedback:
        comment = comments[item["comment_key"]]
        previous = existing.get(item["comment_key"])
        edited = (previous is not None
                  and previous.get("source_comment_updated_at") != comment.get("updated_at"))
        if edited:
            old_index = indexes[item["comment_key"]]
            updated[old_index] = {
                **updated[old_index],
                "status": "superseded",
                "disposition": "informational",
                "status_note": "The author edited this comment; the latest version is tracked separately.",
            }
        ident = previous["id"] if previous and not edited else f"C{next_id}"
        if previous is None or edited:
            next_id += 1
        is_decision_comment = item.get("human_decision") is not None
        entry = {
            "id": ident,
            "status": "informational" if is_decision_comment else item["status"],
            "severity": "suggestion",
            "category": "participant_feedback",
            "source_dimensions": ["participant-feedback"],
            "source": comment["source"],
            "source_author": comment["author"],
            "source_avatar_url": comment.get("avatar_url"),
            "source_comment_key": item["comment_key"],
            "source_comment_url": comment["url"],
            "source_comment_updated_at": comment["updated_at"],
            "claim": item["summary"],
            "status_note": item["status_note"],
            "disposition": "informational" if is_decision_comment else item["disposition"],
            "first_flagged_sha": previous.get("first_flagged_sha", manifest["pr"]["head_sha"]) if previous else manifest["pr"]["head_sha"],
            "last_checked_sha": manifest["pr"]["head_sha"],
        }
        if comment.get("author_type") in {"User", "Bot"}:
            entry["source_author_type"] = comment["author_type"]
        if item["status"] == "addressed":
            entry["status_evidence"] = {"explanation": item["reason"], "refs": item["refs"]}
        if item["comment_key"] in indexes and not edited:
            updated[indexes[item["comment_key"]]] = entry
        else:
            indexes[item["comment_key"]] = len(updated)
            updated.append(entry)
    for item in feedback:
        decision_status = item.get("human_decision")
        target = item.get("decision_target")
        if decision_status is None or not isinstance(target, dict):
            continue
        if "finding_id" in target:
            target_entry = next((entry for entry in updated
                                 if entry.get("id") == target["finding_id"]), None)
        else:
            target_entry = next((entry for entry in updated
                                 if entry.get("source_comment_key") == target.get("comment_key")), None)
        if target_entry is None or target_entry.get("status") != "open":
            continue
        comment = comments[item["comment_key"]]
        decision = {
            "status": decision_status,
            "author_type": comment.get("author_type"),
            "author": comment["author"],
            "url": comment["url"],
            "comment_key": item["comment_key"],
            "updated_at": comment["updated_at"],
            "summary": item["summary"],
        }
        if comment.get("avatar_url"):
            decision["avatar_url"] = comment["avatar_url"]
        target_entry["human_decision"] = decision
        if decision_status == "rejected":
            target_entry["status"] = "rejected"
            target_entry["status_note"] = f"Human @{comment['author']} explicitly rejected this suggestion."
    return updated


def classify_findings(findings: list[dict], data: object) -> tuple[list[dict], list[dict]]:
    """Separate confirmed findings from verifier-rejected candidates."""
    if not isinstance(data, dict) or not isinstance(data.get("verdicts"), list):
        raise EvidenceError("Expected verifier verdicts array")
    verdicts = data["verdicts"]
    by_id = {}
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            raise EvidenceError("Verdict must be an object")
        ident = required_text(verdict.get("finding_id"), "verdict.finding_id")
        status = verdict.get("status")
        if ident in by_id or status not in {"confirmed", "refuted", "uncertain"}:
            raise EvidenceError(f"Duplicate or invalid verdict: {ident}")
        required_text(verdict.get("refutation_check"), "verdict.refutation_check")
        required_text(verdict.get("reason"), "verdict.reason")
        by_id[ident] = verdict
    if set(by_id) != {finding["id"] for finding in findings}:
        raise EvidenceError("Verifier must return exactly one verdict per finding")
    accepted = [finding for finding in findings if by_id[finding["id"]]["status"] == "confirmed"]
    rejected = [
        {
            **finding,
            "status": "rejected",
            "status_note": by_id[finding["id"]]["reason"],
        }
        for finding in findings
        if by_id[finding["id"]]["status"] == "refuted"
    ]
    return accepted, rejected


def confirmed(findings: list[dict], data: object) -> list[dict]:
    return classify_findings(findings, data)[0]


def render_inline_comments(findings: list[dict]) -> list[dict]:
    """Render validated findings as line-anchored GitHub review comments."""
    comments = []
    for finding in findings:
        if finding.get("source_comment_key"):
            continue
        location = finding["location"]
        side = "RIGHT" if location["side"] == "added" else "LEFT"
        body_parts = [
            f"**[{finding['id']}]** {finding['claim']}",
            f"**Severity:** {finding['severity']}",
            f"**Dimension:** {dimension_label(finding)}",
            f"**Location:** `{location['file']}:{location['line']}`",
            f"**Trigger:** {finding['trigger']}",
            "**Scenario:**\n" + "\n".join(
                f"{index}. {step}" for index, step in enumerate(finding["scenario"], 1)
            ),
            f"**Expected result:** {finding['expected_result']}",
            f"**Actual result:** {finding['actual_result']}",
            f"**Impact:** {finding['impact']}",
            f"**Evidence:** {link_evidence(finding['evidence']['explanation'], finding['refs'])}",
        ]
        body_parts.extend([
            f"**Suggested fix:** {finding['suggested_fix']}",
            f"<!-- dev-review-bot:fabric-access-finding:{finding['id']} -->",
        ])
        body = "\n\n".join(body_parts)
        comments.append({
            "id": finding["id"],
            "path": location["file"],
            "line": location["line"],
            "side": side,
            "body": body,
        })
    return comments


def validate_pr_summary(data: object, manifest: dict) -> str:
    """Return a concise, single-line description of what the PR changes."""
    if not isinstance(data, dict):
        raise EvidenceError("Expected findings object")
    summary = data.get("pr_summary")
    if summary is None:
        summary = manifest.get("pr", {}).get("title")
        if not isinstance(summary, str) or not summary.strip():
            summary = "This PR updates the reviewed code."
        summary = " ".join(summary.split())
        if len(summary) > 280:
            summary = summary[:277].rsplit(" ", 1)[0].rstrip() + "..."
        return summary
    if not isinstance(summary, str) or not summary.strip():
        raise EvidenceError("pr_summary must be a non-empty sentence")
    summary = " ".join(summary.split())
    if len(summary) > 280:
        raise EvidenceError("pr_summary must not exceed 280 characters")
    if "<!--" in summary or "-->" in summary:
        raise EvidenceError("pr_summary must not contain HTML comments")
    return summary


def validate_risk_assessment(data: object, manifest: dict,
                             *, allow_stale: bool = False) -> dict:
    """Validate a classifier result and bind it to changed files and revision."""
    if not isinstance(data, dict):
        raise EvidenceError("Risk assessment must be a JSON object")
    required = {"risk", "explanation", "evidence_files"}
    optional = {"head_sha", "base_sha", "stale"}
    if not required <= data.keys() or not data.keys() <= (required | optional):
        raise EvidenceError("Risk assessment has an unsupported shape")
    level = data.get("risk")
    if not isinstance(level, str) or level not in {"low", "medium", "high"}:
        raise EvidenceError("Risk must be low, medium, or high")
    explanation = required_text(data.get("explanation"), "risk_assessment.explanation")
    if len(explanation) > 1000 or "<!--" in explanation or "-->" in explanation:
        raise EvidenceError("Risk explanation is too long or contains an HTML comment")
    files = data.get("evidence_files")
    if (not isinstance(files, list) or not 1 <= len(files) <= 8
            or any(not isinstance(path, str) or not path.strip() for path in files)):
        raise EvidenceError("Risk assessment needs one to eight changed evidence files")
    files = [path.strip() for path in files]
    if len(files) != len(set(files)):
        raise EvidenceError("Risk evidence files must be unique")
    pr = manifest.get("pr", {})
    head, base = pr.get("head_sha"), pr.get("base_sha")
    if not isinstance(head, str) or not isinstance(base, str):
        raise EvidenceError("Risk assessment needs pinned PR revisions")
    assessed_head, assessed_base = data.get("head_sha", head), data.get("base_sha", base)
    if (not isinstance(assessed_head, str) or not isinstance(assessed_base, str)
            or not re.fullmatch(r"[0-9a-f]{40}", assessed_head)
            or not re.fullmatch(r"[0-9a-f]{40}", assessed_base)):
        raise EvidenceError("Risk assessment revision is invalid")
    stale = assessed_head != head or assessed_base != base
    if stale and not allow_stale:
        raise EvidenceError("Risk assessment does not match the current PR revision")
    if not stale:
        changed_files = {item["file"] for item in changed_lines(Path(pr["diff_path"]).read_text())}
        for item in pr.get("file_inventory", []):
            if isinstance(item, dict):
                changed_files.update(path for path in item.get("paths", [])
                                     if isinstance(path, str) and path)
        if any(path not in changed_files for path in files):
            raise EvidenceError("Risk evidence_files must name files changed in this PR")
    result = {
        "risk": level,
        "explanation": explanation,
        "evidence_files": files,
        "head_sha": assessed_head,
        "base_sha": assessed_base,
        "stale": stale,
    }
    ensure_public_content(json.dumps(result, ensure_ascii=False), "Risk assessment")
    return result


STATUS_ICONS = {
    "Pending": "⏳",
    "Accepted": "👍",
    "Addressed": "✅",
    "Rejected": "✕",
}

SEVERITY_ICONS = {"blocking": "🔶", "suggestion": "🔹", "nit": "▫️"}
PRIORITY_ICONS = {"0": "🟥", "1": "🔶", "2": "🔹", "3": "▫️"}


def finding_disposition(item: dict) -> str | None:
    """Map internal ledger state to the four user-visible comment statuses."""
    status = str(item.get("status", "open"))
    if status == "addressed":
        return "Addressed"
    if status in {"informational", "superseded"}:
        return None
    decision = item.get("human_decision")
    if isinstance(decision, dict) and decision.get("status") in {"accepted", "rejected"}:
        return str(decision["status"]).title()
    if item.get("category") == "participant_feedback":
        # The classifier's accepted/rejected dispositions are its own
        # assessment, not a human approval or rejection.
        return "Pending"
    if status == "open":
        return "Pending"
    # Verifier-refuted code candidates never became published comments.
    return None


def _plain_text(value: object, limit: int = 1600) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


def _safe_avatar(value: object) -> str | None:
    if isinstance(value, str) and value.startswith("https://avatars.githubusercontent.com/"):
        return value
    return None


def _source_details(item: dict, manifest: dict) -> tuple[str, str, str | None]:
    source = item.get("source")
    avatar = _safe_avatar(item.get("source_avatar_url"))
    author_type = item.get("source_author_type")
    if not isinstance(source, str) or not source.strip():
        reviewer = manifest.get("review_bot") or {}
        login = reviewer.get("login") if isinstance(reviewer, dict) else None
        source = "Review bot · Rehor" if login == "platex-rehor-bot" else "Review bot"
        avatar = avatar or _safe_avatar(reviewer.get("avatar_url") if isinstance(reviewer, dict) else None)
        author_type = "Bot"
    if author_type not in {"User", "Bot"}:
        author = item.get("source_author")
        author_type = "User" if isinstance(source, str) and source.startswith("Human ") else (
            "Bot" if isinstance(author, str) and author.casefold().endswith("[bot]") else "Unknown"
        )
    icon = "👤" if author_type == "User" else "🤖" if author_type == "Bot" else "💬"
    return icon, _plain_text(source, 120), avatar


def _source_image(icon: str, avatar: str | None, source: str) -> str:
    if avatar:
        label = html_escape(source, quote=True)
        return (f'<img src="{html_escape(avatar, quote=True)}" width="18" height="18" '
                f'align="absmiddle" alt="{label}" title="{label}">')
    return f'<span title="{html_escape(source, quote=True)}">{icon}</span>'


def _comment_link(item: dict, manifest: dict) -> str:
    repo, number = manifest["pr"]["repo"], manifest["pr"]["number"]
    prefix = f"https://github.com/{repo}/pull/{number}#"
    url = item.get("source_comment_url")
    if isinstance(url, str) and url.startswith(prefix):
        return f'<a href="{html_escape(url, quote=True)}">Thread</a>'
    ident = item.get("id")
    if isinstance(ident, str) and re.fullmatch(r"F[1-9]\d*", ident):
        return f'<a href="review-comment:{html_escape(ident, quote=True)}">Thread</a>'
    return "Thread unavailable"


def _decision_details(item: dict, manifest: dict) -> list[str]:
    decision = item.get("human_decision")
    if not isinstance(decision, dict):
        return []
    status = str(decision.get("status", "")).title()
    author = _plain_text(decision.get("author"), 120)
    url = decision.get("url")
    link = ""
    repo, number = manifest["pr"]["repo"], manifest["pr"]["number"]
    key = decision.get("comment_key")
    match = re.fullmatch(r"review-comment:([1-9]\d*)", key or "")
    expected_url = (
        f"https://github.com/{repo}/pull/{number}#discussion_r{match.group(1)}"
        if match else None
    )
    if isinstance(url, str) and url == expected_url:
        link = f' · <a href="{html_escape(url, quote=True)}">Decision comment</a>'
    summary = _plain_text(decision.get("summary"))
    text = f"Human @{author} explicitly {status.lower()} this suggestion."
    if summary:
        text += f" {summary}"
    return [f"<p><strong>Human decision</strong> · {html_escape(text, quote=False)}{link}</p>"]


def _inline_text(value: str) -> str:
    """Render code spans and GitHub links without allowing arbitrary HTML."""
    pattern = re.compile(r"`([^`\n]+)`|\[([^\]\n]+)\]\((https://github\.com/[^\s)]+)\)")
    parts = []
    position = 0
    for match in pattern.finditer(value):
        parts.append(html_escape(value[position:match.start()], quote=False))
        if match.group(1) is not None:
            parts.append(f"<code>{html_escape(match.group(1), quote=False)}</code>")
        else:
            parts.append(
                f'<a href="{html_escape(match.group(3), quote=True)}">'
                f'{html_escape(match.group(2), quote=False)}</a>'
            )
        position = match.end()
    parts.append(html_escape(value[position:], quote=False))
    return "".join(parts)


def _evidence_links(value: object) -> str:
    if not isinstance(value, list):
        return ""
    links = []
    for ref in value:
        if not isinstance(ref, dict):
            continue
        repo, sha = ref.get("repo"), ref.get("sha")
        path, line = ref.get("file"), ref.get("line")
        if (not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)
                or not isinstance(path, str) or not path or ".." in path.split("/")
                or not isinstance(line, int) or isinstance(line, bool) or line < 1):
            continue
        href = f"https://github.com/{repo}/blob/{sha}/{quote(path, safe='/')}#L{line}"
        label = f"{repo}/{path}:{line}"
        links.append(f'<a href="{html_escape(href, quote=True)}">{html_escape(label, quote=False)}</a>')
    return ", ".join(links)


def _location_link(item: dict, manifest: dict) -> str:
    location = item.get("location")
    if not isinstance(location, dict) or location.get("repo") != manifest["pr"]["repo"]:
        return ""
    path, line, sha = location.get("file"), location.get("line"), location.get("sha")
    if sha is None and location.get("side") == "added":
        sha = item.get("first_flagged_sha")
    if (not isinstance(path, str) or not path or ".." in path.split("/")
            or not isinstance(line, int) or isinstance(line, bool) or line < 1
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)):
        return ""
    url = f'https://github.com/{manifest["pr"]["repo"]}/blob/{sha}/{quote(path, safe="/")}#L{line}'
    label = f"{path.rsplit('/', 1)[-1]}:{line}"
    return f'📍 <a href="{html_escape(url, quote=True)}"><code>{html_escape(label)}</code></a>'


def _severity_icon(item: dict, manifest: dict) -> str:
    ident = item.get("id")
    if item.get("category") != "participant_feedback" and not (isinstance(ident, str) and ident.startswith("C")):
        return SEVERITY_ICONS.get(item.get("severity"), "")
    key, updated_at = item.get("source_comment_key"), item.get("source_comment_updated_at")
    comments = manifest.get("participant_comments")
    if not isinstance(key, str) or not isinstance(updated_at, str) or not isinstance(comments, list):
        return ""
    for comment in comments:
        if (isinstance(comment, dict) and comment.get("comment_key") == key
                and comment.get("updated_at") == updated_at
                and isinstance(comment.get("body"), str)):
            match = re.match(r"^\s*(?:\*\*)?\[P([0-3])\]", comment["body"], re.IGNORECASE)
            return PRIORITY_ICONS[match.group(1)] if match else ""
    return ""


def _close_when(item: dict, status: str) -> str:
    if status == "Addressed":
        return ("The review bot verified the fix against pinned code. The inline thread is resolved "
                "after this status is published; top-level PR comments have no thread to resolve.")
    if status == "Rejected":
        return ("A human explicitly declined the suggestion. The bot resolves its inline review thread "
                "after publishing this status; top-level PR comments have no thread to resolve.")
    if status == "Accepted":
        return ("A human agreed. Implement the expected change and run `/review-bot verify`; "
                "the finding stays open until the verifier confirms the fix.")
    expected = _plain_text(item.get("expected_result"))
    action = f"Implement the expected behavior: {expected}. " if expected else "Implement the requested change. "
    return (action + "Then run `/review-bot verify`. A human may reply directly to the original inline "
            "comment to agree (it stays open) or decline (the thread is resolved).")


def render_review_comment(item: dict, manifest: dict) -> list[str]:
    ident = _plain_text(item.get("id"), 40)
    status = finding_disposition(item)
    if status is None:
        return []
    source_icon, source, avatar = _source_details(item, manifest)
    source_html = _source_image(source_icon, avatar, source)
    author = item.get("source_author")
    if not author and not item.get("source"):
        reviewer = manifest.get("review_bot")
        author = reviewer.get("login") if isinstance(reviewer, dict) else None
    if isinstance(author, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", author):
        source_html = f'<a href="https://github.com/{author}">{source_html}</a>'
    raw_claim = item.get("claim")
    claim = _plain_text(raw_claim or "Review comment", 140)
    severity = _severity_icon(item, manifest)
    priority = f" · {severity}" if severity else ""
    summary = (
        f"<code>{html_escape(ident, quote=False)}</code> · {STATUS_ICONS[status]}{priority} · "
        f"{source_html} · <strong>{html_escape(claim, quote=False)}</strong>"
    )
    location = _location_link(item, manifest)
    metadata = " · ".join(part for part in (location, f"💬 {_comment_link(item, manifest)}") if part)
    parts = [f"<p>{metadata}</p>"]
    if not raw_claim:
        parts.append(
            "<p><strong>Details</strong> · This item predates expanded summaries. "
            "Open its linked discussion for the original comment.</p>"
        )
    if item.get("source_comment_url"):
        if raw_claim:
            parts.append(f"<p><strong>What it means</strong> · {html_escape(claim, quote=False)}</p>")
        assessment = _plain_text(item.get("status_note"))
        if assessment:
            parts.append(
                f"<p><strong>Review bot assessment</strong> · "
                f"{_inline_text(assessment)}</p>"
            )
    else:
        parts.append(
            f"<p><strong>Review dimension</strong> · "
            f"{html_escape(dimension_label(item), quote=False)}</p>"
        )
        severity = _plain_text(item.get("severity"))
        if severity:
            parts.append(f"<p><strong>Severity</strong> · {html_escape(severity, quote=False)}</p>")
        assessment = _plain_text(item.get("status_note"))
        if assessment:
            parts.append(
                f"<p><strong>Review bot assessment</strong> · "
                f"{_inline_text(assessment)}</p>"
            )
        trigger = _plain_text(item.get("trigger"))
        actual = _plain_text(item.get("actual_result"))
        what = " ".join(part for part in (f"When {trigger}." if trigger else "", actual) if part)
        if raw_claim:
            parts.append(f"<p><strong>What the comment says</strong> · {html_escape(claim, quote=False)}</p>")
            if what:
                parts.append(f"<p><strong>When it happens</strong> · {html_escape(what, quote=False)}</p>")
        elif what:
            parts.append(f"<p><strong>When it happens</strong> · {html_escape(what, quote=False)}</p>")
        expected = _plain_text(item.get("expected_result"))
        if expected:
            parts.append(f"<p><strong>Expected behavior</strong> · {html_escape(expected, quote=False)}</p>")
        impact = _plain_text(item.get("impact"))
        if impact:
            parts.append(f"<p><strong>Why it matters</strong> · {html_escape(impact, quote=False)}</p>")
        fix = _plain_text(item.get("suggested_fix"))
        if fix:
            parts.append(f"<p><strong>Suggested fix</strong> · {html_escape(fix, quote=False)}</p>")
    status_evidence = item.get("status_evidence")
    if isinstance(status_evidence, dict) and isinstance(status_evidence.get("explanation"), str):
        parts.append(
            f"<p><strong>Fix verification</strong> · "
            f"{html_escape(_plain_text(status_evidence['explanation']), quote=False)}</p>"
        )
        evidence_links = _evidence_links(status_evidence.get("refs"))
        if evidence_links:
            parts.append(f"<p><strong>Verified code</strong> · {evidence_links}</p>")
    evidence_links = _evidence_links(item.get("refs"))
    if evidence_links:
        parts.append(f"<p><strong>Evidence</strong> · {evidence_links}</p>")
    parts.extend(_decision_details(item, manifest))
    closure_label = "Fix to verify" if status in {"Pending", "Accepted"} else "Resolution"
    parts.append(f"<p><strong>{closure_label}</strong> · {_inline_text(_close_when(item, status))}</p>")
    paragraphs = []
    section_icons = {
        "Review bot assessment": "🔎", "Suggested fix": "🛠️", "Fix to verify": "🛠️", "Resolution": "🛠️",
        "Evidence": "🔗", "Verified code": "🔗", "Fix verification": "🔎", "Human decision": "💬",
    }
    larger_headings = {
        "🔎 <strong>Review bot assessment</strong><br>": "🔎 Assessment",
        "🛠️ <strong>Suggested fix</strong><br>": "🛠️ Suggested fix",
        "🛠️ <strong>Fix to verify</strong><br>": "🛠️ Fix to verify",
        "🔗 <strong>Evidence</strong><br>": "🔗 Evidence",
        "🔗 <strong>Verified code</strong><br>": "🔗 Verified code",
    }
    for part in parts:
        content = part.removeprefix("<p>").removesuffix("</p>")
        for label, icon in section_icons.items():
            if content.startswith(f"<strong>{label}</strong>"):
                content = f"{icon} {content}"
                break
        content = content.replace("</strong> · ", "</strong><br>", 1)
        for prefix, heading in larger_headings.items():
            if content.startswith(prefix):
                paragraphs.append(f"<h3>{heading}</h3>\n<p>{content[len(prefix):]}</p>")
                break
        else:
            paragraphs.append(f"<p>{content}</p>")
    return ["<details>", f"<summary>{summary}</summary>", "", "<br>", "", "<table>",
            '<tbody><tr><td width="720">', *paragraphs,
            "</td></tr></tbody></table>", "", "</details>"]


def review_comment_statuses(findings: list[dict]) -> list[tuple[dict, str]]:
    return [
        (item, status) for item in findings
        if (status := finding_disposition(item)) is not None
    ]


def review_comments(findings: list[dict], manifest: dict) -> list[str]:
    statuses = review_comment_statuses(findings)
    if not statuses:
        return ["No review comments."]
    visible = [item for item, status in statuses if status != "Addressed"]
    addressed = [item for item, status in statuses if status == "Addressed"]
    lines = []
    for item in visible:
        if lines:
            lines.extend(["", "---", ""])
        lines.extend(render_review_comment(item, manifest))
    if addressed:
        if lines:
            lines.extend(["", "---", ""])
        lines.extend(["<details>", f"<summary>✅ <strong>{len(addressed)}</strong> · Findings</summary>", ""])
        for index, item in enumerate(addressed):
            if index:
                lines.extend(["", "---", ""])
            lines.extend(render_review_comment(item, manifest))
        lines.extend(["", "</details>"])
    return lines


def verification_status_line(manifest: dict, command_ids: list[int], verified_at: datetime) -> str:
    """Describe the latest completed verification and link every request it handled."""
    if (not command_ids or any(type(ident) is not int or ident < 1 for ident in command_ids)
            or len(command_ids) != len(set(command_ids))):
        raise EvidenceError("Verification needs unique positive command IDs")
    if verified_at.tzinfo is None:
        raise EvidenceError("Verification time needs a timezone")
    pr = manifest["pr"]
    repo, number, head = pr["repo"], pr["number"], pr["head_sha"]
    timestamp = verified_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    requests = ", ".join(
        f"[request #{ident}](https://github.com/{repo}/pull/{number}#issuecomment-{ident})"
        for ident in command_ids
    )
    return (f"**Last verification:** {timestamp} for "
            f"[head `{head[:12]}`](https://github.com/{repo}/commit/{head}); "
            f"requested by {requests}.")


def render_status_review(manifest: dict, findings: list[dict], review_number: int,
                         summary: str | None = None,
                         last_verification: str | None = None,
                         risk_assessment: dict | None = None) -> str:
    """Render expandable review comments, retaining hidden resume markers."""
    pr = manifest["pr"]
    summary = summary or validate_pr_summary({}, manifest)
    statuses = review_comment_statuses(findings)
    counts = "　·　".join(
        f"{icon} **{sum(status == name for _, status in statuses)}**"
        for name, icon in STATUS_ICONS.items()
    )
    total = len(statuses)
    addressed = sum(status == "Addressed" for _, status in statuses)
    if total:
        percent = (addressed * 100 + total // 2) // total
        filled = (addressed * 10 + total // 2) // total
        percentage = f"**{percent}%**"
    else:
        filled = 0
        percentage = "**—**"
    progress = "🟩" * filled + "⬜" * (10 - filled)
    lines = [
        f"## Review {review_number}",
        "",
        summary,
        "",
        "### Review comments",
        "",
        counts,
        "",
        f"{progress} {percentage}",
        "",
        *review_comments(findings, manifest),
        "",
        "<details>",
        "<summary>How to read the icons</summary>",
        "",
        "| Icon | Meaning |",
        "| --- | --- |",
        "| ⏳ | Awaiting a fix or a human decision. |",
        "| 👍 | A human agreed; the fix still needs verification. |",
        "| ✅ | The bot verified the fix. |",
        "| ✕ | A human declined the change. |",
        "| ⬜ | No verified fix, including declined findings. |",
        "| 🟥 | Critical priority. |",
        "| 🔶 | High priority or blocking finding. |",
        "| 🔹 | Normal priority or suggestion. |",
        "| ▫️ | Low priority or nit. |",
        "",
        "Reply in the original thread to accept or reject a finding. After implementing a fix, "
        "run `/review-bot verify`. The bot resolves inline threads after publishing ✅ or ✕.",
        "",
        "</details>",
    ]
    lines.extend([
        "",
        f"<!-- dev-review-bot:fabric-access-review:{pr['head_sha']}:{pr['base_sha']} -->",
    ])
    return "\n".join(lines) + "\n"


def render_review(manifest: dict, findings: list[dict], summary: str | None = None,
                  risk_assessment: dict | None = None) -> str:
    return render_status_review(manifest, findings, 1, summary,
                                risk_assessment=risk_assessment)


def open_entries(ledger: list[dict]) -> list[dict]:
    return [entry for entry in ledger if entry.get("status") == "open"]


def validate_verifications(data: object, ledger: list[dict], manifest: dict) -> list[dict]:
    """Validate re-checks of currently-open ledger entries against the new revision."""
    if not isinstance(data, dict) or not isinstance(data.get("verifications"), list):
        raise EvidenceError("Expected verifications array")
    current_comments = {item.get("comment_key"): item for item in manifest.get("participant_comments", [])
                        if isinstance(item, dict)}
    expected_ids = {
        entry["id"] for entry in open_entries(ledger)
        if not (entry["id"].startswith("C")
                and entry.get("source_comment_key") in current_comments
                and entry.get("source_comment_updated_at")
                != current_comments[entry["source_comment_key"]].get("updated_at"))
    }
    verifications = data["verifications"]
    by_id: dict[str, dict] = {}
    for item in verifications:
        if not isinstance(item, dict):
            raise EvidenceError("Verification must be an object")
        ident = required_text(item.get("finding_id"), "verification.finding_id")
        if ident not in expected_ids:
            raise EvidenceError(f"Verification targets a finding that is not open: {ident}")
        if ident in by_id:
            raise EvidenceError(f"Duplicate verification: {ident}")
        status = item.get("status")
        if status not in {"addressed", "still_open", "uncertain"}:
            raise EvidenceError(f"Unsupported verification status: {status}")
        explanation = required_text(item.get("explanation"), "verification.explanation")
        refs: list[dict] = []
        if status == "addressed":
            raw_refs = item.get("refs")
            if not isinstance(raw_refs, list) or not raw_refs:
                raise EvidenceError(f"Addressed verification needs at least one pinned ref: {ident}")
            refs = [validate_ref(ref, manifest) for ref in raw_refs]
        by_id[ident] = {"finding_id": ident, "status": status, "explanation": explanation, "refs": refs}
    if set(by_id) != expected_ids:
        raise EvidenceError("Every open finding needs exactly one verification")
    return list(by_id.values())


def confirm_verifications(verifications: list[dict], data: object) -> list[dict]:
    """Require review-verifier confirmation only for 'addressed' claims; pass the rest through."""
    addressed = {v["finding_id"]: v for v in verifications if v["status"] == "addressed"}
    passthrough = [v for v in verifications if v["status"] != "addressed"]
    if not addressed:
        if isinstance(data, dict) and data.get("verdicts"):
            raise EvidenceError("No addressed verifications were proposed; verdicts must be empty")
        return passthrough
    if not isinstance(data, dict) or not isinstance(data.get("verdicts"), list):
        raise EvidenceError("Expected verifier verdicts array")
    verdicts = data["verdicts"]
    by_id: dict[str, dict] = {}
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            raise EvidenceError("Verdict must be an object")
        ident = required_text(verdict.get("finding_id"), "verdict.finding_id")
        status = verdict.get("status")
        if ident in by_id or status not in {"confirmed", "refuted", "uncertain"}:
            raise EvidenceError(f"Duplicate or invalid verdict: {ident}")
        required_text(verdict.get("refutation_check"), "verdict.refutation_check")
        required_text(verdict.get("reason"), "verdict.reason")
        by_id[ident] = verdict
    if set(by_id) != set(addressed):
        raise EvidenceError("Verifier must return exactly one verdict per addressed verification")
    resolved: list[dict] = list(passthrough)
    for ident, verification in addressed.items():
        if by_id[ident]["status"] == "confirmed":
            resolved.append(verification)
        else:
            resolved.append({**verification, "status": "still_open",
                              "explanation": f"Claimed fix not confirmed: {by_id[ident]['reason']}", "refs": []})
    return resolved


def apply_ledger_updates(ledger: list[dict], new_findings: list[dict],
                          resolved_verifications: list[dict], head_sha: str,
                          rejected_findings: list[dict] | None = None) -> list[dict]:
    """Merge this cycle's re-checks and new findings into the persisted ledger."""
    by_id = {v["finding_id"]: v for v in resolved_verifications}
    ledger_ids = [entry["id"] for entry in ledger]
    if len(ledger_ids) != len(set(ledger_ids)):
        raise EvidenceError("Prior ledger contains duplicate finding IDs")
    prior_ids = set(ledger_ids)
    new_ids = [finding["id"] for finding in new_findings]
    new_ids.extend(finding["id"] for finding in rejected_findings or [])
    reused_ids = sorted(prior_ids.intersection(new_ids))
    if reused_ids:
        raise EvidenceError(f"New findings reuse prior ledger IDs: {', '.join(reused_ids)}")
    updated: list[dict] = []
    for entry in ledger:
        if entry.get("status") != "open" or entry["id"] not in by_id:
            updated.append(entry)
            continue
        verification = by_id[entry["id"]]
        merged = {**entry, "last_checked_sha": head_sha}
        if verification["status"] == "addressed":
            merged["status"] = "addressed"
            merged["status_evidence"] = {"explanation": verification["explanation"], "refs": verification["refs"]}
        else:
            merged["status_note"] = verification["explanation"]
        updated.append(merged)
    for finding in new_findings:
        updated.append({
            **finding, "status": "open", "first_flagged_sha": head_sha,
            "last_checked_sha": head_sha, "status_evidence": None, "status_note": None,
        })
    for finding in rejected_findings or []:
        updated.append({
            "id": finding["id"],
            "status": "rejected",
            "severity": finding["severity"],
            "source_dimensions": finding.get("source_dimensions", []),
            "category": finding["category"],
            "status_note": finding["status_note"],
            "first_flagged_sha": head_sha,
            "last_checked_sha": head_sha,
        })
    return updated


def _ref_url(manifest: dict, ref: dict) -> str:
    pr = manifest["pr"]
    if configured_document(ref, manifest):
        return f"https://github.com/{ref['repo']}/blob/{ref['sha']}/{quote(ref['file'], safe='/')}#L{ref['line']}"
    if ref["repo"] == pr["repo"] and ref["sha"] == pr["base_sha"]:
        return f"https://github.com/{pr['repo']}/compare/{pr['base_sha']}...{pr['head_sha']}"
    return f"https://github.com/{ref['repo']}/blob/{ref['sha']}/{quote(ref['file'], safe='/')}#L{ref['line']}"


def _ref_link(manifest: dict, ref: dict) -> str:
    pr = manifest["pr"]
    label = f"{ref['repo']}:{ref['file']}:{ref['line']}"
    if ref["repo"] == pr["repo"] and ref["sha"] == pr["base_sha"]:
        label += " (removed in PR diff)"
    return f"[{label}]({_ref_url(manifest, ref)})"


def link_evidence(explanation: str, refs: list[dict]) -> str:
    """Replace in-text evidence IDs with links to the cited pinned lines."""
    by_id = {ref["id"]: f"[{ref['repo']}:{ref['file']}:{ref['line']}]({ref['url']})" for ref in refs}
    for ref in refs:
        token = f"[{ref['id']}]"
        explanation = explanation.replace(token, by_id[ref["id"]])
    return explanation


def render_ledger(manifest: dict, ledger: list[dict], new_findings: list[dict],
                  update_count: int, summary: str | None = None,
                  last_verification: str | None = None,
                  risk_assessment: dict | None = None) -> str:
    """Render the updated status review with the carried finding ledger."""
    return render_status_review(manifest, ledger, update_count + 1, summary,
                                last_verification, risk_assessment)


def custom_skill_results(manifest: dict, data: object) -> tuple[list[dict], list[dict]]:
    """Require a recorded, completed pass and pinned guide for every formatting skill."""
    names = manifest.get("format_skills")
    passes = manifest.get("review_plan", {}).get("passes", [])
    if (not isinstance(names, list) or not names or any(not isinstance(n, str) or not n for n in names)
            or len(set(names)) != len(names)):
        raise EvidenceError("Custom format needs unique formatting skills")
    guides = {item.get("name"): item.get("guide_path") for item in passes if isinstance(item, dict)}
    if any(not isinstance(guides.get(name), str) or not Path(guides[name]).is_file() for name in names):
        raise EvidenceError("Every formatting skill needs its selected guide")
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise EvidenceError("Custom format needs recorded skill results")
    by_name = {}
    for result in data["results"]:
        if not isinstance(result, dict):
            raise EvidenceError("Skill result must be an object")
        name = result.get("dimension")
        if not isinstance(name, str) or name not in names or name in by_name:
            raise EvidenceError("Skill results must match the formatting skills")
        if (result.get("verdict") not in ("pass", "warn", "fail")
                or result.get("severity") not in ("critical", "high", "medium", "low", "info")
                or not isinstance(result.get("findings"), list)):
            raise EvidenceError(f"Invalid skill result: {name}")
        required_text(result.get("summary"), "skill result.summary")
        by_name[name] = result
    if set(by_name) != set(names):
        raise EvidenceError("Every formatting skill needs a completed result")
    return ([{"name": name, "guide_path": guides[name]} for name in names],
            [by_name[name] for name in names])


def validate_format_verdict(data: object, format_skills: list[dict]) -> None:
    if not isinstance(data, dict) or data.get("status") != "confirmed":
        raise EvidenceError("Custom formatting must be independently confirmed")
    required_text(data.get("refutation_check"), "custom verdict.refutation_check")
    required_text(data.get("reason"), "custom verdict.reason")
    verdicts = data.get("skills")
    if not isinstance(verdicts, list):
        raise EvidenceError("Custom formatting needs a verdict for each skill")
    names = {item["name"] for item in format_skills}
    seen = set()
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            raise EvidenceError("Skill formatting verdict must be an object")
        name = verdict.get("name")
        if not isinstance(name, str) or name not in names or name in seen or verdict.get("status") != "confirmed":
            raise EvidenceError("Every formatting skill must be independently confirmed")
        required_text(verdict.get("refutation_check"), "skill verdict.refutation_check")
        required_text(verdict.get("reason"), "skill verdict.reason")
        seen.add(name)
    if seen != names:
        raise EvidenceError("Every formatting skill must be independently confirmed")


def render_custom(manifest: dict, ledger: list[dict], new_findings: list[dict],
                  update_count: int, data: object,
                  summary: str | None = None,
                  risk_assessment: dict | None = None) -> tuple[str, list[dict]]:
    """Validate skill-formatted inline comments and use the shared status template."""
    if not isinstance(data, dict):
        raise EvidenceError("Custom format must be an object")
    entries = {entry["id"]: entry for entry in ledger}
    added = {finding["id"]: finding for finding in new_findings}
    format_skills = set(manifest.get("format_skills", []))
    custom_expected = {
        ident for ident, finding in added.items()
        if format_skills.intersection(finding.get("source_dimensions", []))
    }
    inline = data.get("inline_comments")
    if not isinstance(inline, list):
        raise EvidenceError("Custom format needs an inline_comments array")
    comments = []
    inline_ids: set[str] = set()
    for item in inline:
        if not isinstance(item, dict):
            raise EvidenceError("Custom inline comment must be an object")
        ident = item.get("finding_id")
        skill = item.get("skill")
        text = required_text(item.get("text"), "custom inline text")
        if not isinstance(ident, str) or ident not in custom_expected or ident in inline_ids or f"[{ident}]" not in text:
            raise EvidenceError("Custom inline comments must identify each selected-skill finding once")
        if (not isinstance(skill, str) or skill not in format_skills
                or skill not in added[ident].get("source_dimensions", [])):
            raise EvidenceError("Custom inline comment must name one selected source skill for the finding")
        if f"**Dimension:** {dimension_label(added[ident])}" not in text:
            raise EvidenceError("Custom inline comment must state its dimension")
        finding = added[ident]
        labels = ("Severity", "Dimension", "Location", "Trigger", "Scenario",
                  "Expected result", "Actual result", "Impact", "Evidence", "Suggested fix")
        if any(f"**{label}:**" not in text for label in labels):
            raise EvidenceError("Custom inline comment must include all bold finding labels and a real scenario")
        if f"**Severity:** {finding['severity']}" not in text:
            raise EvidenceError("Custom inline comment must use the validated severity")
        if not contains_in_order(text, finding["scenario"]):
            raise EvidenceError("Custom inline comment must include every scenario step in order")
        if (f"**Expected result:** {finding['expected_result']}" not in text
                or f"**Actual result:** {finding['actual_result']}" not in text):
            raise EvidenceError("Custom inline comment must include the validated expected and actual results")
        if any(text.count(f"[{ref['id']}]") != 1 for ref in finding["refs"]):
            raise EvidenceError("Custom inline comment must cite each evidence ID once beside its supporting claim")
        if all("id" in ref and "url" in ref for ref in finding["refs"]):
            text = link_evidence(text, finding["refs"])
        if ("fabric-access-" in text or "<!-- dev-review-bot:" in text
                or not set(re.findall(r"\bF[1-9]\d*\b", text)) <= entries.keys()):
            raise EvidenceError("Custom inline comment contains a marker or unconfirmed finding")
        inline_ids.add(ident)
        location = added[ident]["location"]
        comments.append({
            "id": ident, "path": location["file"], "line": location["line"],
            "side": "RIGHT" if location["side"] == "added" else "LEFT",
            "format": "custom", "skill": skill,
            "body": text + f"\n\n<!-- dev-review-bot:fabric-access-finding:{ident} -->",
        })
    if inline_ids != custom_expected:
        raise EvidenceError("Custom format needs one custom inline comment per finding from a selected skill")
    custom_by_id = {comment["id"]: comment for comment in comments}
    for finding in new_findings:
        if finding["id"] not in custom_expected:
            custom_by_id[finding["id"]] = render_inline_comments([finding])[0]
    comments = [custom_by_id[finding["id"]] for finding in new_findings]
    body = render_status_review(manifest, ledger, update_count + 1, summary,
                                risk_assessment=risk_assessment)
    return body, comments


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "publication-output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--findings", type=Path, help="Proposed finding JSON for a full review")
    parser.add_argument("--verdicts", type=Path, help="Verifier verdicts for proposed findings")
    parser.add_argument("--dimension-results", type=Path,
                        help="Raw dimension results for duplicate and coverage validation")
    parser.add_argument("--ledger", type=Path, help="Path to the previous cycle's ledger.json, if any")
    parser.add_argument("--verifications", type=Path, help="Proposed re-checks of open ledger entries")
    parser.add_argument("--verification-verdicts", type=Path, help="review-verifier's verdicts for 'addressed' re-checks")
    parser.add_argument("--participant-feedback", type=Path,
                        help="New or edited PR comment dispositions during verification-only")
    parser.add_argument("--feedback-verdicts", type=Path,
                        help="Independent review-verifier decisions for participant feedback")
    parser.add_argument("--update-count", type=int,
                        help="Current review count; full reviews increment it, verification-only runs preserve it")
    parser.add_argument("--verification-only", action="store_true",
                        help="Update only prior finding statuses without incrementing the review number")
    parser.add_argument("--verification-command-id", action="append", type=int, default=[],
                        help="Top-level PR comment ID requesting verification; repeat for each request")
    parser.add_argument("--pr-summary", help="Existing one-line PR summary to preserve during verification")
    parser.add_argument("--risk-assessment", type=Path,
                        help="Risk assessor JSON for a full review or carried review risk during verification")
    parser.add_argument("--ledger-output", type=Path, help="Where to write the updated ledger.json")
    parser.add_argument("--inline-comments-output", type=Path,
                        help="Where to write inline comments rendered from confirmed findings")
    parser.add_argument("--context-questions", type=Path,
                        help="Questions returned by missing-context-detector")
    parser.add_argument("--context-question-comments-output", type=Path,
                        help="Where to write validated one-question-per-comment payloads")
    parser.add_argument("--context-responses", type=Path,
                        help="Evaluations of author answers returned by missing-context-detector")
    parser.add_argument("--context-response-comments-output", type=Path,
                        help="Where to write validated feedback comments for author answers")
    parser.add_argument("--prepare-custom", type=Path,
                        help="Write confirmed findings and ledger for skill-based formatting")
    parser.add_argument("--custom-format", type=Path,
                        help="Skill-formatted inline comments")
    parser.add_argument("--custom-verdict", type=Path,
                        help="Independent verification of the custom formatting")
    parser.add_argument("--skill-results", type=Path,
                        help="Recorded completed passes for the selected formatting skills")
    args = parser.parse_args()
    try:
        manifest = json.loads(args.manifest.read_text())
        impact = json.loads(Path(manifest["impact_path"]).read_text())
        if not args.verification_only and (args.findings is None or args.verdicts is None):
            parser.error("--findings and --verdicts are required unless --verification-only is used")
        if bool(args.context_questions) != bool(args.context_question_comments_output):
            raise EvidenceError("--context-questions and --context-question-comments-output must be used together")
        if bool(args.context_responses) != bool(args.context_response_comments_output):
            raise EvidenceError("--context-responses and --context-response-comments-output must be used together")
        if args.context_questions:
            questions = validate_context_questions(json.loads(args.context_questions.read_text()), manifest, args.update_count or 0)
            question_comments = render_context_question_comments(questions)
            for comment in question_comments:
                ensure_public_content(comment["body"], "Context question")
            args.context_question_comments_output.write_text(json.dumps(question_comments, indent=2))
        if args.context_responses:
            responses = validate_context_responses(json.loads(args.context_responses.read_text()), manifest)
            response_comments = render_context_response_comments(responses)
            for comment in response_comments:
                ensure_public_content(comment["body"], "Context response")
            args.context_response_comments_output.write_text(json.dumps(response_comments, indent=2))
        risk_assessment = None
        if args.risk_assessment:
            risk_assessment = validate_risk_assessment(
                json.loads(args.risk_assessment.read_text()), manifest,
                allow_stale=args.verification_only,
            )
            args.risk_assessment.write_text(json.dumps(risk_assessment, indent=2) + "\n")
        if args.verification_only:
            if (args.ledger is None or args.verifications is None or args.verification_verdicts is None
                    or args.ledger_output is None or args.update_count is None
                    or args.participant_feedback is None or args.feedback_verdicts is None):
                raise EvidenceError("--verification-only requires --ledger, --verifications, "
                                    "--verification-verdicts, --ledger-output, --update-count, "
                                    "--participant-feedback, and --feedback-verdicts")
            last_verification = verification_status_line(
                manifest, args.verification_command_id, datetime.now(timezone.utc)
            )
            summary = validate_pr_summary(
                {"pr_summary": args.pr_summary} if args.pr_summary else {}, manifest
            )
            findings = []
            accepted = []
            ledger = json.loads(args.ledger.read_text())
            verifications = validate_verifications(
                json.loads(args.verifications.read_text()), ledger, manifest
            )
            resolved = confirm_verifications(
                verifications, json.loads(args.verification_verdicts.read_text())
            )
            new_ledger = apply_ledger_updates(ledger, [], resolved, manifest["pr"]["head_sha"])
            feedback = validate_participant_feedback(
                json.loads(args.participant_feedback.read_text()), manifest, ledger
            )
            feedback = classify_participant_feedback(
                feedback, json.loads(args.feedback_verdicts.read_text())
            )
            new_ledger = merge_participant_feedback(new_ledger, feedback, manifest)
            rejected = []
            update_count = args.update_count
        else:
            if args.verification_command_id:
                raise EvidenceError("--verification-command-id requires --verification-only")
            dimension_results = None
            duplicate_keys: set[str] = set()
            if "review_plan" in manifest:
                if args.dimension_results is None:
                    raise EvidenceError("Full reviews require --dimension-results")
                dimension_results = json.loads(args.dimension_results.read_text())
                duplicate_keys = set(merge_results(manifest["review_plan"], dimension_results)["duplicate_comment_keys"])
            findings_data = json.loads(args.findings.read_text())
            summary = validate_pr_summary(findings_data, manifest)
            findings = validate_findings(findings_data, manifest, impact)
            verdict_data = json.loads(args.verdicts.read_text())
            accepted, rejected = classify_findings(findings, verdict_data)
            if args.ledger is None:
                ledger = []
                new_ledger = apply_ledger_updates(
                    [], accepted, [], manifest["pr"]["head_sha"], rejected
                )
                update_count = 0
            else:
                if not (args.verifications and args.verification_verdicts and args.ledger_output and args.update_count is not None):
                    raise EvidenceError("--ledger requires --verifications, --verification-verdicts, --update-count, --ledger-output")
                ledger = json.loads(args.ledger.read_text()) if args.ledger.exists() else []
                verifications = validate_verifications(json.loads(args.verifications.read_text()), ledger, manifest)
                resolved = confirm_verifications(verifications, json.loads(args.verification_verdicts.read_text()))
                new_ledger = apply_ledger_updates(
                    ledger, accepted, resolved, manifest["pr"]["head_sha"], rejected
                )
                update_count = args.update_count + 1
            feedback = validate_participant_feedback(findings_data, manifest, ledger, duplicate_keys)
            feedback = classify_participant_feedback(feedback, verdict_data)
            new_ledger = merge_participant_feedback(new_ledger, feedback, manifest)
            if dimension_results is not None:
                validate_review_coverage(manifest, dimension_results, new_ledger)
        format_name = "standard" if args.verification_only else manifest.get("format", "standard")
        if format_name == "custom":
            if not args.skill_results:
                raise EvidenceError("Custom format requires --skill-results")
            format_skills, skill_results = custom_skill_results(manifest, json.loads(args.skill_results.read_text()))
            if args.prepare_custom and not args.custom_format and not args.custom_verdict:
                args.prepare_custom.write_text(json.dumps({
                    "pr_summary": summary, "findings": accepted,
                    "rejected_findings": rejected,
                    "ledger": new_ledger, "update_count": update_count,
                    "review_number": update_count + 1, "format_skills": format_skills,
                    "skill_results": skill_results,
                    "risk_assessment": risk_assessment,
                }, indent=2))
                print(json.dumps({"custom_input_file": str(args.prepare_custom),
                                  "confirmed": len(accepted), "update_count": update_count}))
                return
            if not args.custom_format or not args.custom_verdict or args.prepare_custom:
                raise EvidenceError("Custom format requires --custom-format and --custom-verdict, or --prepare-custom first")
            format_verdict = json.loads(args.custom_verdict.read_text())
            validate_format_verdict(format_verdict, format_skills)
            body, comments = render_custom(manifest, new_ledger, accepted, update_count,
                                           json.loads(args.custom_format.read_text()), summary,
                                           risk_assessment)
        elif format_name == "standard":
            if args.custom_format or args.custom_verdict or args.prepare_custom or args.skill_results:
                raise EvidenceError("Custom formatting options require format: custom")
            if args.verification_only:
                body = render_ledger(manifest, new_ledger, [], update_count, summary,
                                     last_verification, risk_assessment)
                comments = []
            else:
                body = (render_review(manifest, new_ledger, summary, risk_assessment)
                        if args.ledger is None else render_ledger(
                            manifest, new_ledger, accepted, update_count, summary,
                            risk_assessment=risk_assessment,
                        ))
                comments = render_inline_comments(accepted)
        else:
            raise EvidenceError("Unknown review format")
        ensure_public_content(body, "Status review")
        for comment in comments:
            ensure_public_content(comment["body"], f"Finding {comment['id']}")
        args.publication_output.write_text(json.dumps({
            "body": body,
            "rejected_findings": [
                {
                    "id": item["id"],
                    "status": "rejected",
                    "source": item.get("source") or "Review bot",
                    "severity": item.get("severity", "not recorded"),
                    "source_dimensions": item.get("source_dimensions", []),
                    "category": item.get("category"),
                    "source_comment_key": item.get("source_comment_key"),
                    "source_comment_url": item.get("source_comment_url"),
                    "summary": item.get("claim"),
                    "reason": item.get("status_note"),
                }
                for item in new_ledger if item.get("status") == "rejected"
            ],
            "finding_statuses": [
                {"id": item["id"], "status": status,
                 "source": item.get("source") or "Review bot",
                 "source_comment_url": item.get("source_comment_url")}
                for item, status in review_comment_statuses(new_ledger)
            ],
        }, indent=2))
        if args.ledger_output:
            args.ledger_output.write_text(json.dumps(new_ledger, indent=2))
        if args.inline_comments_output:
            args.inline_comments_output.write_text(json.dumps(comments, indent=2))
        print(json.dumps({
            "confirmed": len(accepted), "rejected": len(rejected), "proposed": len(findings),
            "ledger_size": len(new_ledger), "update_count": update_count,
            "publication_file": str(args.publication_output),
            "ledger_file": str(args.ledger_output) if args.ledger_output else None,
            "inline_comments_file": str(args.inline_comments_output) if args.inline_comments_output else None,
        }))
    except (EvidenceError, OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Review evidence invalid: {exc}\n")


if __name__ == "__main__":
    main()
