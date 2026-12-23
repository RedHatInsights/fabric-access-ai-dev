"""Tests for the bounded Jira description update block."""

from __future__ import annotations

import sys
import json
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW))

from coordinator_updates import append_coordinator_updates, strip_coordinator_updates  # noqa: E402
import parking  # noqa: E402


def entry(number: int, *, timestamp: str = "2026-12-17T14:52:00+01:00") -> dict:
    return {
        "plan_version": number,
        "type": "decision",
        "subject": f"Q-{number}",
        "question_id": f"Q-{number}",
        "comment_id": str(100 + number),
        "author": "Human",
        "timestamp": timestamp,
        "decision": f"Decision {number}",
        "impact": f"Impact {number}",
        "ref": f"plan-v{number}/Q-{number}",
    }


def test_managed_description_block_is_idempotent_and_strips_cleanly():
    description = "Ticket details."
    updated = append_coordinator_updates(description, [entry(1)], plan_version=1)
    repeated = append_coordinator_updates(updated, [entry(1)], plan_version=1)

    assert repeated == updated
    assert strip_coordinator_updates(updated) == description
    assert "[2026-12-17 14:52 CET]" in updated


def test_six_entries_compact_oldest_and_keep_every_reference():
    updated = append_coordinator_updates("Ticket details.", [entry(i) for i in range(1, 7)], plan_version=6)

    assert updated.count("[Summary through ") == 1
    assert "[2026-12-17 14:52 CET] Plan v6" in updated
    assert "[2026-12-17 14:52 CET] Plan v1" not in updated
    assert "plan-v1/Q-1" in updated
    assert all(f"plan-v{i}/Q-{i}" in updated for i in range(2, 7))


def test_malformed_managed_block_is_rebuilt_with_a_repair_note():
    malformed = "Ticket details.\n\n---- coordinator-updates:start ----\nMissing end marker"
    updated = append_coordinator_updates(malformed, [entry(2)], plan_version=2)

    assert updated.count("---- coordinator-updates:start ----") == 1
    assert updated.count("---- coordinator-updates:end ----") == 1
    assert "Rebuilt a malformed managed block from plan data." in updated
    assert "plan-v2/Q-2" in updated

    missing_start = (
        "Ticket details.\n\nCoordinator updates (managed by the bot, do not edit)\n"
        "Old partial block\n---- coordinator-updates:end ----"
    )
    repaired = append_coordinator_updates(missing_start, [entry(3)], plan_version=3)
    assert "Old partial block" not in repaired
    assert "Rebuilt a malformed managed block from plan data." in repaired

    missing_ref = "\n".join([
        "Ticket details.", "", "---- coordinator-updates:start ----",
        "Coordinator updates (managed by the bot, do not edit)",
        "[2026-12-17 14:52 CET] Plan v1 · decision · Q-1 · comment 101 by Human",
        "Decision: Prior decision.", "Impact: Prior impact.",
        "---- coordinator-updates:end ----",
    ])
    rebuilt = append_coordinator_updates(missing_ref, [entry(4)], plan_version=4)
    assert "Rebuilt a malformed managed block from plan data." in rebuilt
    assert "plan-v4/Q-4" in rebuilt


def test_summary_keeps_latest_decision_and_lists_superseded_question():
    entries = [entry(1, timestamp="2026-12-17T14:50:00+01:00")]
    replacement = entry(2, timestamp="2026-12-17T14:51:00+01:00")
    replacement.update({"subject": "Q-1", "question_id": "Q-1", "decision": "Updated decision"})
    entries.append(replacement)
    entries.extend(entry(i, timestamp=f"2026-12-17T14:{51 + i:02d}:00+01:00") for i in range(3, 8))

    updated = append_coordinator_updates("Ticket details.", entries, plan_version=7)

    assert "Q-1: Updated decision (v2, comment 102)" in updated
    assert "Superseded: Q-1 (v1) → Q-1 (v2)" in updated


def test_compacted_summary_preserves_active_manual_parking_reasons():
    parked = entry(1)
    parked.update({
        "type": "parked", "subject": "RHCLOUD-123",
        "machine": (
            "[park-reasons] question=Q-2; "
            "manual=comment:123 by Libor%20Pichler reason:waiting%20for%20customer"
        ),
        "ref": "plan-v1/park-RHCLOUD-123",
    })
    updated = append_coordinator_updates(
        "Ticket details.", [parked, *(entry(number) for number in range(2, 7))], plan_version=6,
    )

    assert "Parking in force:" in updated
    assert "manual=comment:123 by Libor%20Pichler reason:waiting%20for%20customer" in updated
    assert parking.footer_reasons(updated) == [
        {"type": "question", "question_ids": ["Q-2"]},
        {
            "type": "manual", "text": "waiting for customer",
            "author": "Libor Pichler", "source_comment_id": "123",
        },
    ]

    unparked = entry(7)
    unparked.update({
        "type": "unparked", "subject": "RHCLOUD-123",
        "ref": "plan-v7/unparked-RHCLOUD-123-A-1",
    })
    updated = append_coordinator_updates(updated, [unparked], plan_version=7)
    assert parking.footer_reasons(updated) == []


def test_prague_timestamp_uses_summer_zone_abbreviation():
    updated = append_coordinator_updates(
        "Ticket details.", [entry(1, timestamp="2026-07-01T10:00:00+02:00")], plan_version=1,
    )

    assert "[2026-07-01 10:00 CEST]" in updated


def test_shared_description_stripping_fixture():
    fixture_path = Path(__file__).parent / "fixtures" / "coordinator-updates.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    for case in fixture["cases"]:
        assert strip_coordinator_updates(case["input"]) == case["output"], case["name"]
    from coordinator_helpers import ticket_plan_digest

    assert ticket_plan_digest(fixture["snapshot"]) == fixture["snapshot_sha256"]
