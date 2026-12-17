import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from coordinator_updates import (  # noqa: E402
    BLOCK_TARGET, END, START, Update, append_updates, plan_updates,
    prague_timestamp, read_history, split_updates, strip_coordinator_updates,
)


def entry(version, action="refine", decision="Refine approved scope", **metadata):
    return Update(version, action, "2026-12-17 14:52 CET", decision, **metadata)


def test_round_trip_and_idempotency_with_source_attribution():
    update = entry(4, "Q-2", "Keep the existing route", comment="123456", author="Reviewer")
    body, refs, note = append_updates("Original scope", "Original scope", [update], "https://jira.example/browse/TEST-10")
    assert note == ""
    assert refs == {"plan-v4/Q-2"}
    assert "[comment 123456](https://jira.example/browse/TEST-10?focusedCommentId=123456) by Reviewer" in body
    assert strip_coordinator_updates(body) == "Original scope"
    assert read_history(split_updates(body)[1]).details == [update]
    same, _, _ = append_updates(body, body, [update])
    assert same == body
    assert prague_timestamp("2026-12-17T13:52:00Z") == "2026-12-17 14:52 CET"
    assert prague_timestamp("2026-06-17T13:52:00Z") == "2026-06-17 15:52 CEST"


def test_compaction_keeps_five_details_and_all_references():
    body = "Scope"
    for version in range(1, 21):
        body, _, _ = append_updates(body, body, [entry(version)])
    saved = read_history(split_updates(body)[1])
    assert len(saved.details) == 5
    assert body.count("[Summary through ") == 1
    assert saved.refs == {f"plan-v{v}/refine" for v in range(1, 21)}
    assert "plan-v1..v15/refine" in body
    assert len(body.encode()) < BLOCK_TARGET
    same, refs, _ = append_updates(body, body, [entry(1)])
    assert same == body
    assert refs == saved.refs


def test_compaction_marks_a_superseded_decision_on_the_same_criterion():
    entries = [
        entry(1, "Q-2", "Old choice", criterion="AC-1", comment="110"),
        entry(2, "Q-3", "Still applies", criterion="AC-2", comment="111"),
        entry(4, "Q-4", "New choice", criterion="AC-1", comment="112"),
        *[entry(version) for version in range(5, 10)],
    ]
    body, refs, _ = append_updates("Scope", "Scope", entries)
    assert "Superseded: Q-2 (v1) → Q-4 (v4)" in body
    assert "- Q-3: Still applies (v2, comment 111, AC-2)" in body
    assert "- Q-4: New choice (v4, comment 112, AC-1)" in body
    assert "- Q-2: Old choice" not in body
    assert refs == {update.ref for update in entries}


def test_missing_marker_recovers_the_block_without_touching_human_scope():
    body, _, _ = append_updates("Human scope", "Human scope", [entry(1)])
    for marker in (START, END):
        broken = body.replace(marker, "", 1)
        recovered, refs, note = append_updates(broken, broken, [entry(2)])
        assert strip_coordinator_updates(recovered) == "Human scope"
        assert recovered.count(START) == recovered.count(END) == 1
        assert refs == {"plan-v1/refine", "plan-v2/refine"}
        assert note == "Rebuilt a malformed Coordinator updates block"


def test_planner_decision_only_targets_its_named_tickets_and_never_copies_the_answer():
    plan = {
        "plan_version": 4,
        "prior_questions": [{"id": "Q-2", "ticket_ids": ["P-1"]}],
        "question_resolutions": [{"question_id": "Q-2", "answer_comment_id": "22", "summary": "Use the existing API"}],
        "tickets": [{"id": "P-1", "action": "create"}, {"id": "TEST-2", "action": "keep"}],
    }
    updates = plan_updates(plan, [
        {"id": "22", "created": "2026-12-17T13:52:00Z", "author": {"display_name": "Reviewer"},
         "body": "Full private answer that must never be copied."},
    ], "23")
    assert list(updates) == ["P-1"]
    assert updates["P-1"][0].decision == "Use the existing API"
    assert updates["P-1"][0].author == "Reviewer"
    assert updates["P-1"][0].comment == "22"


def test_description_fixture_matches_python_plan_digests():
    from coordinator_helpers import planner_ticket_snapshot, ticket_plan_digest, ticket_plan_snapshot

    fixture = json.loads(Path(__file__).with_name("coordinator-updates-parity.json").read_text())
    child = fixture["mcp"]
    with_footer = {**child, "description": fixture["mcp_with_footer"]}
    for issue in (child, with_footer):
        assert ticket_plan_digest(ticket_plan_snapshot([issue], fixture["team_field_id"], fixture["implementation_label"])) == fixture["digest"]
        assert ticket_plan_digest(planner_ticket_snapshot([issue], fixture["team_field_id"])) == fixture["planner_digest"]
