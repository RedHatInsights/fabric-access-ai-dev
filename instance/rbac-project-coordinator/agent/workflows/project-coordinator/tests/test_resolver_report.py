"""Resolver reports use validated actions and preserve audit markers."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from resolver_report import prepare_report  # noqa: E402


def test_report_assigns_stable_review_ids_and_preserves_sources():
    manifest = {
        "settings": {"answers": "auto-factual"},
        "comments": [{"ticket": "RHCLOUD-42", "comment_id": "123", "author": "Pat",
                      "author_class": "human", "body": "The endpoint is ready."}],
        "counts": [{"ticket": "RHCLOUD-42", "new_in_page": 1, "processed": 1,
                    "skipped_in_page": 0, "older_unchecked": True}],
        "next_watermark": {"time": "2026-12-18T12:00:00Z", "last_ids": ["123"]},
        "planner_plan": {"parking": [{"key": "RHCLOUD-42", "reasons": [{"type": "question"}]}]},
    }
    citation = {"type": "comment", "ticket": "RHCLOUD-42", "comment_id": "123", "quote": "The endpoint is ready."}
    action = {"id": "A-1", "type": "answer", "ticket": "RHCLOUD-42", "question": "Q-1",
              "proposal": "The endpoint is ready.", "kind": "factual", "track": "direct",
              "source_comment_ids": ["123"], "citations": [citation]}
    proposal = {**action, "id": "A-2", "type": "refine", "proposal": "Change the scope.",
                "kind": "decision", "track": "planner"}
    validation = {"status": "valid", "comments": [{"comment_id": "123", "classification": "actionable"}],
                  "actions": [action, proposal]}
    report = prepare_report(manifest, validation)
    assert [item["acceptance"] for item in report["actions"]] == ["automatic", "pending"]
    assert report["actions"][0]["answer_record"]["source"] == "human_comment"
    assert report["actions"][0]["answer_record"]["source_comment_id"] == "123"
    assert report["actions"][1]["receipt_id"] == "R-1"
    assert "RHCLOUD-42 comment 123 by Pat" in report["body"]
    assert "older comments were not checked" in report["body"]
    assert report["body"].endswith("[resolve-watermark: 2026-12-18T12:00:00Z · last-ids: 123]")
    manifest["settings"]["answers"] = "confirm-all"
    report = prepare_report(manifest, validation)
    assert [item["receipt_id"] for item in report["actions"]] == ["R-1", "R-2"]
    assert all(item["acceptance"] == "pending" for item in report["actions"])


def test_invalid_classification_cannot_be_published():
    with pytest.raises(ValueError, match="valid classification"):
        prepare_report({}, {"status": "invalid"})
