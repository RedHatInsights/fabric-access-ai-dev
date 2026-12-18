"""Resolver responses are untrusted until citations and coverage are verified."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from resolver_validation import validate_resolution  # noqa: E402


def fixture():
    manifest = {
        "comments": [
            {"comment_id": "11", "ticket": "RHCLOUD-123", "author": "Pat",
             "author_class": "human", "body": "The endpoint is ready.\nUse the new route."},
            {"comment_id": "12", "ticket": "RHCLOUD-124", "author": "Review bot",
             "author_class": "review", "body": "A separate ticket is required."},
        ],
        "planner_plan": {"questions": [{"id": "Q-1", "scope": "tickets"}]},
    }
    result = {
        "comments": [
            {"comment_id": "11", "ticket": "RHCLOUD-123", "classification": "actionable", "actions": ["A-1"]},
            {"comment_id": "12", "ticket": "RHCLOUD-124", "classification": "actionable", "actions": ["A-2"]},
        ],
        "actions": [
            {"id": "A-1", "type": "answer", "ticket": "RHCLOUD-123", "question": "Q-1",
             "kind": "factual", "confidence": "high", "proposal": "The endpoint is ready.",
             "citations": [{"type": "comment", "ticket": "RHCLOUD-123", "comment_id": "11",
                            "quote": "The endpoint is ready. Use the new route."}]},
            {"id": "A-2", "type": "create", "ticket": "P-1", "kind": "factual", "confidence": "high",
             "proposal": "Create the separate ticket.", "citations": [{"type": "comment", "ticket": "RHCLOUD-124",
                            "comment_id": "12", "quote": "A separate ticket is required."}]},
        ],
    }
    return manifest, result


def validate(manifest, result):
    return validate_resolution(manifest, result, jira_exists=lambda _key: True, pr_exists=lambda _repo, _number: False)


def test_factual_answer_and_bot_scope_proposal_are_classified_separately():
    manifest, result = fixture()
    checked = validate(manifest, result)
    assert checked["status"] == "valid"
    assert [(action["kind"], action["track"]) for action in checked["actions"]] == [
        ("factual", "direct"), ("decision", "planner"),
    ]


def test_missing_or_duplicate_classification_fails():
    manifest, result = fixture()
    result["comments"].pop()
    checked = validate(manifest, result)
    assert checked["status"] == "invalid"
    assert checked["unclassified"] == ["12"]
    result["comments"].append(result["comments"][0])
    assert any("duplicate" in error for error in validate(manifest, result)["errors"])


def test_unclassified_fallback_keeps_comments_for_human_review():
    manifest, result = fixture()
    result["comments"].pop()
    result["actions"].pop()
    checked = validate_resolution(manifest, result, jira_exists=lambda _key: True,
                                  pr_exists=lambda _repo, _number: False, allow_unclassified=True)
    assert checked["status"] == "valid"
    assert checked["unclassified"] == ["12"]
    assert checked["comments"][-1]["classification"] == "informational"
    assert "human review" in checked["comments"][-1]["note"]
    assert [action["id"] for action in checked["actions"]] == ["A-1"]


def test_fabricated_or_empty_quote_drops_the_action():
    manifest, result = fixture()
    result["actions"][0]["citations"][0]["quote"] = "fabricated"
    checked = validate(manifest, result)
    assert [action["id"] for action in checked["actions"]] == ["A-2"]
    assert checked["dropped"][0]["action"] == "A-1"
    result["actions"][0]["citations"][0]["quote"] = "   "
    assert validate(manifest, result)["dropped"][0]["action"] == "A-1"


def test_factual_answer_needs_high_confidence_and_ticket_scope():
    manifest, result = fixture()
    result["actions"][0]["confidence"] = "medium"
    assert validate(manifest, result)["actions"][0]["kind"] == "decision"
    result["actions"][0]["confidence"] = "high"
    manifest["planner_plan"]["questions"][0]["scope"] = "epic"
    assert validate(manifest, result)["actions"][0]["kind"] == "decision"


def test_path_citations_stay_inside_the_selected_checkout(tmp_path):
    manifest, result = fixture()
    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / "model.py").write_text("verified", encoding="utf-8")
    manifest["repo_checkouts"] = [{"repo": "example/demo", "path": str(checkout)}]
    result["actions"][0]["citations"] = [{"type": "path", "repository": "demo", "path": "model.py"}]
    assert validate(manifest, result)["actions"][0]["id"] == "A-1"
    result["actions"][0]["citations"][0]["path"] = "../outside"
    assert validate(manifest, result)["dropped"][0]["action"] == "A-1"


def test_unpark_is_dropped_unless_all_live_reasons_are_verified():
    manifest, result = fixture()
    result["actions"][0]["type"] = "unpark"
    assert validate(manifest, result)["dropped"][0]["reason"] == "Parking reasons were not verified"
    checked = validate_resolution(manifest, result, jira_exists=lambda _key: True,
                                  pr_exists=lambda _repo, _number: False,
                                  unpark_verified=lambda _action: (False, "Blocker remains open"))
    assert checked["dropped"][0]["reason"] == "Blocker remains open"
    checked = validate_resolution(manifest, result, jira_exists=lambda _key: True,
                                  pr_exists=lambda _repo, _number: False,
                                  unpark_verified=lambda _action: (True, ""))
    assert checked["actions"][0]["track"] == "direct"
