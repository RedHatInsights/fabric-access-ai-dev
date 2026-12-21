"""Unit checks for deterministic Coordinator resolver intake."""

from __future__ import annotations

import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW))
sys.modules.setdefault("jira_mcp", types.ModuleType("jira_mcp"))
sys.modules["jira_mcp"].jira_call = lambda *_args, **_kwargs: None
sys.modules["jira_mcp"].jira_cleanup = lambda: None

resolver = importlib.import_module("resolver")
resolver_intake = importlib.import_module("resolver_intake")

INTAKE_CONFIG = ("dev-bot-coordinator", "customfield_10001", "implementation-bot")


def test_resolver_manifest_separates_control_history_from_sources():
    def context_with(sources, control_comments=None):
        base = {
            "control_key": "RHCLOUD-123",
            "parent_key": "RHCLOUD-1",
            "request_comment_id": "300",
            "sources": sources,
        }
        if control_comments is not None:
            base["control_comments"] = control_comments
        return {
            "control_key": "RHCLOUD-123",
            "request_comment_id": "300",
            "resolver_context": base,
        }

    control = {"key": "RHCLOUD-123", "fields": {"parent": {"key": "RHCLOUD-1"}}}
    epic_source = [{"key": "RHCLOUD-1", "ticket": "RHCLOUD-1", "role": "epic", "comments": []}]

    # The control ticket must not appear as a comment source.
    with pytest.raises(ValueError, match="must not include the control ticket"):
        resolver_intake._resolver_manifest_from_preflight(
            context_with([{"key": "RHCLOUD-123", "role": "control", "comments": []}], []),
            control,
            INTAKE_CONFIG,
        )
    # The bounded control history must travel separately from the sources.
    with pytest.raises(ValueError, match="missing the bounded control comment history"):
        resolver_intake._resolver_manifest_from_preflight(
            context_with(epic_source), control, INTAKE_CONFIG,
        )


def test_resolver_intake_excludes_every_coord_command_but_keeps_discussion():
    is_own = lambda _comment: False
    body = lambda comment: comment["body"]
    for command in ("/coord resolve", "/coord accept R-1", "/coord reject R-1 duplicate"):
        assert not resolver.is_resolver_input({"body": command}, is_own_comment=is_own, comment_body=body)
    assert resolver.is_resolver_input(
        {"body": "The reviewer says this is ready."},
        is_own_comment=is_own,
        comment_body=body,
    )


def test_resolver_request_ids_support_command_and_automatic_triggers():
    assert resolver.valid_request_id("456")
    for trigger in ("unblock", "comments", "triage"):
        assert resolver.valid_request_id(f"auto-{trigger}-" + "a" * 20)
    assert not resolver.valid_request_id("auto-unblock-" + "a" * 19)
    assert not resolver.valid_request_id("auto-unknown-" + "a" * 20)


def test_resolver_classifies_human_triage_review_and_other_bots():
    catalog = {"agents": {
        "fullsend-triage": {"role": "triage"},
        "review-bot": {"role": "reviewer"},
    }}
    assert resolver.author_class({"author": {"displayName": "Alice"}}, catalog) == "human"
    assert resolver.author_class({"author": {"displayName": "Fullsend worker"}}, catalog) == "triage"
    assert resolver.author_class({"author": {"displayName": "review-bot"}}, catalog) == "review"
    assert resolver.author_class({"author": {"accountType": "app"}}, catalog) == "other_bot"


def test_resolver_author_identity_reads_nested_jira_author_fields():
    assert resolver.comment_author_identity({
        "author": {"accountId": "fullsend-service", "displayName": "RH Platform Services"},
    }) == "fullsend-service rh platform services"


def test_resolver_keeps_latest_ten_child_comments_after_the_watermark():
    start = datetime(2026, 12, 17, tzinfo=timezone.utc)
    comments = [
        {
            "id": str(index),
            "created": (start + timedelta(minutes=index)).isoformat(),
            "body": f"Update {index}",
            "author": {"accountId": "human", "displayName": "Human"},
        }
        for index in range(1, 16)
    ]
    result = resolver.collect_manifest_comments(
        [{"ticket": "RHCLOUD-123", "role": "child", "comments": comments}],
        watermark=start,
        boundary_ids=set(),
        run_started=start + timedelta(hours=1),
        is_own_comment=lambda _comment: False,
        comment_body=lambda comment: comment["body"],
        catalog={"agents": {}},
    )

    assert [item["comment_id"] for item in result["comments"]] == [str(i) for i in range(15, 5, -1)]
    assert result["ticket_stats"]["RHCLOUD-123"] == {"new": 15, "selected": 10, "skipped": 5}


def test_resolver_report_saturates_when_the_full_window_is_newer_than_the_watermark():
    # R-F6: the preflight caps each ticket window at 50. When all 50 are newer
    # than the watermark the exact skipped count is unknowable, so intake flags
    # the ticket saturated and the report says "more than 50 new".
    importlib.import_module("actions")  # initialize the module chain before its parts
    intake = importlib.import_module("resolver_intake")
    report = importlib.import_module("resolver_report")
    watermark = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

    def window(count):
        return [
            {"id": str(index), "created": (watermark + timedelta(minutes=index)).isoformat(),
             "author": {"accountId": "human"}}
            for index in range(1, count + 1)
        ]

    assert intake.window_saturated(window(50), watermark=watermark, boundary_ids=set(), now=now, cap=50)
    assert not intake.window_saturated(window(49), watermark=watermark, boundary_ids=set(), now=now, cap=50)
    # A full window that reaches back to the watermark (an older or boundary
    # comment) is not saturated: the exact new count is known.
    aged = window(50)
    aged[0]["created"] = (watermark - timedelta(minutes=5)).isoformat()
    assert not intake.window_saturated(aged, watermark=watermark, boundary_ids=set(), now=now, cap=50)
    assert not intake.window_saturated(window(50), watermark=watermark, boundary_ids={"1"}, now=now, cap=50)

    assert report._intake_source_line(
        "RHCLOUD-7", {"saturated": True, "new": 50, "selected": 50, "skipped": 0}, "human 50", 50,
    ) == "- RHCLOUD-7: more than 50 new, latest 50 processed; authors: human 50."
    assert report._intake_source_line(
        "RHCLOUD-7", {"saturated": False, "new": 49, "selected": 49, "skipped": 0}, "human 49", 50,
    ) == "- RHCLOUD-7: 49 new, latest 49 processed, 0 skipped; authors: human 49."


def test_resolver_boundary_skips_only_comment_ids_recorded_at_the_same_timestamp():
    boundary = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)
    comments = [
        {"id": "17", "created": boundary.isoformat(), "body": "Already processed",
         "author": {"accountId": "human"}},
        {"id": "18", "created": boundary.isoformat(), "body": "Arrived during the prior run",
         "author": {"accountId": "human"}},
    ]

    result = resolver.collect_manifest_comments(
        [{"ticket": "RHCLOUD-123", "role": "child", "comments": comments}],
        watermark=boundary,
        boundary_ids={"17"},
        run_started=boundary + timedelta(minutes=1),
        is_own_comment=lambda _comment: False,
        comment_body=lambda comment: comment["body"],
        catalog={"agents": {}},
    )

    assert [item["comment_id"] for item in result["comments"]] == ["18"]
    assert result["ticket_stats"]["RHCLOUD-123"] == {"new": 1, "selected": 1, "skipped": 0}


def test_resolver_defers_comments_created_at_run_start_until_the_next_scan():
    watermark = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    run_started = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)
    comments = [{
        "id": "19", "created": run_started.isoformat(), "body": "Arrived during collection",
        "author": {"accountId": "human"},
    }]
    common = {
        "sources": [{"ticket": "RHCLOUD-123", "role": "child", "comments": comments}],
        "is_own_comment": lambda _comment: False,
        "comment_body": lambda comment: comment["body"],
        "catalog": {"agents": {}},
    }

    first = resolver.collect_manifest_comments(
        common["sources"], watermark=watermark, boundary_ids=set(), run_started=run_started,
        is_own_comment=common["is_own_comment"], comment_body=common["comment_body"],
        catalog=common["catalog"],
    )
    second = resolver.collect_manifest_comments(
        common["sources"], watermark=run_started, boundary_ids=set(),
        run_started=run_started + timedelta(minutes=1),
        is_own_comment=common["is_own_comment"], comment_body=common["comment_body"],
        catalog=common["catalog"],
    )

    assert first["comments"] == []
    assert [item["comment_id"] for item in second["comments"]] == ["19"]


def test_resolver_total_cap_prioritizes_control_comments_before_newer_children():
    start = datetime(2026, 12, 17, tzinfo=timezone.utc)
    sources = [
        {"ticket": "RHCLOUD-100", "role": "control", "priority": 0, "comments": [{
            "id": "10", "created": (start + timedelta(minutes=1)).isoformat(),
            "body": "Control discussion", "author": {"accountId": "human"},
        }]},
        {"ticket": "RHCLOUD-101", "role": "child", "priority": 5, "comments": [{
            "id": "20", "created": (start + timedelta(minutes=30)).isoformat(),
            "body": "Child update", "author": {"accountId": "human"},
        }]},
    ]
    result = resolver.collect_manifest_comments(
        sources,
        watermark=start,
        boundary_ids=set(),
        run_started=start + timedelta(hours=1),
        limits={"total": 1},
        is_own_comment=lambda _comment: False,
        comment_body=lambda comment: comment["body"],
        catalog={"agents": {}},
    )

    assert [(item["ticket"], item["comment_id"]) for item in result["comments"]] == [
        ("RHCLOUD-100", "10"),
    ]
    assert result["total_skipped"] == 1
    assert result["ticket_stats"]["RHCLOUD-101"]["skipped"] == 1


def test_resolver_preserves_comment_milliseconds_for_total_cap_watermark():
    start = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)
    comments = [
        {
            "id": "21",
            "created": (start + timedelta(milliseconds=123)).isoformat(),
            "body": "First update",
            "author": {"accountId": "human"},
        },
        {
            "id": "22",
            "created": (start + timedelta(milliseconds=987)).isoformat(),
            "body": "Later update",
            "author": {"accountId": "human"},
        },
    ]

    result = resolver.collect_manifest_comments(
        [{"ticket": "RHCLOUD-123", "role": "child", "comments": comments}],
        watermark=start,
        boundary_ids=set(),
        run_started=start + timedelta(seconds=1),
        limits={"total": 1},
        is_own_comment=lambda _comment: False,
        comment_body=lambda comment: comment["body"],
        catalog={"agents": {}},
    )

    assert result["comments"][0]["comment_id"] == "22"
    assert result["comments"][0]["created"] == "2026-12-17T11:00:00.987Z"


def test_resolver_applies_role_limits_and_ticket_all_override():
    start = datetime(2026, 12, 17, tzinfo=timezone.utc)

    def source(key, role, count):
        return {
            "ticket": key, "role": role,
            "comments": [{
                "id": str(int(key.split("-")[-1]) * 10 + index),
                "created": (start + timedelta(minutes=index)).isoformat(),
                "body": f"Update {index}", "author": {"accountId": "human"},
            } for index in range(1, count + 1)],
        }

    result = resolver.collect_manifest_comments(
        [source("RHCLOUD-100", "control", 3), source("RHCLOUD-1", "epic", 3),
         source("RHCLOUD-101", "child", 3), source("RHCLOUD-900", "external", 3)],
        watermark=start, boundary_ids=set(), run_started=start + timedelta(hours=1),
        limits={"control": 1, "epic": 2, "child": 1, "external": 1, "total": 20},
        is_own_comment=lambda _comment: False,
        comment_body=lambda comment: comment["body"], catalog={"agents": {}},
        unlimited_ticket="RHCLOUD-101",
    )

    assert result["ticket_stats"] == {
        "RHCLOUD-100": {"new": 3, "selected": 1, "skipped": 2},
        "RHCLOUD-1": {"new": 3, "selected": 2, "skipped": 1},
        "RHCLOUD-101": {"new": 3, "selected": 3, "skipped": 0},
        "RHCLOUD-900": {"new": 3, "selected": 1, "skipped": 2},
    }


def test_resolver_watermark_round_trips_boundary_ids():
    line = resolver.watermark_line(
        datetime(2026, 12, 17, 11, 0, 0, 456000, tzinfo=timezone.utc), ["17", "2", "17"],
    )
    assert line == "[resolve-watermark: 2026-12-17T11:00:00.456Z · last-ids: 2,17]"
    comment = {"body": f"RESOLVER: intake\n{line}"}
    boundary, ids = resolver.parse_watermark(
        [comment], is_bot_authored=lambda _item: True, comment_body=lambda item: item["body"],
    )
    assert boundary == datetime(2026, 12, 17, 11, 0, 0, 456000, tzinfo=timezone.utc)
    assert ids == {"2", "17"}


def test_dependency_actions_are_direct_only_for_two_planned_tickets():
    from actions import _resolver_action_validation

    source = {
        "ticket": "RHCLOUD-102", "comment_id": "30", "author": "Human",
        "body": "RHCLOUD-103 must wait for RHCLOUD-102.",
    }
    manifest = {
        "comments": [source], "open_questions": [],
        "ticket_snapshots": [{"key": "RHCLOUD-102"}, {"key": "RHCLOUD-103"}],
    }
    resolution = {
        "comments": [{"ticket": source["ticket"], "comment_id": source["comment_id"],
                       "classification": "actionable", "actions": ["A-1"]}],
        "actions": [{
            "id": "A-1", "type": "add_dependency", "ticket": "RHCLOUD-103",
            "blocker": "RHCLOUD-102", "kind": "decision", "proposal": "Wait for the prerequisite.",
            "citations": [{"type": "comment", "ticket": source["ticket"],
                           "comment_id": source["comment_id"], "quote": source["body"]}],
        }],
    }
    actions, errors = _resolver_action_validation(manifest, resolution)
    assert errors == []
    assert actions[0]["application_track"] == "direct"

    resolution["actions"][0]["blocker"] = "RHCLOUD-900"
    rejected, _ = _resolver_action_validation(manifest, resolution)
    assert rejected == []


def test_factual_answer_auto_records_only_with_a_human_comment_citation():
    # D1 / R-H4: a factual answer is auto-recorded only when its key citation is
    # a verified human comment; bot/triage/review-backed answers become decisions.
    from actions import _resolver_action_validation

    def kind_for(author_class, role="child"):
        source = {
            "ticket": "RHCLOUD-5", "comment_id": "40", "author": "A",
            "author_class": author_class, "role": role, "body": "Keep current behavior.",
        }
        manifest = {
            "comments": [source], "open_questions": [{"id": "Q-1", "scope": "tickets"}],
            "ticket_snapshots": [{"key": "RHCLOUD-5"}],
        }
        resolution = {
            "comments": [{"ticket": "RHCLOUD-5", "comment_id": "40",
                          "classification": "actionable", "actions": ["A-1"]}],
            "actions": [{
                "id": "A-1", "type": "answer", "question": "Q-1", "kind": "factual",
                "confidence": "high", "summary": "Keep it.",
                "citations": [{"type": "comment", "ticket": "RHCLOUD-5",
                               "comment_id": "40", "quote": "Keep current behavior."}],
            }],
        }
        actions, errors = _resolver_action_validation(manifest, resolution)
        assert errors == [], errors
        return actions[0]["kind"]

    assert kind_for("human") == "factual"
    assert kind_for("triage") == "decision"
    assert kind_for("review") == "decision"
    assert kind_for("other_bot") == "decision"


def test_epic_comments_always_yield_a_decision():
    # R-H5: a factual answer backed by a human Epic comment is still a decision.
    from actions import _resolver_action_validation

    source = {
        "ticket": "RHCLOUD-1", "comment_id": "50", "author": "A",
        "author_class": "human", "role": "epic", "body": "Keep current behavior.",
    }
    manifest = {
        "comments": [source], "parent_key": "RHCLOUD-1",
        "open_questions": [{"id": "Q-1", "scope": "tickets"}],
        "ticket_snapshots": [{"key": "RHCLOUD-5"}],
    }
    resolution = {
        "comments": [{"ticket": "RHCLOUD-1", "comment_id": "50",
                      "classification": "actionable", "actions": ["A-1"]}],
        "actions": [{
            "id": "A-1", "type": "answer", "question": "Q-1", "kind": "factual",
            "confidence": "high", "summary": "Keep it.",
            "citations": [{"type": "comment", "ticket": "RHCLOUD-1",
                           "comment_id": "50", "quote": "Keep current behavior."}],
        }],
    }
    actions, errors = _resolver_action_validation(manifest, resolution)
    assert errors == [], errors
    assert actions[0]["kind"] == "decision"


def test_unpark_track_depends_on_parking_reason():
    # R-K1 / R-K4: a question-reason unpark runs the planner track; every other
    # parking reason stays on the direct track.
    from actions import _resolver_action_validation

    def track_for(reason_type):
        source = {
            "ticket": "RHCLOUD-5", "comment_id": "60", "author": "A",
            "author_class": "human", "role": "child", "body": "Please unpark RHCLOUD-5.",
        }
        manifest = {
            "comments": [source], "open_questions": [],
            "ticket_snapshots": [{"key": "RHCLOUD-5"}],
            "parked_tickets": [{"ticket_id": "RHCLOUD-5", "reasons": [{"type": reason_type}]}],
        }
        resolution = {
            "comments": [{"ticket": "RHCLOUD-5", "comment_id": "60",
                          "classification": "actionable", "actions": ["A-1"]}],
            "actions": [{
                "id": "A-1", "type": "unpark", "ticket": "RHCLOUD-5", "kind": "decision",
                "proposal": "Unpark it.",
                "citations": [{"type": "comment", "ticket": "RHCLOUD-5",
                               "comment_id": "60", "quote": "Please unpark RHCLOUD-5."}],
            }],
        }
        actions, errors = _resolver_action_validation(manifest, resolution)
        assert errors == [], errors
        return actions[0]["application_track"]

    assert track_for("question") == "planner"
    assert track_for("external_dependency") == "direct"
    assert track_for("manual") == "direct"


def test_resolver_citations_must_match_loaded_repo_doc_pr_and_jira_evidence(tmp_path):
    actions = importlib.import_module("actions")
    root = tmp_path / "insights-rbac"
    (root / "rbac").mkdir(parents=True)
    (root / "rbac" / "models.py").write_text("class User: pass\n", encoding="utf-8")
    doc_path = tmp_path / "api-guide.md"
    doc_path.write_text("Reviewed API guide", encoding="utf-8")
    manifest = {
        "ticket_snapshots": [{"key": "RHCLOUD-123"}],
        "jira_documents": ["RHCLOUD-900"],
        "repository_snapshots": [{
            "repo": "org/insights-rbac", "repository_names": ["insights-rbac"], "path": str(root),
        }],
        "project_documents": [{"path": str(doc_path), "url": "https://docs.example/api-guide", "id": "api-guide"}],
        "review_documents": [],
        "pull_requests": [{
            "repository": "insights-rbac", "upstream": "org/insights-rbac", "number": 42,
            "url": "https://github.com/org/insights-rbac/pull/42",
        }],
    }

    assert actions._resolver_citation_is_verified(
        {"type": "path", "repository": "insights-rbac", "path": "rbac/models.py"}, manifest,
    )
    assert not actions._resolver_citation_is_verified(
        {"type": "path", "repository": "insights-rbac", "path": "../secrets.txt"}, manifest,
    )
    assert not actions._resolver_citation_is_verified(
        {"type": "path", "repository": "insights-rbac", "path": "rbac/missing.py"}, manifest,
    )
    assert actions._resolver_citation_is_verified(
        {"type": "doc", "ref": "https://docs.example/api-guide"}, manifest,
    )
    assert actions._resolver_citation_is_verified(
        {"type": "pr", "repository": "insights-rbac", "number": 42}, manifest,
    )
    assert not actions._resolver_citation_is_verified(
        {"type": "pr", "repository": "insights-rbac", "number": 43}, manifest,
    )
    assert actions._resolver_citation_is_verified({"type": "jira", "key": "RHCLOUD-900"}, manifest)
    assert not actions._resolver_citation_is_verified({"type": "jira", "key": "RHCLOUD-901"}, manifest)


def test_read_only_review_pr_lookup_returns_only_matching_open_prs(monkeypatch):
    actions = importlib.import_module("actions")
    calls = []

    def run_gh(arguments):
        calls.append(arguments)
        return '[{"number":42,"title":"Fix [RHCLOUD-123]","labels":[{"name":"ready"}],"author":{"login":"alice"}},' \
            '{"number":43,"title":"Different ticket","labels":[],"author":{"login":"bob"}}]'

    monkeypatch.setattr(actions, "run_gh", run_gh)
    pull_requests, errors = actions.list_review_pull_requests(
        "RHCLOUD-123", ["insights-rbac"],
        project_repos={"insights-rbac": {"upstream": "https://github.com/org/insights-rbac"}},
    )

    assert errors == {}
    assert pull_requests == [{
        "repository": "insights-rbac", "upstream": "org/insights-rbac", "tickets": ["RHCLOUD-123"], "number": 42,
        "title": "Fix [RHCLOUD-123]", "url": "https://github.com/org/insights-rbac/pull/42",
        "author": "alice", "author_is_bot": False, "labels": ["ready"],
    }]
    assert calls == [[
        "pr", "list", "--repo", "org/insights-rbac", "--state", "open", "--limit", "1000",
        "--json", "number,title,labels,author",
    ]]


def test_resolver_watermark_requires_a_reread_verified_bot_receipt(monkeypatch):
    actions = importlib.import_module("actions")
    monkeypatch.setattr(
        actions, "is_bot_authored",
        lambda comment: comment.get("author", {}).get("accountId") == "coordinator-bot",
    )
    receipt = {
        "id": "700",
        "body": "RESOLVER: Coordinator update - Comment resolution\n[resolve-watermark: 2026-12-18T12:00:00Z · last-ids: ]\nResolver run: 456 " + "a" * 64,
        "author": {"accountId": "coordinator-bot"},
    }
    issue = {"key": "RHCLOUD-123", "comments": [receipt]}
    watermark = "[resolve-watermark: 2026-12-18T12:00:00Z · last-ids: ]"
    run = "Resolver run: 456 " + "a" * 64

    assert actions.verified_resolver_receipt(issue, "700", watermark, run)
    assert not actions.verified_resolver_receipt(issue, "701", watermark, run)
    wrong_author = {**issue, "comments": [{**receipt, "author": {"accountId": "human"}}]}
    assert not actions.verified_resolver_receipt(wrong_author, "700", watermark, run)
    # mcp-atlassian re-renders the posted wiki markup to markdown on read and
    # strips the brackets from the watermark line; the receipt must still
    # verify against the rendered body.
    rendered = {
        **issue,
        "comments": [{
            **receipt,
            "body": "RESOLVER: Coordinator update - Comment resolution\nresolve-watermark: 2026-12-18T12:00:00Z · last-ids: \nResolver run: 456 " + "a" * 64,
        }],
    }
    assert actions.verified_resolver_receipt(rendered, "700", watermark, run)
    altered_hash = {
        **issue,
        "comments": [{
            **receipt,
            "body": "RESOLVER: Coordinator update - Comment resolution\nresolve-watermark: 2026-12-18T12:00:00Z · last-ids: \nResolver run: 456 " + "b" * 64,
        }],
    }
    assert not actions.verified_resolver_receipt(altered_hash, "700", watermark, run)


def test_resolver_comment_audit_preserves_classification_and_source_identity():
    actions = importlib.import_module("actions")
    manifest = {"comments": [{
        "ticket": "RHCLOUD-123", "comment_id": "456", "author": "Reviewer",
        "author_id": "reviewer-id", "author_class": "review", "created": "2026-12-18T10:00:00Z",
        "question_ids": ["Q-2"], "jira_keys": ["RHCLOUD-900"],
    }]}
    resolution = {"comments": [{
        "ticket": "RHCLOUD-123", "comment_id": "456", "classification": "informational",
        "actions": ["A-2"], "note": "Review comment records a test result.",
    }]}

    assert actions._resolver_comment_audit(manifest, resolution, {"A-2": "R-1"}) == [{
        "ticket": "RHCLOUD-123", "comment_id": "456", "author": "Reviewer",
        "author_id": "reviewer-id", "author_class": "review", "created": "2026-12-18T10:00:00Z",
        "classification": "informational", "note": "Review comment records a test result.",
        "action_ids": ["A-2"], "recommendation_ids": ["R-1"],
        "question_ids": ["Q-2"], "jira_keys": ["RHCLOUD-900"],
    }]


def test_resolver_comment_audit_rejects_missing_or_misattributed_classification():
    actions = importlib.import_module("actions")
    manifest = {"comments": [{"ticket": "RHCLOUD-123", "comment_id": "456"}]}
    with pytest.raises(ValueError, match="cover every collected comment"):
        actions._resolver_comment_audit(manifest, {"comments": []})
    with pytest.raises(ValueError, match="wrong ticket"):
        actions._resolver_comment_audit(manifest, {"comments": [{
            "ticket": "RHCLOUD-999", "comment_id": "456", "classification": "noise",
        }]})


def test_fullsend_triage_verdict_requires_a_verbatim_quote():
    # R-G2: a Fullsend triage verdict is accepted only with a verbatim quote
    # from the Fullsend comment; a fabricated quote is rejected.
    importlib.import_module("actions")  # initialize the module chain
    validate = importlib.import_module("resolver_validation").validate_resolver_triage_verdicts
    manifest = {
        "triage_verdicts": [],
        "plan": {"tickets": [{"id": "RHCLOUD-5"}]},
        "comments": [{
            "ticket": "RHCLOUD-5", "comment_id": "60", "author_class": "triage",
            "body": "Fullsend result: RHCLOUD-5 is ready to implement.",
        }],
    }

    def verdict(quote):
        return {
            "key": "RHCLOUD-5", "verdict": "ready", "reason": "Fullsend reports it is ready",
            "source": "fullsend", "extracted": True,
            "citation": {"ticket": "RHCLOUD-5", "comment_id": "60", "quote": quote},
        }

    result, errors = validate(manifest, {"triage_verdicts": [verdict("RHCLOUD-5 is ready to implement")]})
    assert errors == []
    assert [item["key"] for item in result] == ["RHCLOUD-5"]

    _, errors = validate(manifest, {"triage_verdicts": [verdict("a verdict nobody actually wrote")]})
    assert any("has no verified quoted Fullsend comment" in error for error in errors)


UNPARK_CONFIG = ("dev-bot-coordinator", "customfield_10001", "implementation-bot")


def _run_unpark(actions, monkeypatch, *, plan_tickets, plan_parking, manifest_extra, questions=None):
    """Drive a direct unpark and return the action's application status and note."""
    control = {"key": "RHCLOUD-101", "fields": {
        "parent": {"key": "RHCLOUD-100"},
        "labels": ["dev-bot-coordinator", "dev-bot-coordinator:active"],
        "customfield_10001": {"id": "team-1"},
    }}
    state = {"data": {
        "status": "published", "plan_version": 4,
        "input_snapshot_hash": "a" * 64, "ticket_snapshot": {},
        "plan": {
            "plan_version": 4, "tickets": plan_tickets, "criteria": [],
            "questions": questions or [], "diff": [], "parking": plan_parking,
        },
        "validation_manifest": {
            "implementation_tickets": [{"key": ticket["id"]} for ticket in plan_tickets],
            **manifest_extra,
        },
    }}
    planner_dir = Path(__file__).resolve().parents[1].parent / "project-planner"
    if str(planner_dir) not in sys.path:
        sys.path.insert(0, str(planner_dir))
    import planner_task_document_state
    monkeypatch.setattr(planner_task_document_state, "read_state", lambda *_a, **_k: state)
    monkeypatch.setattr(planner_task_document_state, "store_state", lambda *_a, **_k: None)
    action_map = {"A-1": {
        "status": "accepted", "application_track": "direct", "type": "unpark",
        "ticket": "RHCLOUD-102", "decision_comment_id": "700", "decision_author": "Reviewer",
        "citations": [{"type": "comment", "ticket": "RHCLOUD-101", "comment_id": "700", "quote": "unpark"}],
    }}
    result, _warning = actions.apply_direct_resolver_parking(
        control, {"plan_version": 4}, action_map, ["A-1"], UNPARK_CONFIG,
    )
    return result["A-1"].get("application_status"), result["A-1"].get("application_note", "")


def test_unpark_is_refused_until_every_stored_reason_is_resolved(monkeypatch):
    # R-H7: a direct unpark is blocked while any stored parking reason is
    # unresolved, checked per reason type from questions, Jira blockers, catalog
    # routes and parked ancestors.
    actions = importlib.import_module("actions")
    contract = importlib.import_module("plan_contract")

    def agent_ticket(key, deps=()):
        return {"id": key, "action": "keep", "dependencies": list(deps),
                "routing": {"lane": "agent", "repository": "restricted-repo"}}

    # question: an open ticket-scoped question keeps the ticket parked.
    status, note = _run_unpark(
        actions, monkeypatch,
        plan_tickets=[agent_ticket("RHCLOUD-102")],
        plan_parking=[{"ticket_id": "RHCLOUD-102", "reasons": [{"type": "question", "question_ids": ["Q-1"]}]}],
        manifest_extra={"agent_routes": {"restricted-repo": {"team_id": "team-1"}}},
        questions=[{"id": "Q-1", "scope": "tickets", "ticket_ids": ["RHCLOUD-102"]}],
    )
    assert status == "blocked" and "open questions Q-1" in note

    # external_dependency: an incomplete Jira blocker keeps it parked.
    monkeypatch.setattr(actions, "get_resolver_issue",
                        lambda *_a, **_k: {"key": "RHCLOUD-900", "fields": {"status": {"name": "In Progress"}}})
    status, note = _run_unpark(
        actions, monkeypatch,
        plan_tickets=[agent_ticket("RHCLOUD-102")],
        plan_parking=[{"ticket_id": "RHCLOUD-102", "reasons": [{
            "type": "external_dependency", "blocker_key": "RHCLOUD-900", "status": "In Progress", "in_epic": False,
        }]}],
        manifest_extra={
            "agent_routes": {"restricted-repo": {"team_id": "team-1"}},
            "external_dependencies": {"RHCLOUD-102": [{"key": "RHCLOUD-900", "status": "In Progress", "in_epic": False}]},
        },
    )
    assert status == "blocked" and "RHCLOUD-900" in note

    # no_implementation_agent: a repository with no catalog route keeps it parked.
    monkeypatch.setattr(actions, "bot_registry", lambda: {"agents": {}})
    monkeypatch.setattr(actions, "coordinator_repositories", lambda: set())
    monkeypatch.setattr(actions, "implementation_bot", lambda: {})
    monkeypatch.setattr(actions, "delegated_implementations", lambda: {})
    status, note = _run_unpark(
        actions, monkeypatch,
        plan_tickets=[agent_ticket("RHCLOUD-102")],
        plan_parking=[{"ticket_id": "RHCLOUD-102", "reasons": [{
            "type": "no_implementation_agent", "repository": "restricted-repo", "team": "team-1",
        }]}],
        manifest_extra={"agent_routes": {}, "available_repositories": [], "control_team_id": "team-1"},
    )
    assert status == "blocked" and "no implementation route" in note

    # dependent_of: a still-parked ancestor keeps the dependent parked.
    status, note = _run_unpark(
        actions, monkeypatch,
        plan_tickets=[agent_ticket("RHCLOUD-102", deps=["RHCLOUD-105"]),
                      {"id": "RHCLOUD-105", "action": "keep", "dependencies": [], "routing": {"lane": "human"}}],
        plan_parking=[
            {"ticket_id": "RHCLOUD-105", "reasons": [{"type": "manual", "text": "Policy hold"}]},
            {"ticket_id": "RHCLOUD-102", "reasons": [{"type": "dependent_of", "ticket_ids": ["RHCLOUD-105"]}]},
        ],
        manifest_extra={
            "agent_routes": {"restricted-repo": {"team_id": "team-1"}},
            "manual_parking": [{"ticket_id": "RHCLOUD-105", "text": "Policy hold", "author": "A", "source_comment_id": "9"}],
        },
    )
    assert status == "blocked" and "RHCLOUD-105" in note

    # manual: an accepted unpark clears a manual reason, so it no longer parks.
    plan = {"tickets": [{"id": "RHCLOUD-102", "action": "keep", "dependencies": [], "routing": {"lane": "human"}}]}
    base = {"implementation_tickets": [{"key": "RHCLOUD-102"}]}
    assert contract.expected_parking(plan, {**base, "manual_parking": [{"ticket_id": "RHCLOUD-102", "text": "hold"}]})
    assert contract.expected_parking(plan, {**base, "manual_parking": []}) == []


def test_resolver_comment_renders_every_section_with_the_watermark_marker(monkeypatch):
    # R-I1: one published RESOLVER: comment carries the intake summary, recorded
    # answers, direct and planner changes, new questions, unanswered questions,
    # parked status, triage verdicts and the watermark marker.
    import hashlib
    import json

    actions = importlib.import_module("actions")
    resolver_state = importlib.import_module("resolver_state")

    def citation():
        return {"type": "comment", "ticket": "RHCLOUD-102", "comment_id": "60",
                "quote": "approved the plan", "author": "Reviewer"}

    comments = [
        {"ticket": "RHCLOUD-102", "comment_id": "60", "role": "child", "author": "Reviewer",
         "author_id": "human-1", "author_class": "human", "created": "2026-12-18T10:00:00Z",
         "body": "The reviewer approved the plan and asked to refine and escalate the work.",
         "question_ids": [], "jira_keys": []},
        {"ticket": "RHCLOUD-102", "comment_id": "61", "role": "child", "author": "Reviewer",
         "author_id": "human-1", "author_class": "human", "created": "2026-12-18T10:01:00Z",
         "body": "Just a passing note.", "question_ids": [], "jira_keys": []},
    ]
    manifest = {
        "control_key": "RHCLOUD-101", "parent_key": "RHCLOUD-100", "request_comment_id": "700",
        "run_started": "2026-12-18T12:00:00Z", "watermark": "2026-12-18T09:00:00Z",
        "total_cap_hit": False, "plan_application_already_applied": False,
        "ticket_stats": {"RHCLOUD-102": {"new": 2, "selected": 2, "skipped": 0}},
        "comments": comments,
        "open_questions": [
            {"id": "Q-1", "scope": "tickets", "ticket_ids": ["RHCLOUD-102"], "question": "Which approach is approved?"},
            {"id": "Q-2", "scope": "epic", "ticket_ids": [], "question": "What is the overall scope?"},
        ],
        "parked_tickets": [{"ticket_id": "RHCLOUD-104", "reasons": [
            {"type": "manual", "text": "Policy hold", "author": "Reviewer", "source_comment_id": "60"}]}],
        "triage_verdicts": [{
            "source": "builtin", "key": "RHCLOUD-102", "verdict": "ready", "reason": "Looks ready",
            "evidence": "CI is green",
            "citation": {"ticket": "RHCLOUD-101", "comment_id": "500", "quote": "[triage-verdict] RHCLOUD-102: ready"},
        }],
        "plan": {"tickets": [{"id": "RHCLOUD-102"}, {"id": "RHCLOUD-103"}]},
        "resolve_settings": {"resolve-answers": "auto-factual"},
        "limits": {"per_issue_read_cap": 50}, "read_errors": [],
    }
    manifest["manifest_sha256"] = hashlib.sha256(json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()

    resolution = {
        "comments": [
            {"ticket": "RHCLOUD-102", "comment_id": "60", "classification": "actionable",
             "actions": ["A-1", "A-2", "A-3", "A-4"]},
            {"ticket": "RHCLOUD-102", "comment_id": "61", "classification": "informational",
             "note": "No action needed.", "actions": []},
        ],
        "actions": [
            {"id": "A-1", "type": "answer", "kind": "factual", "confidence": "high", "question": "Q-1",
             "ticket": "RHCLOUD-102", "summary": "Use the approved approach.", "citations": [citation()]},
            {"id": "A-2", "type": "park", "ticket": "RHCLOUD-105", "proposal": "Hold for a policy call.",
             "citations": [citation()]},
            {"id": "A-3", "type": "refine", "ticket": "RHCLOUD-103", "proposal": "Split the ticket.",
             "citations": [citation()]},
            {"id": "A-4", "type": "escalate", "ticket": "RHCLOUD-102", "proposal": "Need a product decision.",
             "citations": [citation()]},
        ],
        "triage_verdicts": [{"source": "builtin", "key": "RHCLOUD-102", "verdict": "ready", "reason": "Looks ready"}],
        "unanswered_questions": ["Q-2"],
        "parked": [{"ticket_id": "RHCLOUD-104", "reasons_resolved": [],
                    "reasons_remaining": [{"type": "manual", "text": "Policy hold"}], "proposal": "keep"}],
    }

    control = {"key": "RHCLOUD-101", "fields": {"summary": "Coordinator", "parent": {"key": "RHCLOUD-100"}}}
    posted = {}
    monkeypatch.setattr(actions, "checked_resolver_control", lambda *_a, **_k: control)
    monkeypatch.setattr(resolver_state, "read", lambda _key: {"control_key": "RHCLOUD-101", "runs": {}})
    monkeypatch.setattr(resolver_state, "write", lambda *_a, **_k: None)
    monkeypatch.setattr(actions, "_read_coordinator_plan_state", lambda *_a, **_k: None)
    monkeypatch.setattr(actions, "verified_resolver_receipt", lambda *_a, **_k: True)
    monkeypatch.setattr(actions, "get_resolver_issue", lambda *_a, **_k: control)
    monkeypatch.setattr(actions, "apply_direct_resolver_answers",
                        lambda _c, _h, _run, action_map, _ids, _cfg: (action_map, None))

    def call_write(tool, arguments):
        if tool == "jira_add_comment":
            posted["body"] = arguments["comment"]
        return {"id": "999"}

    monkeypatch.setattr(actions, "call_write", call_write)

    result = actions.resolve_publish({
        "control_key": "RHCLOUD-101", "request_comment_id": "700",
        "manifest": manifest, "resolution": resolution,
    }, UNPARK_CONFIG)

    assert result["status"] == "published"
    body = posted["body"]
    for section in (
        "RESOLVER: Coordinator update - Comment resolution",
        "**Comment intake**", "**Triage verdicts**", "**Recorded automatically**",
        "**Direct changes**", "**For the Planner**", "**New questions (proposed escalations)**",
        "**Questions still unanswered**", "**Parked tickets**",
        "**Informational and noise comments**",
    ):
        assert section in body, section
    assert "- R-1 · answer · RHCLOUD-102" in body            # recorded answer
    assert "- R-2 · park · RHCLOUD-105" in body              # direct change
    assert "- R-3 · refine · RHCLOUD-103" in body            # planner change
    assert "- R-4 · RHCLOUD-102" in body                     # escalation
    assert "- Q-2 · epic" in body                            # unanswered question
    assert "RHCLOUD-104" in body                             # parked ticket
    assert "[resolve-watermark:" in body                     # watermark marker
    assert "Resolver run: 700 " in body
