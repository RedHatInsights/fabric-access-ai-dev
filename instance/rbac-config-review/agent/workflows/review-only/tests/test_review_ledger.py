"""The persisted findings ledger: carry-forward status, re-verification, and the update counter."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

WORKFLOW_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW_DIR))

import impact_analysis as impact  # noqa: E402
import review_evidence as evidence  # noqa: E402


PATCH = """diff --git a/api/permissions.py b/api/permissions.py
--- a/api/permissions.py
+++ b/api/permissions.py
@@ -1,2 +1,2 @@
-PERMISSION = "inventory.read_hosts"
+PERMISSION = "inventory.read_systems"
 context = True
"""


def snapshot(tmp_path):
    target = tmp_path / "target"
    related = tmp_path / "related"
    (target / "api").mkdir(parents=True)
    related.mkdir()
    (target / "api" / "permissions.py").write_text('PERMISSION = "inventory.read_systems"\ncontext = True\n')
    (related / "client.py").write_text('permission = "inventory.read_hosts"\n')
    manifest = {
        "pr": {
            "repo": "org/rbac", "number": 7, "head_sha": "a" * 40,
            "base_sha": "b" * 40, "checkout_path": str(target),
            "diff_path": str(tmp_path / "pr.diff"),
        },
        "related": [{
            "id": "hbi", "repo": "org/hbi", "sha": "c" * 40,
            "path": str(related), "matches": ['HEAD:client.py:1:permission = "inventory.read_hosts"'],
        }],
        "docs": [],
    }
    (tmp_path / "pr.diff").write_text(PATCH)
    return manifest


def finding(ident="F1"):
    return {
        "id": ident, "category": "cross_repo", "severity": "blocking",
        "location": {"repo": "org/rbac", "file": "api/permissions.py", "line": 1},
        "claim": "Old permission disappears", "trigger": "HBI sends inventory.read_hosts",
        "impact": "The RBAC check rejects HBI requests", "suggested_fix": "Retain an alias",
        "scenario": ["HBI sends inventory.read_hosts", "RBAC checks the renamed permission"],
        "expected_result": "The existing inventory permission remains accepted.",
        "actual_result": "The renamed permission check rejects the request.",
        "evidence": {"explanation": "HBI still sends the old permission [R1]", "refs": [{
            "id": "R1", "repo": "org/hbi", "sha": "c" * 40, "file": "client.py", "line": 1,
        }]},
    }


def accept_one(manifest, report, ident="F1"):
    checked = evidence.validate_findings({"findings": [finding(ident)]}, manifest, report)
    return evidence.confirmed(checked, {"verdicts": [{
        "finding_id": ident, "status": "confirmed",
        "refutation_check": "Checked for a fallback alias", "reason": "No fallback exists",
    }]})


def assert_comment_card(body, ident="F1", status="Pending", dimension=None):
    assert f"<summary><code>{ident}</code> · {evidence.STATUS_ICONS[status]} ·" in body
    assert '<table>\n<tbody><tr><td width="720">' in body
    if dimension is not None:
        assert f"<strong>Review dimension</strong><br>{dimension}</p>" in body


def test_status_review_uses_icons_framed_details_and_pinned_links(tmp_path):
    manifest = snapshot(tmp_path)
    manifest["review_bot"] = {
        "login": "review-bot", "avatar_url": "https://avatars.githubusercontent.com/u/123?v=4",
    }
    first = {
        **finding(), "status": "open",
        "location": {**finding()["location"], "sha": "b" * 40, "side": "removed"},
        "refs": [{"repo": "org/hbi", "sha": "c" * 40, "file": "client.py", "line": 1}],
    }
    comment = {
        "id": "C1", "category": "participant_feedback", "status": "open", "severity": "suggestion",
        "source": "Human (@alice)", "source_author": "alice", "source_author_type": "User",
        "source_avatar_url": "https://avatars.githubusercontent.com/u/456?v=4",
        "source_comment_url": "https://github.com/org/rbac/pull/7#discussion_r123",
        "claim": "Keep old behavior",
        "status_note": 'See [the code](https://github.com/org/rbac/blob/' + "a" * 40
                       + '/api.py#L1) and `<unsafe>`.',
    }
    accepted = {**comment, "id": "C2", "human_decision": {
        "status": "accepted", "author": "bob", "summary": "Agreed",
    }}
    addressed = {**comment, "id": "C3", "status": "addressed",
                 "status_evidence": {"explanation": "Fixed", "refs": []}}
    rejected = {**comment, "id": "C4", "human_decision": {
        "status": "rejected", "author": "bob", "summary": "Not needed",
    }}
    body = evidence.render_status_review(manifest, [first, comment, accepted, addressed, rejected], 2)

    assert "⏳ **2**　·　👍 **1**　·　✅ **1**　·　✕ **1**" in body
    assert "🟩🟩⬜⬜⬜⬜⬜⬜⬜⬜ **20%**" in body
    assert "✅ **1**　·　⬜ **4**" not in body
    assert '<summary><code>F1</code> · ⏳ · 🔶 · <a href="https://github.com/review-bot"><img ' in body
    assert '<summary><code>C1</code> · ⏳ · <a href="https://github.com/alice"><img ' in body
    assert '<a href="https://github.com/alice"><img ' in body
    assert 'alt="Human (@alice)"' in body
    assert body.count('<table>\n<tbody><tr><td width="720">') == 5
    assert body.count("<tr>") == 5
    assert body.count("</summary>\n\n<br>\n\n<table>") == 5
    assert body.count("</details>\n\n---\n\n<details>") == 4
    assert "<blockquote>" not in body
    assert '<a href="review-comment:F1">Thread</a>' in body
    assert f'/blob/{"b" * 40}/api/permissions.py#L1' in body
    assert f'/blob/{"c" * 40}/client.py#L1' in body
    assert f'<a href="https://github.com/org/rbac/blob/{"a" * 40}/api.py#L1">the code</a>' in body
    assert "<h3>🔎 Assessment</h3>" in body
    assert "<h3>🛠️ Suggested fix</h3>" in body
    assert "<h3>🛠️ Fix to verify</h3>" in body
    assert "<h3>🔗 Evidence</h3>" in body
    assert "<code>&lt;unsafe&gt;</code>" in body
    assert "Human @bob explicitly accepted" in body
    assert "Human @bob explicitly rejected" in body
    assert "Fixed" in body
    assert "<code>/review-bot verify</code>" in body
    group = body.index("<summary>✅ <strong>1</strong> · Findings</summary>")
    assert body.index("<summary><code>C4</code>") < group < body.index("<summary><code>C3</code>")


def test_addressed_findings_share_one_collapsed_group(tmp_path):
    manifest = snapshot(tmp_path)
    findings = [
        {"id": "F1", "status": "addressed"},
        {"id": "F2", "status": "open"},
        {"id": "F3", "status": "addressed"},
        {"id": "C1", "status": "informational"},
    ]
    body = evidence.render_status_review(manifest, findings, 1)
    group = body.index("<summary>✅ <strong>2</strong> · Findings</summary>")
    assert body.index("<summary><code>F2</code>") < group
    assert group < body.index("<summary><code>F1</code>") < body.index("<summary><code>F3</code>")
    assert body.count("<summary>✅ <strong>2</strong> · Findings</summary>") == 1
    assert "<summary><code>C1</code>" not in body


@pytest.mark.parametrize(("statuses", "progress"), [
    ([], "⬜⬜⬜⬜⬜⬜⬜⬜⬜⬜ **—**"),
    (["addressed"], "🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩 **100%**"),
    (["addressed", "open", "open"], "🟩🟩🟩⬜⬜⬜⬜⬜⬜⬜ **33%**"),
])
def test_progress_handles_empty_complete_and_fractional_reviews(tmp_path, statuses, progress):
    manifest = snapshot(tmp_path)
    findings = [{"id": f"F{i}", "status": status} for i, status in enumerate(statuses, 1)]
    body = evidence.render_status_review(manifest, findings, 1)
    assert progress in body


@pytest.mark.parametrize(("body", "icon"), [
    ("[P0] Stop the outage.", "🟥"),
    ("**[P1] Preserve the grant.", "🔶"),
    ("[P2] Add a test.", "🔹"),
    ("[P3] Improve wording.", "▫️"),
    ("No stated priority.", ""),
])
def test_participant_priority_uses_only_the_matching_comment_revision(tmp_path, body, icon):
    manifest = snapshot(tmp_path)
    item = {"id": "C1", "category": "participant_feedback", "status": "open",
            "source_comment_key": "review-comment:123", "source_comment_updated_at": "2026-12-11",
            "claim": "Review feedback"}
    manifest["participant_comments"] = [{"comment_key": "review-comment:123",
        "updated_at": "2026-12-11", "body": body}]
    assert evidence._severity_icon(item, manifest) == icon
    manifest["participant_comments"][0]["updated_at"] = "2026-12-12"
    assert evidence._severity_icon(item, manifest) == ""


def test_restored_added_location_uses_first_revision_without_fabricating_base(tmp_path):
    manifest = snapshot(tmp_path)
    item = {"location": {"repo": "org/rbac", "file": "api/permissions.py", "line": 1, "side": "added"},
            "first_flagged_sha": "c" * 40}
    assert f'/blob/{"c" * 40}/api/permissions.py#L1' in evidence._location_link(item, manifest)
    item["location"]["side"] = "removed"
    assert evidence._location_link(item, manifest) == ""


def test_standard_review_states_the_originating_dimension(tmp_path):
    manifest = snapshot(tmp_path)
    manifest["review_plan"] = {"passes": [{"name": "cross-repo-dependencies"}]}
    report = impact.make_impact_report(manifest, PATCH)
    with pytest.raises(evidence.EvidenceError, match="source_dimensions"):
        evidence.validate_findings({"findings": [finding()]}, manifest, report)
    checked = evidence.validate_findings({"findings": [
        {**finding(), "source_dimensions": ["cross-repo-dependencies"]}
    ]}, manifest, report)
    text = evidence.render_review(manifest, checked)
    comments = evidence.render_inline_comments(checked)
    assert_comment_card(text, dimension="cross-repo-dependencies")
    assert "cross-repo-dependencies" in text
    assert "**Dimension:** cross-repo-dependencies" in comments[0]["body"]


def test_first_cycle_ledger_has_no_carried_entries(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    accepted = accept_one(manifest, report)
    ledger = evidence.apply_ledger_updates([], accepted, [], manifest["pr"]["head_sha"])
    assert len(ledger) == 1
    assert ledger[0]["status"] == "open"
    body = evidence.render_ledger(manifest, ledger, accepted, update_count=1)
    assert body.startswith("## Review 2\n")
    assert_comment_card(body, dimension="not recorded in prior review")
    assert "not recorded in prior review" in body
    assert "Old permission disappears" in body
    assert 'PERMISSION = "inventory.read_hosts"' not in body
    assert "fabric-access-review:" + "a" * 40 + ":" + "b" * 40 in body


def test_suppressed_bot_comment_must_remain_open_in_published_review(tmp_path, monkeypatch, capsys):
    manifest = snapshot(tmp_path)
    manifest["impact_path"] = str(tmp_path / "impact.json")
    Path(manifest["impact_path"]).write_text(json.dumps(impact.make_impact_report(manifest, PATCH)))
    manifest["review_plan"] = {
        "passes": [{"name": "documentation"}],
        "merge": {"dedup_jaccard": 0.4, "dedup_line_range": 5, "consensus_threshold": 3},
    }
    comment_key = "review-comment:123"
    manifest["participant_comments"] = [{
        "comment_key": comment_key, "source": "CodeRabbit", "author": "coderabbitai[bot]",
        "author_type": "Bot", "url": "https://github.com/org/rbac/pull/7#discussion_r123",
        "body": "The configuration flag is actually configurable.",
        "created_at": "2026-12-16T12:28:31Z", "updated_at": "2026-12-16T12:28:31Z",
    }]

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return str(path)

    manifest_file = write("manifest.json", manifest)
    dimensions = write("dimensions.json", {"documentation": {
        "dimension": "documentation", "verdict": "pass", "severity": "info",
        "summary": "Existing comment covers the flag error.", "findings": [],
        "duplicate_comment_keys": [comment_key],
    }})
    findings_data = {"pr_summary": "This PR documents configuration.", "findings": [],
                     "participant_feedback": [{"comment_key": comment_key, "disposition": "informational",
                                               "summary": "The flag is configurable.",
                                               "reason": "A bot wrote this after the watermark.", "refs": []}]}
    findings_file = write("findings.json", findings_data)
    verdicts = write("verdicts.json", {"verdicts": [], "feedback_verdicts": [{
        "comment_key": comment_key, "status": "confirmed", "refutation_check": "Checked the template.",
        "reason": "The concern is supported, but the comment was written after the watermark.",
    }]})
    publication, ledger, inline = (tmp_path / name for name in ("publication.json", "ledger.json", "inline.json"))
    args = ["review_evidence.py", "--manifest", manifest_file, "--findings", findings_file,
            "--verdicts", verdicts, "--dimension-results", dimensions, "--publication-output", str(publication),
            "--ledger-output", str(ledger), "--inline-comments-output", str(inline)]
    monkeypatch.setattr(sys, "argv", [arg for arg in args if arg not in ("--dimension-results", dimensions)])
    with pytest.raises(SystemExit):
        evidence.main()
    assert "require --dimension-results" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit):
        evidence.main()
    assert "must be tracked as an open comment" in capsys.readouterr().err
    assert not publication.exists()

    findings_data["participant_feedback"][0].update({"disposition": "accepted", "reason": "The concern is valid."})
    write("findings.json", findings_data)
    evidence.main()
    capsys.readouterr()
    entries = json.loads(ledger.read_text())
    assert len(entries) == 1 and entries[0]["status"] == "open"
    assert entries[0]["source_comment_key"] == comment_key
    assert_comment_card(json.loads(publication.read_text())["body"], ident="C1")
    assert json.loads(inline.read_text()) == []

    # A previous review may already have recorded the same comment as
    # informational. Re-review must reconsider it even without an edit.
    prior = [{**entries[0], "status": "informational", "disposition": "informational"}]
    old_ledger = write("old-ledger.json", prior)
    verifications = write("verifications.json", {"verifications": []})
    recheck = write("recheck.json", {"verdicts": []})
    monkeypatch.setattr(sys, "argv", args + ["--ledger", old_ledger, "--verifications", verifications,
                                             "--verification-verdicts", recheck, "--update-count", "0"])
    evidence.main()
    capsys.readouterr()
    rerun = json.loads(ledger.read_text())
    assert len(rerun) == 1 and rerun[0]["id"] == "C1" and rerun[0]["status"] == "open"
    assert_comment_card(json.loads(publication.read_text())["body"], ident="C1")


def test_previously_informational_duplicate_is_reassessed_and_cannot_be_clean(tmp_path):
    manifest = snapshot(tmp_path)
    manifest["review_plan"] = {"passes": [{"name": "documentation"}],
                               "merge": {"dedup_jaccard": 0.4, "dedup_line_range": 5,
                                         "consensus_threshold": 3}}
    comment = {"comment_key": "review-comment:123", "source": "CodeRabbit", "author": "coderabbitai[bot]",
               "author_type": "Bot", "url": "https://github.com/org/rbac/pull/7#discussion_r123",
               "updated_at": "2026-12-16T12:28:31Z"}
    manifest["participant_comments"] = [comment]
    ledger = [{"id": "C1", "status": "informational", "category": "participant_feedback",
               "source_comment_key": comment["comment_key"], "source_comment_updated_at": comment["updated_at"]}]
    keys = {comment["comment_key"]}
    assert evidence.expected_feedback_comments(manifest, ledger) == {}
    assert set(evidence.expected_feedback_comments(manifest, ledger, keys)) == keys
    results = {"documentation": {"dimension": "documentation", "verdict": "pass", "severity": "info",
                                 "summary": "Covered by the existing thread.", "findings": [],
                                 "duplicate_comment_keys": list(keys)}}
    with pytest.raises(evidence.EvidenceError, match="must be tracked as an open comment"):
        evidence.validate_review_coverage(manifest, results, ledger)
    ledger[0]["status"] = "open"
    evidence.validate_review_coverage(manifest, results, ledger)
    ledger[0]["source_comment_updated_at"] = "2026-12-15T12:28:31Z"
    with pytest.raises(evidence.EvidenceError, match="must be tracked as an open comment"):
        evidence.validate_review_coverage(manifest, results, ledger)


def test_missing_duplicate_metadata_cannot_produce_clean_review(tmp_path):
    manifest = snapshot(tmp_path)
    manifest["review_plan"] = {"passes": [{"name": "documentation"}, {"name": "architecture"}],
                               "merge": {"dedup_jaccard": 0.4, "dedup_line_range": 5,
                                         "consensus_threshold": 3}}
    results = {"documentation": {"dimension": "documentation", "verdict": "pass", "severity": "info",
                                 "summary": "Completed.", "findings": []},
               "architecture": {"dimension": "architecture", "verdict": "pass", "severity": "info",
                                "summary": "Completed.", "findings": [], "duplicate_comment_keys": []}}
    with pytest.raises(evidence.EvidenceError, match="review with failed dimensions: documentation"):
        evidence.validate_review_coverage(manifest, results, [])
    with pytest.raises(evidence.EvidenceError, match="review with failed dimensions: documentation"):
        evidence.validate_review_coverage(manifest, results, [{"status": "open"}])


def test_status_review_omits_verification_messages(tmp_path):
    manifest = snapshot(tmp_path)
    verified_at = datetime(2026, 11, 12, 13, 3, 55, tzinfo=timezone.utc)
    line = evidence.verification_status_line(manifest, [101, 102], verified_at)
    body = evidence.render_ledger(manifest, [], [], update_count=1,
                                  summary="This PR updates permissions.", last_verification=line)
    assert body.startswith(
        "## Review 2\n\nThis PR updates permissions.\n\n"
        "### Review comments"
    )
    assert "**Last verification:**" not in body
    assert f"/commit/{'a' * 40}" not in body
    assert "#issuecomment-101" not in body
    assert "#issuecomment-102" not in body
    assert "Affected areas" not in body
    assert "Change risk" not in body
    assert "How to read the icons" in body
    assert "`/review-bot verify`" in body
    assert "/review-bot verify" in body
    with pytest.raises(evidence.EvidenceError, match="unique positive"):
        evidence.verification_status_line(manifest, [101, 101], verified_at)


def test_same_head_rereview_increments_heading_and_retains_finding(tmp_path, monkeypatch, capsys):
    manifest = snapshot(tmp_path)
    impact_path = tmp_path / "impact.json"
    impact_path.write_text(json.dumps(impact.make_impact_report(manifest, PATCH)))
    manifest["impact_path"] = str(impact_path)

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return str(path)

    manifest_file = write("manifest.json", manifest)
    findings_file = write("findings.json", {"findings": [finding()], "participant_feedback": []})
    verdicts_file = write("verdicts.json", {"verdicts": [{
        "finding_id": "F1", "status": "confirmed", "refutation_check": "Checked for fallback",
        "reason": "No fallback exists",
    }], "feedback_verdicts": []})
    first_body, first_ledger = tmp_path / "first-publication.json", tmp_path / "first-ledger.json"
    common = ["review_evidence.py", "--manifest", manifest_file, "--findings", findings_file,
              "--verdicts", verdicts_file]
    monkeypatch.setattr(sys, "argv", common + ["--publication-output", str(first_body), "--ledger-output", str(first_ledger)])
    evidence.main()
    assert json.loads(capsys.readouterr().out)["update_count"] == 0
    assert json.loads(first_body.read_text())["body"].startswith("## Review 1\n")

    findings_file = write("new-findings.json", {"findings": [], "participant_feedback": []})
    verdicts_file = write("new-verdicts.json", {"verdicts": [], "feedback_verdicts": []})
    verifications = write("verifications.json", {"verifications": [{
        "finding_id": "F1", "status": "still_open", "explanation": "The alias is still missing",
    }]})
    recheck_verdicts = write("recheck-verdicts.json", {"verdicts": []})
    second_body, second_ledger = tmp_path / "second-publication.json", tmp_path / "second-ledger.json"
    monkeypatch.setattr(sys, "argv", ["review_evidence.py", "--manifest", manifest_file,
                                      "--findings", findings_file, "--verdicts", verdicts_file,
                                      "--publication-output", str(second_body), "--ledger", str(first_ledger),
                                      "--ledger-output", str(second_ledger), "--verifications", verifications,
                                      "--verification-verdicts", recheck_verdicts, "--update-count", "0"])
    evidence.main()
    assert json.loads(capsys.readouterr().out)["update_count"] == 1
    second_text = json.loads(second_body.read_text())["body"]
    assert second_text.startswith("## Review 2\n")
    assert_comment_card(second_text, dimension="not recorded in prior review")
    assert "The alias is still missing" in second_text
    assert json.loads(second_ledger.read_text())[0]["id"] == "F1"


def test_custom_format_uses_confirmed_findings_and_preserves_skill_layout(tmp_path, monkeypatch, capsys):
    manifest = snapshot(tmp_path)
    impact_path = tmp_path / "impact.json"
    impact_path.write_text(json.dumps(impact.make_impact_report(manifest, PATCH)))
    guide = tmp_path / "SKILL.md"
    guide.write_text("Use the KISS Review heading and identify simplifications.")
    manifest.update({"impact_path": str(impact_path), "format": "custom", "format_skills": ["goose-kiss-review"],
                     "review_plan": {"passes": [{"name": "goose-kiss-review", "guide_path": str(guide)},
                                                  {"name": "correctness", "guide_path": str(guide)}],
                                     "merge": {"dedup_jaccard": 0.4, "dedup_line_range": 5,
                                               "consensus_threshold": 3}}})
    report = impact.make_impact_report(manifest, PATCH)
    with pytest.raises(evidence.EvidenceError, match="source_dimensions"):
        evidence.validate_findings({"findings": [finding()]}, manifest, report)
    with pytest.raises(evidence.EvidenceError, match="source_dimensions"):
        evidence.validate_findings({"findings": [{**finding(), "source_dimensions": ["unknown"]}]}, manifest, report)

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return str(path)

    manifest_file = write("manifest.json", manifest)
    findings_file = write("findings.json", {"findings": [{**finding("F1"), "source_dimensions": ["goose-kiss-review"]},
                                                        {**finding("F2"), "source_dimensions": ["goose-kiss-review"]}],
                                      "participant_feedback": []})
    verdicts_file = write("verdicts.json", {"verdicts": [
        {"finding_id": "F1", "status": "confirmed", "refutation_check": "Checked fallback", "reason": "Missing"},
        {"finding_id": "F2", "status": "refuted", "refutation_check": "Checked caller", "reason": "Safe"},
    ], "feedback_verdicts": []})
    body, ledger, inline, prepared = (tmp_path / name for name in ("publication.json", "ledger.json",
                                                                    "inline.json", "prepared.json"))
    results = write("skill-results.json", {"results": [{"dimension": "goose-kiss-review", "verdict": "pass",
                      "severity": "info", "findings": [], "summary": "No simplifications found."}]})
    dimensions = write("dimensions.json", {name: {"dimension": name, "verdict": "pass", "severity": "info",
                        "findings": [], "duplicate_comment_keys": [], "summary": "Completed"}
                       for name in ("goose-kiss-review", "correctness")})
    common = ["review_evidence.py", "--manifest", manifest_file, "--findings", findings_file,
              "--verdicts", verdicts_file, "--publication-output", str(body), "--ledger-output", str(ledger),
              "--inline-comments-output", str(inline), "--dimension-results", dimensions, "--skill-results", results]
    monkeypatch.setattr(sys, "argv", common[:-2] + ["--prepare-custom", str(prepared)])
    with pytest.raises(SystemExit):
        evidence.main()
    assert "requires --skill-results" in capsys.readouterr().err
    assert not prepared.exists()
    monkeypatch.setattr(sys, "argv", common + ["--prepare-custom", str(prepared)])
    evidence.main()
    capsys.readouterr()
    accepted = json.loads(prepared.read_text())
    assert [item["id"] for item in accepted["findings"]] == ["F1"]
    assert accepted["format_skills"] == [{"name": "goose-kiss-review", "guide_path": str(guide)}]
    assert accepted["skill_results"][0]["verdict"] == "pass"
    assert not body.exists()

    custom_comment = ("🟠 [F1] Old permission disappears\n\n**Severity:** blocking\n\n"
        "**Dimension:** goose-kiss-review\n\n**Location:** `api/permissions.py:1`\n\n"
        "**Trigger:** HBI sends inventory.read_hosts\n\n**Scenario:**\n"
        "1. HBI sends inventory.read_hosts\n2. RBAC checks the renamed permission\n\n"
        "**Expected result:** The existing inventory permission remains accepted.\n\n"
        "**Actual result:** The renamed permission check rejects the request.\n\n"
        "**Impact:** The RBAC check rejects HBI requests\n\n**Evidence:** HBI still sends the old permission [R1]\n\n"
        "**Suggested fix:** Retain an alias")
    custom = {"inline_comments": [{"finding_id": "F1", "skill": "goose-kiss-review", "text": custom_comment}]}
    missing_dimension = {"inline_comments": [{"finding_id": "F1", "skill": "goose-kiss-review",
        "text": custom_comment.replace("**Dimension:** goose-kiss-review", "Dimension: goose-kiss-review")}]}
    with pytest.raises(evidence.EvidenceError, match="state its dimension"):
        evidence.render_custom(manifest, accepted["ledger"], accepted["findings"], 0, missing_dimension)
    formatted = write("custom.json", custom)
    rejected_verdict = write("rejected-format.json", {"status": "refuted", "refutation_check": "Checked claims",
                                                       "reason": "Introduces an unsupported statement"})
    monkeypatch.setattr(sys, "argv", common + ["--custom-format", formatted, "--custom-verdict", rejected_verdict])
    with pytest.raises(SystemExit):
        evidence.main()
    capsys.readouterr()
    assert not body.exists()
    verdict = write("custom-verdict.json", {"status": "confirmed", "refutation_check": "Checked against findings",
        "reason": "The wording matches the confirmed finding", "skills": [{"name": "goose-kiss-review",
        "status": "confirmed", "refutation_check": "Compared the pinned guide and recorded KISS pass",
        "reason": "The inline layout follows the skill guide"}]})
    monkeypatch.setattr(sys, "argv", common + ["--custom-format", formatted, "--custom-verdict", verdict])
    evidence.main()
    capsys.readouterr()
    rendered = json.loads(body.read_text())["body"]
    assert rendered.startswith("## Review 1")
    assert_comment_card(rendered, dimension="goose-kiss-review")
    assert "**Location:**" not in rendered
    posted = json.loads(inline.read_text())
    assert len(posted) == 1

    _, posted = evidence.render_custom(manifest, accepted["ledger"], accepted["findings"], 0, custom)
    assert posted[0]["line"] == 1
    assert posted[0]["body"].startswith("🟠 [F1] Old permission disappears")
    assert "dev-review-bot:fabric-access-finding:F1" in posted[0]["body"]
    custom["inline_comments"][0]["text"] = "🟠 [F1] Keep the alias."
    with pytest.raises(evidence.EvidenceError, match="state its dimension"):
        evidence.render_custom(manifest, accepted["ledger"], accepted["findings"], 0, custom)

    custom["inline_comments"][0]["text"] = custom_comment
    custom["inline_comments"].append({"finding_id": "F2", "skill": "goose-kiss-review", "text": "[F2] Refuted"})
    with pytest.raises(evidence.EvidenceError, match="identify each selected-skill finding"):
        evidence.render_custom(manifest, accepted["ledger"], accepted["findings"], 0, custom)


def test_custom_rereview_keeps_ledger_ids_and_skill_heading(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])
    manifest["format_skills"] = ["goose-kiss-review"]
    custom = {"inline_comments": []}
    body, comments = evidence.render_custom(manifest, ledger, [], 1, custom)
    assert body.startswith("## Review 2")
    assert_comment_card(body, dimension="not recorded in prior review")
    assert comments == []


def test_custom_format_requires_each_skill_result_and_independent_format_check(tmp_path):
    guide = tmp_path / "skill.md"
    guide.write_text("Use this skill's headings and verdict.")
    manifest = {"format_skills": ["first", "second"], "review_plan": {"passes": [
        {"name": "first", "guide_path": str(guide)}, {"name": "second", "guide_path": str(guide)}]}}
    result = lambda name: {"dimension": name, "verdict": "pass", "severity": "info",
                           "findings": [], "summary": "No findings."}
    with pytest.raises(evidence.EvidenceError, match="completed result"):
        evidence.custom_skill_results(manifest, {"results": [result("first")]})
    with pytest.raises(evidence.EvidenceError, match="match the formatting skills"):
        evidence.custom_skill_results(manifest, {"results": [result("first"), result("other")]})
    guides, results = evidence.custom_skill_results(manifest, {"results": [result("second"), result("first")]})
    assert [item["name"] for item in guides] == ["first", "second"]
    assert [item["dimension"] for item in results] == ["first", "second"]
    verdict = {"status": "confirmed", "refutation_check": "Checked", "reason": "Matches", "skills": [
        {"name": "first", "status": "confirmed", "refutation_check": "Checked first guide", "reason": "Matches"}]}
    with pytest.raises(evidence.EvidenceError, match="independently confirmed"):
        evidence.validate_format_verdict(verdict, guides)
    verdict["skills"].append({"name": "second", "status": "refuted", "refutation_check": "Checked second guide",
                              "reason": "Wrong heading"})
    with pytest.raises(evidence.EvidenceError, match="independently confirmed"):
        evidence.validate_format_verdict(verdict, guides)
    verdict["skills"][1]["status"] = "confirmed"
    evidence.validate_format_verdict(verdict, guides)


def test_custom_summary_remains_compact_for_carried_findings(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])
    ledger[0]["source_dimensions"] = ["correctness"]
    manifest["format_skills"] = ["first", "second"]
    custom = {"inline_comments": []}
    body, comments = evidence.render_custom(manifest, ledger, [], 0, custom)
    assert body.startswith("## Review 1")
    assert_comment_card(body, dimension="correctness")
    assert comments == []


def test_addressed_verification_with_confirmed_verdict_closes_entry(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])

    fix_ref = {"repo": "org/rbac", "sha": "a" * 40, "file": "api/permissions.py", "line": 1}
    verifications = evidence.validate_verifications(
        {"verifications": [{"finding_id": "F1", "status": "addressed",
                             "explanation": "Alias added", "refs": [fix_ref]}]},
        ledger, manifest,
    )
    resolved = evidence.confirm_verifications(verifications, {"verdicts": [{
        "finding_id": "F1", "status": "confirmed",
        "refutation_check": "Checked the alias covers the old permission name", "reason": "Alias is present",
    }]})
    updated = evidence.apply_ledger_updates(ledger, [], resolved, "d" * 40)
    assert updated[0]["status"] == "addressed"
    assert updated[0]["status_evidence"]["explanation"] == "Alias added"

    body = evidence.render_ledger(manifest, updated, [], update_count=2)
    assert body.startswith("## Review 3\n")
    assert_comment_card(body, status="Addressed", dimension="not recorded in prior review")
    assert "Alias added" in body
    assert "Verified code" in body


def test_addressed_verification_requires_pinned_ref(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])
    with pytest.raises(evidence.EvidenceError, match="pinned ref"):
        evidence.validate_verifications(
            {"verifications": [{"finding_id": "F1", "status": "addressed", "explanation": "Alias added"}]},
            ledger, manifest,
        )


def test_refuted_addressed_claim_stays_open(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])

    fix_ref = {"repo": "org/rbac", "sha": "a" * 40, "file": "api/permissions.py", "line": 1}
    verifications = evidence.validate_verifications(
        {"verifications": [{"finding_id": "F1", "status": "addressed",
                             "explanation": "Alias added", "refs": [fix_ref]}]},
        ledger, manifest,
    )
    resolved = evidence.confirm_verifications(verifications, {"verdicts": [{
        "finding_id": "F1", "status": "refuted",
        "refutation_check": "Checked the alias", "reason": "The alias only covers a different permission",
    }]})
    updated = evidence.apply_ledger_updates(ledger, [], resolved, "d" * 40)
    assert updated[0]["status"] == "open"
    assert "not confirmed" in updated[0]["status_note"]

    body = evidence.render_ledger(manifest, updated, [], update_count=2)
    assert_comment_card(body, dimension="not recorded in prior review")
    assert "Claimed fix not confirmed" in body


def test_still_open_verification_needs_no_verdict(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])

    verifications = evidence.validate_verifications(
        {"verifications": [{"finding_id": "F1", "status": "still_open",
                             "explanation": "No change detected in this region"}]},
        ledger, manifest,
    )
    resolved = evidence.confirm_verifications(verifications, {"verdicts": []})
    updated = evidence.apply_ledger_updates(ledger, [], resolved, "d" * 40)
    assert updated[0]["status"] == "open"
    assert updated[0]["status_note"] == "No change detected in this region"


def test_verification_must_cover_every_open_entry(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])
    with pytest.raises(evidence.EvidenceError, match="Every open finding needs"):
        evidence.validate_verifications({"verifications": []}, ledger, manifest)


def test_verification_rejects_unknown_finding_id(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])
    with pytest.raises(evidence.EvidenceError, match="is not open"):
        evidence.validate_verifications(
            {"verifications": [{"finding_id": "F99", "status": "still_open", "explanation": "n/a"}]},
            ledger, manifest,
        )


def test_human_decision_binds_inline_finding_without_review_context(tmp_path):
    manifest = snapshot(tmp_path)
    manifest["participant_comments"] = [{
        "comment_key": "review-comment:802",
        "author": "reviewer",
        "author_type": "User",
        "in_reply_to_id": 801,
        "parent_finding_id": "F1",
        "updated_at": "2026-12-07T12:00:00Z",
    }]
    ledger = [{"id": "F1", "status": "open"}]

    feedback = evidence.validate_participant_feedback({"participant_feedback": [{
        "comment_key": "review-comment:802",
        "disposition": "rejected",
        "summary": "The endpoint must preserve compatibility.",
        "reason": "The finding conflicts with the documented compatibility contract.",
        "human_decision": "rejected",
    }]}, manifest, ledger)

    assert feedback[0]["decision_target"] == {"finding_id": "F1"}


def test_addressed_entries_are_not_re_verified(tmp_path):
    manifest = snapshot(tmp_path)
    report = impact.make_impact_report(manifest, PATCH)
    ledger = evidence.apply_ledger_updates([], accept_one(manifest, report), [], manifest["pr"]["head_sha"])
    ledger[0]["status"] = "addressed"
    ledger[0]["status_evidence"] = {"explanation": "Fixed already", "refs": []}
    verifications = evidence.validate_verifications({"verifications": []}, ledger, manifest)
    assert verifications == []
