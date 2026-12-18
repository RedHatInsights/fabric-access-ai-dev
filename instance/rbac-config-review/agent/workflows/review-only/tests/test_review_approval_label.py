"""Approval is withheld only when verified ledger entries remain open."""

import json
import sys
from pathlib import Path
from subprocess import CompletedProcess

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_approval_label as approval  # noqa: E402


def test_rejected_candidates_do_not_block_approval(monkeypatch, tmp_path):
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps([{"status": "rejected"}, {"status": "addressed"}]))
    calls = []
    monkeypatch.setattr(approval, "_check_revision", lambda *_: calls.append("check"))
    monkeypatch.setattr(approval, "_ensure_label", lambda *_: calls.append("ensure"))
    monkeypatch.setattr(approval, "_add_label", lambda *_: calls.append("add"))
    monkeypatch.setattr(approval, "_remove_label", lambda *_: calls.append("remove") or True)
    result = approval.synchronize("org/demo", 1, "a" * 40, "b" * 40, "sync", ledger)
    assert result["action"] == "added"
    assert result["verified_findings"] == 1
    assert calls == ["check", "ensure", "add", "check"]

    ledger.write_text(json.dumps([{"status": "rejected"}, {"status": "open"}]))
    calls.clear()
    result = approval.synchronize("org/demo", 1, "a" * 40, "b" * 40, "sync", ledger)
    assert result["action"] == "removed"
    assert calls == ["check", "remove", "check"]


def test_remove_label_noop_when_absent(monkeypatch):
    api_calls = []
    pull_calls = []
    monkeypatch.setattr(approval, "_api", lambda args: api_calls.append(args))
    monkeypatch.setattr(approval, "_read_pull", lambda repo, pr: pull_calls.append((repo, pr)))
    labels = [{"name": "unrelated-label"}]
    assert approval._remove_label("org/repo", 1, labels=labels) is False
    assert api_calls == []
    assert pull_calls == []


def test_remove_label_calls_api_when_present(monkeypatch):
    api_calls = []
    monkeypatch.setattr(
        approval,
        "_api",
        lambda args: (
            api_calls.append(args)
            or CompletedProcess(["gh", "api", *args], 0, stdout="HTTP/1.1 200 OK\n", stderr="")
        ),
    )
    labels = [{"name": "unrelated-label"}, {"name": approval.APPROVAL_LABEL["name"]}]
    assert approval._remove_label("org/repo", 1, labels=labels) is True
    assert len(api_calls) == 1
    assert any("DELETE" in arg for arg in api_calls[0])


def test_remove_label_fetches_labels_when_none(monkeypatch):
    pull_fetches = []
    api_calls = []
    monkeypatch.setattr(
        approval,
        "_read_pull",
        lambda repo, pr: (pull_fetches.append((repo, pr)) or {"labels": []}),
    )
    monkeypatch.setattr(approval, "_api", lambda args: api_calls.append(args))
    assert approval._remove_label("org/repo", 1, labels=None) is False
    assert pull_fetches == [("org/repo", 1)]
    assert api_calls == []

    pull_fetches.clear()
    monkeypatch.setattr(
        approval,
        "_read_pull",
        lambda repo, pr: (
            pull_fetches.append((repo, pr))
            or {"labels": [{"name": approval.APPROVAL_LABEL["name"]}]}
        ),
    )
    monkeypatch.setattr(
        approval,
        "_api",
        lambda args: (
            api_calls.append(args)
            or CompletedProcess(["gh", "api", *args], 0, stdout="HTTP/1.1 200 OK\n", stderr="")
        ),
    )
    assert approval._remove_label("org/repo", 1, labels=None) is True
    assert pull_fetches == [("org/repo", 1)]
    assert len(api_calls) == 1

