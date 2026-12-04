"""Regression coverage for idempotent inline comment publishing."""

import json
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest

WORKFLOW_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW_DIR))

import post_inline_comments as publisher  # noqa: E402


def test_existing_finding_on_later_page_is_not_reposted(tmp_path, monkeypatch, capsys):
    head = "a" * 40
    body = (
        "**[F1]** Claim\n\n**Severity:** blocking\n\n**Dimension:** correctness\n\n**Location:** file.py:3\n\n**Trigger:** Input\n\n"
        "**Scenario:**\n1. Send input\n2. Reach the changed branch\n\n"
        "**Expected result:** The request succeeds\n\n**Actual result:** The request fails\n\n"
        "**Impact:** Failure\n\n**Evidence:** Source\n\n**Suggested fix:** Fix\n\n"
        "<!-- dev-review-bot:fabric-access-finding:F1 -->"
    )
    comment = {"id": "F1", "path": "file.py", "line": 3, "side": "RIGHT", "body": body}
    comments_file = tmp_path / "comments.json"
    comments_file.write_text(json.dumps([comment]))
    existing = {**comment, "id": 42, "commit_id": head}
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        if command[-2:] == ["--jq", ".head.sha"]:
            return CompletedProcess(command, 0, stdout=head + "\n", stderr="")
        if command[-2:] == ["--paginate", "--slurp"]:
            return CompletedProcess(command, 0, stdout=json.dumps([[], [existing]]), stderr="")
        assert command[2:5] == ["repos/org/repo/pulls/comments/42", "--method", "PATCH"]
        assert "**Next steps:**" in command[-1]
        return CompletedProcess(command, 0, stdout=json.dumps({"id": 42}), stderr="")

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", [
        "post_inline_comments.py", "--repo", "org/repo", "--pr", "7",
        "--head-sha", head, "--comments", str(comments_file),
    ])

    publisher.main()

    assert json.loads(capsys.readouterr().out) == {"posted": 0, "updated": 1, "unchanged": 0}
    assert len(calls) == 3


def test_skill_formatted_inline_comment_can_be_published(tmp_path, monkeypatch, capsys):
    head = "a" * 40
    body = ("🟠 [F1] Keep the alias.\n\n**Severity:** suggestion\n\n**Dimension:** correctness\n\n"
            "**Location:** file.py:3\n\n**Trigger:** The client sends the old alias\n\n"
            "**Scenario:**\n1. The client sends the old alias\n2. The changed handler rejects it\n\n"
            "**Expected result:** The old alias remains supported\n\n"
            "**Actual result:** The handler rejects the old alias\n\n"
            "**Impact:** The request fails\n\n**Evidence:** The code rejects it [R1]\n\n"
            "**Suggested fix:** Keep the alias\n\n<!-- dev-review-bot:fabric-access-finding:F1 -->")
    comments_file = tmp_path / "comments.json"
    comments_file.write_text(json.dumps([{"id": "F1", "path": "file.py", "line": 3,
                                          "side": "RIGHT", "format": "custom", "body": body}]))
    calls = []
    monkeypatch.setattr(publisher, "current_head", lambda *_args: head)

    def fake_api(endpoint, method, payload=None):
        calls.append((method, payload))
        return [] if method == "GET" else {"id": 123}

    monkeypatch.setattr(publisher, "api", fake_api)
    monkeypatch.setattr(sys, "argv", ["post_inline_comments.py", "--repo", "org/repo", "--pr", "7",
                                      "--head-sha", head, "--comments", str(comments_file)])
    publisher.main()
    assert json.loads(capsys.readouterr().out)["posted"] == 1
    assert calls[-1][1]["body"].startswith(body)
    assert "**Status Comment:** Pending the first review." in calls[-1][1]["body"]
    assert "**Next steps:**" in calls[-1][1]["body"]


def test_rejected_ledger_finding_needs_no_comment_url(tmp_path, monkeypatch, capsys):
    head = "a" * 40
    f2_url = "https://github.com/org/repo/pull/7#discussion_r42"
    ledger = [
        {"id": "F2", "status": "addressed"},
        {"id": "F1", "status": "rejected"},
    ]
    comments_file = tmp_path / "comments.json"
    comments_file.write_text("[]")
    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text(json.dumps(ledger))
    links_file = tmp_path / "comment-links.json"
    existing = [{
        "id": 42, "commit_id": head, "path": "file.py", "line": 3, "side": "RIGHT",
        "body": "<!-- dev-review-bot:fabric-access-finding:F2 -->",
        "html_url": f2_url,
    }]

    monkeypatch.setattr(publisher, "current_head", lambda *_args: head)
    monkeypatch.setattr(publisher, "api", lambda *_args, **_kwargs: existing)
    monkeypatch.setattr(sys, "argv", [
        "post_inline_comments.py", "--repo", "org/repo", "--pr", "7",
        "--head-sha", head, "--comments", str(comments_file),
        "--ledger", str(ledger_file), "--comment-links-output", str(links_file),
    ])

    publisher.main()

    expected = {"posted": 0, "updated": 0, "unchanged": 0, "comment_urls": {"F2": f2_url}}
    assert json.loads(capsys.readouterr().out) == expected
    assert json.loads(links_file.read_text()) == {"F2": f2_url}


def test_missing_link_for_addressed_ledger_finding_still_fails(tmp_path, monkeypatch):
    head = "a" * 40
    ledger = [
        {"id": "F2", "status": "addressed"},
        {"id": "F1", "status": "rejected"},
    ]
    comments_file = tmp_path / "comments.json"
    comments_file.write_text("[]")
    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text(json.dumps(ledger))
    links_file = tmp_path / "comment-links.json"

    monkeypatch.setattr(publisher, "current_head", lambda *_args: head)
    monkeypatch.setattr(publisher, "api", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(sys, "argv", [
        "post_inline_comments.py", "--repo", "org/repo", "--pr", "7",
        "--head-sha", head, "--comments", str(comments_file),
        "--ledger", str(ledger_file), "--comment-links-output", str(links_file),
    ])

    with pytest.raises(RuntimeError, match=r"No inline comment URL found for finding\(s\): F2$"):
        publisher.main()
    assert not links_file.exists()
