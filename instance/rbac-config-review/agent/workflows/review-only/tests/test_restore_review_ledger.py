"""Run the restoration CLI with the real codec and mocked remote reads."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publication_artifacts import ArtifactError, digest, validate_bundle  # noqa: E402
from review_ledger import public_ledger  # noqa: E402
import persist_pending_publication as pending_publication  # noqa: E402
import restore_review_ledger as restore  # noqa: E402
import task_document_state as task_state  # noqa: E402


REPO = "org/rbac"
PR = 7
REVIEW = 18
TASK = f"review-only:github:{REPO}#{PR}"
HEAD, BASE, OLD = "a" * 40, "b" * 40, "c" * 40
PR_ENDPOINT = f"repos/{REPO}/pulls/{PR}"
REVIEW_ENDPOINT = f"{PR_ENDPOINT}/reviews/{REVIEW}"
FINDINGS = [{"id": "F1", "status": "addressed", "severity": "nit", "source_dimensions": []}]


def risk_assessment(head=HEAD, base=BASE):
    return {
        "risk": "low",
        "explanation": "The change affects one permission default.",
        "evidence_files": ["api.py"],
        "head_sha": head,
        "base_sha": base,
    }


def body(head=HEAD, base=BASE, count=2):
    return (
        f"## Review {count + 1}\n\nAdjust defaults.\n\n"
        "Change risk: Low\n\n"
        f"<!-- dev-review-bot:fabric-access-review:{head}:{base} -->"
    )


def review_state():
    return {
        "schema_version": 1,
        "task_key": TASK,
        "repo": REPO,
        "pr": PR,
        "head_sha": HEAD,
        "base_sha": BASE,
        "update_count": 2,
        "findings": FINDINGS,
        "risk_assessment": {**risk_assessment(), "stale": False},
    }


def artifact_bundle():
    artifacts = {
        "ledger": FINDINGS,
        "inline_comments": [],
        "context_question_comments": None,
        "context_response_comments": None,
        "risk_assessment": risk_assessment(),
        "comment_links": None,
    }
    return {
        "version": 1,
        "sha256": {name: digest(value) for name, value in artifacts.items()},
        "artifacts": artifacts,
    }


def participant_feedback(ident, status, disposition, comment_id):
    return {
        "id": ident,
        "status": status,
        "severity": "not recorded",
        "source_dimensions": [],
        "category": "participant_feedback",
        "source": "issue comment",
        "source_author": "reviewer",
        "source_comment_key": f"issue:{comment_id}",
        "source_comment_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-{comment_id}",
        "source_comment_updated_at": "2026-12-08T13:00:00Z",
        "claim": "Keep this review suggestion in the participant-feedback ledger.",
        "disposition": disposition,
    }


@pytest.fixture
def runner(monkeypatch, tmp_path):
    review = {"state": "COMMENTED", "user": {"login": "review-bot"}, "body": body(OLD, OLD)}
    live = {"state": "open", "head": {"sha": HEAD}, "base": {"sha": BASE}}
    responses = {PR_ENDPOINT: live, REVIEW_ENDPOINT: review, f"{REVIEW_ENDPOINT}/comments": [[]]}
    commands = []

    def gh(command, **_kwargs):
        commands.append(command)
        assert command[:2] == ["gh", "api"]
        assert command[3:] == (["--paginate", "--slurp"] if command[2].endswith("/comments") else [])
        return subprocess.CompletedProcess(command, 0, json.dumps(responses[command[2]]), "")

    publication = {"body": body()}
    pending = {
        "repo": REPO, "pr": PR, "head_sha": HEAD, "base_sha": BASE, "operation": "review",
        "publication_body": publication["body"], "publication_json": publication,
        "publication_sha256": digest(publication), "publication_artifacts": artifact_bundle(),
        "update_count": 2,
    }
    task = {"external_key": TASK, "source_type": "github", "instance_id": "review-instance",
            "status": "in_progress", "metadata": {"review_id": REVIEW, "pending_publication": pending}}
    document = {
        "id": 91, "revision": 1, "name": "review-ledger-v1", "external_key": TASK,
        "source_type": "github", "data": review_state(),
    }
    memory_calls = []

    def memory_call(tool, arguments):
        memory_calls.append((tool, arguments))
        if tool == "task_get":
            return task
        if tool == "task_document_list":
            if task.get("unavailable_documents"):
                raise task_state.TaskDocumentError("Bot Memory could not list review task documents")
            return [] if task.get("missing_document") else [{"name": "review-ledger-v1"}]
        if tool == "task_document_get":
            return document
        if tool == "task_document_update":
            assert arguments["expected_id"] == document["id"]
            assert arguments["expected_revision"] == document["revision"]
            document.update(data=arguments["data"], revision=document["revision"] + 1)
            return document
        if tool == "task_update":
            task["metadata"].update(arguments["metadata"])
            return task
        raise AssertionError(tool)

    cleanup = Mock()
    monkeypatch.setattr(restore, "resolve_memory_tools", lambda: (memory_call, cleanup))
    monkeypatch.setattr(task_state, "resolve_memory_tools", lambda: (memory_call, cleanup))
    monkeypatch.setattr(pending_publication, "resolve_memory_tools", lambda: (memory_call, cleanup))
    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setenv("GH_USER_NAME", "Review-Bot")
    monkeypatch.setenv("BOT_INSTANCE_ID", "review-instance")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["restore_review_ledger.py", "--repo", REPO, "--pr", str(PR),
                                     "--head-sha", HEAD, "--base-sha", BASE, "--review-id", str(REVIEW),
                                     "--task-key", TASK])
    return task, document, responses, commands, memory_calls, cleanup


def test_restores_tracked_historical_ledger_read_only(runner, capsys):
    _, _, _, commands, memory_calls, cleanup = runner
    restore.main()
    output = json.loads(capsys.readouterr().out)
    assert output["source"] == "review"
    assert output["update_count"] == 2
    assert output["pr_summary"] == "Adjust defaults."
    path = Path(output["ledger_path"])
    assert path.is_absolute() and path.parent.name == "restored-ledgers"
    assert json.loads(path.read_text()) == FINDINGS
    assert json.loads(Path(output["risk_assessment_path"]).read_text()) == {
        **risk_assessment(), "stale": False,
    }
    assert [command[2] for command in commands] == [PR_ENDPOINT, REVIEW_ENDPOINT, PR_ENDPOINT]
    assert [tool for tool, _ in memory_calls] == [
        "task_get", "task_document_list", "task_document_get", "task_get",
    ]
    assert cleanup.call_count == 2


def test_restores_informational_and_superseded_C_comments(runner, capsys):
    _, document, _, _, _, _ = runner
    c1 = participant_feedback("C1", "informational", "informational", 101)
    c2 = participant_feedback("C2", "superseded", "follow-up", 102)
    document["data"]["findings"] = [*FINDINGS, c1, c2]

    restore.main()

    output = json.loads(capsys.readouterr().out)
    ledger = json.loads(Path(output["ledger_path"]).read_text())
    assert ledger[-2:] == [c1, c2]


def test_non_actionable_C_statuses_remain_invalid_for_F_findings():
    state = review_state()
    state["findings"] = [{
        "id": "F1", "status": "informational", "severity": "low", "source_dimensions": [],
    }]

    with pytest.raises(ValueError, match="invalid for a code finding"):
        task_state.validate_state(state, TASK, REPO, PR)


def working_finding():
    ref = {
        "id": "R1", "repo": REPO, "sha": HEAD, "file": "api.py", "line": 1,
        "url": f"https://github.com/{REPO}/blob/{HEAD}/api.py#L1",
        "text": "Source line for local verification",
    }
    return {
        "id": "F1", "status": "open", "severity": "nit", "source_dimensions": ["documentation"],
        "location": {"repo": REPO, "sha": HEAD, "file": "api.py", "line": 1,
                     "side": "added", "text": ref["text"]},
        "claim": "The default is undocumented.", "trigger": "A caller uses the default.",
        "impact": "Callers may rely on another value.", "suggested_fix": "Document the default.",
        "scenario": ["Read the API docs.", "Call the API without specifying the option."],
        "refs": [ref], "evidence": {"explanation": "The default is declared here [R1].", "refs": [ref]},
    }


def test_schema_error_shows_path_and_allowed_fields_without_echoing_input():
    state = review_state()
    finding = working_finding()
    finding["evidence"]["refs"][0]["privateField"] = "private value"
    state["findings"] = [finding]

    with pytest.raises(task_state.TaskDocumentError) as exc:
        task_state.validate_state(state, TASK, REPO, PR)

    message = str(exc.value)
    assert "$.findings[0].evidence.refs[0] (additionalProperties)" in message
    assert "Allowed fields are file, id, line, repo, sha, url." in message
    assert "privateField" not in message and "private value" not in message
    assert finding["evidence"]["refs"][0]["text"] not in message


def test_persist_first_review_and_refresh_with_canonical_ledger(tmp_path, monkeypatch):
    task = {"external_key": TASK, "source_type": "github", "instance_id": "review-instance",
            "status": "in_progress", "metadata": {}}
    document = {}

    def memory_call(tool, arguments):
        if tool == "task_get":
            return task
        if tool == "task_document_list":
            return [{"name": document["name"]}] if document else []
        if tool == "task_document_create":
            assert not document
            document.update(id=91, revision=1, **arguments)
            return document
        if tool == "task_document_get":
            return document
        if tool == "task_update":
            task["metadata"].update(arguments["metadata"])
            return task
        raise AssertionError(tool)

    monkeypatch.setenv("BOT_INSTANCE_ID", "review-instance")
    for module in (task_state, pending_publication):
        monkeypatch.setattr(module, "resolve_memory_tools", lambda: (memory_call, Mock()))

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return path

    finding = working_finding()
    ledger_file = write("ledger.json", [finding])
    publication = write("publication.json", {
        "body": body(count=0) + "\n[Finding F1](review-comment:F1)",
    })
    state = {
        "repo": REPO, "pr": PR, "head_sha": HEAD, "base_sha": BASE,
        "operation": "review", "update_count": 0,
        "ledger_path": str(ledger_file),
        "publication_json_path": str(publication),
        "inline_comments_path": str(write("inline-comments.json", [])),
        "risk_assessment_path": str(write("risk-assessment.json", risk_assessment())),
    }
    state_file = write("pending-state.json", state)

    result = pending_publication.persist(TASK, publication, state_file)

    assert result["task_document_revision"] == 1
    saved_finding = document["data"]["findings"][0]
    saved_ref = saved_finding["evidence"]["refs"][0]
    assert saved_ref == {k: v for k, v in finding["refs"][0].items() if k != "text"}
    assert saved_finding["refs"] == [saved_ref]
    assert saved_finding["location"] == {
        "repo": REPO, "file": "api.py", "line": 1, "side": "added",
    }
    assert json.loads(ledger_file.read_text()) == [finding]
    bundle = task["metadata"]["pending_publication"]["publication_artifacts"]["artifacts"]
    assert bundle["ledger"] == document["data"]["findings"]
    assert bundle["risk_assessment"] == risk_assessment()
    assert document["data"]["risk_assessment"] == {**risk_assessment(), "stale": False}

    link = f"https://github.com/{REPO}/pull/{PR}#discussion_r1"
    links_file = write("comment-links.json", {"F1": link})
    state["comment_links_path"] = str(links_file)
    write("pending-state.json", state)
    refreshed = pending_publication.persist(TASK, publication, state_file, links_file)

    assert refreshed["task_document_revision"] == 1
    assert f"[Finding F1]({link})" in task["metadata"]["pending_publication"]["publication_body"]


def test_restores_validated_body_for_pending_retry(runner, capsys):
    _, _, responses, commands, _, _ = runner
    responses[REVIEW_ENDPOINT].update(state="PENDING", body="", commit_id=HEAD)
    sys.argv.append("--pending")
    restore.main()
    output = json.loads(capsys.readouterr().out)
    assert output["source"] == "pending"
    assert json.loads(Path(output["ledger_path"]).read_text()) == FINDINGS
    artifacts = output["publication_artifacts"]
    assert json.loads(Path(artifacts["publication"]).read_text())["body"] == body()
    assert json.loads(Path(artifacts["inline_comments"]).read_text()) == []
    assert json.loads(Path(artifacts["risk_assessment"]).read_text()) == risk_assessment()
    assert Path(output["pending_state_path"]).is_file()
    assert f"{REVIEW_ENDPOINT}/comments" in [command[2] for command in commands]


def test_verification_persists_and_restores_raw_prior_risk(runner, tmp_path):
    task, document, _, _, _, _ = runner
    prior_risk = risk_assessment(head=OLD)
    original_finding = working_finding()
    document["data"].update(
        head_sha=OLD, findings=public_ledger([original_finding]),
        risk_assessment={**prior_risk, "stale": False},
    )
    task["metadata"].update(
        pending_publication=None,
        active_head_sha=HEAD,
        active_base_sha=BASE,
        pending_verification={"command_ids": [23]},
    )

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return path

    restored = restore.restore(REPO, PR, HEAD, BASE, REVIEW, TASK)
    risk_path = tmp_path / "risk-assessment.json"
    shutil.copyfile(restored["risk_assessment_path"], risk_path)
    assert json.loads(risk_path.read_text()) == {**prior_risk, "stale": False}
    publication = write("publication.json", {"body": body()})
    verified_finding = {**original_finding, "status": "addressed"}
    state_file = write("pending-state.json", {
        "repo": REPO, "pr": PR, "head_sha": HEAD, "base_sha": BASE,
        "operation": "verify", "update_count": 2, "verification_command_ids": [23],
        "publication_json_path": str(publication),
        "ledger_path": str(write("ledger.json", [verified_finding])),
        "inline_comments_path": str(write("inline-comments.json", [])),
        "risk_assessment_path": str(risk_path),
    })
    result = pending_publication.persist(TASK, publication, state_file)
    assert result["task_document_revision"] == 2
    assert document["data"]["update_count"] == 2
    assert document["data"]["findings"][0]["status"] == "addressed"
    assert document["data"]["risk_assessment"] == {**prior_risk, "stale": True}
    assert task["metadata"].get("publication_blocker") is None

    restored = restore.restore(REPO, PR, HEAD, BASE, REVIEW, TASK, use_pending=True)
    assert restored["source"] == "pending"
    assert json.loads(Path(restored["risk_assessment_path"]).read_text()) == document["data"]["risk_assessment"]
    assert json.loads(Path(restored["ledger_path"]).read_text()) == document["data"]["findings"]


def test_full_review_bundle_rejects_stale_risk():
    bundle = artifact_bundle()
    risk = {**risk_assessment(head=OLD), "stale": True}
    bundle["artifacts"]["risk_assessment"] = risk
    bundle["sha256"]["risk_assessment"] = digest(risk)
    with pytest.raises(ArtifactError, match="Full review risk assessment must match"):
        validate_bundle(bundle, REPO, PR, HEAD, BASE)


@pytest.mark.parametrize(("operation", "fault", "error"), [
    ("review", "count", "cannot skip a review cycle"),
    ("verify", "count", "keep the current review update_count"),
    ("verify", "new_finding", "cannot add new code findings"),
    ("verify", "risk", "preserve the prior risk assessment"),
    ("verify", "missing", "requires an existing review task document"),
    ("verify", "path", "must be inside the cycle directory"),
    ("verify", "size", "exceeds the recovery size limit"),
    ("verify", "missing_publication", "Could not read prepared publication JSON: FileNotFoundError: No such file"),
    ("verify", "publication_json", "Could not read prepared publication JSON: JSONDecodeError: Expecting property name"),
    ("verify", "pending_json", "Could not read pending publication state JSON: JSONDecodeError: Expecting property name"),
    ("verify", "bad_count", "needs a non-negative update_count"),
    ("verify", "bad_operation", "operation must be review or verify"),
    ("verify", "repo_mismatch", "Task key does not match the pending publication repository and PR"),
    ("verify", "pr_mismatch", "Task key does not match the pending publication repository and PR"),
    ("verify", "task_key_mismatch", "Task key does not match the pending publication repository and PR"),
    ("verify", "mismatched_scope", "does not match the dispatched revision and operation"),
    ("verify", "base_mismatch", "does not match the dispatched revision and operation"),
    ("verify", "pending_not_object", "Pending publication state must be a JSON object"),
    ("verify", "links_json", "Could not read finding comment links JSON: JSONDecodeError: Expecting property name"),
    ("verify", "links_shape", "Finding comment links must map finding IDs to GitHub URLs"),
    ("verify", "transient", "could not list review task documents"),
])
def test_publication_validation_records_blocker(runner, tmp_path, monkeypatch, capsys, operation, fault, error):
    task, document, _, _, calls, _ = runner
    task["metadata"].update(
        pending_publication=None, active_head_sha=HEAD, active_base_sha=BASE,
        pending_verification={"command_ids": [23]},
    )
    count = document["data"]["update_count"]
    if fault == "count":
        count += 1 if operation == "verify" else 2
    risk = risk_assessment()
    if fault == "risk":
        risk["risk"] = "high"
    if fault == "missing":
        task["missing_document"] = True
    if fault == "transient":
        task["unavailable_documents"] = True
    findings = [*FINDINGS, {**FINDINGS[0], "id": "F2"}] if fault == "new_finding" else FINDINGS
    cycle = tmp_path / "cycle"
    cycle.mkdir()

    def write(name, value):
        path = cycle / name
        path.write_text(json.dumps(value))
        return path

    publication = write("publication.json", {"body": body(count=count)})
    if fault == "missing_publication":
        publication.unlink()
    if fault == "publication_json":
        publication.write_text("{")
    if fault == "path":
        publication = publication.rename(tmp_path / publication.name)
    if fault == "size":
        monkeypatch.setattr(pending_publication, "MAX_ARTIFACT_BYTES", 1)
    state_file = write("pending-state.json", {
        "repo": "org/other" if fault == "repo_mismatch" else REPO,
        "pr": PR + 1 if fault == "pr_mismatch" else PR,
        "operation": [] if fault == "bad_operation" else operation,
        "head_sha": OLD if fault == "mismatched_scope" else HEAD,
        "base_sha": OLD if fault == "base_mismatch" else BASE,
        "update_count": -1 if fault == "bad_count" else count,
        "publication_json_path": str(publication),
        "ledger_path": str(write("ledger.json", findings)),
        "inline_comments_path": str(write("inline-comments.json", [])),
        "risk_assessment_path": str(write("risk-assessment.json", risk)),
    })
    if fault == "pending_json":
        state_file.write_text("{")
    elif fault == "pending_not_object":
        state_file.write_text("[]")
    if fault == "task_key_mismatch":
        task["external_key"] = "review-only:github:org/other#8"
    argv = [
        "persist_pending_publication.py", "--task-key", task["external_key"], "--publication", str(publication),
        "--pending-state", str(state_file), "--head-sha", HEAD, "--base-sha", BASE,
        "--operation", operation,
    ]
    if fault in {"links_json", "links_shape"}:
        links = write("comment-links.json", {"F1": 123})
        if fault == "links_json":
            links.write_text("{")
        argv.extend(["--comment-links", str(links)])
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        pending_publication.main()
    assert exc.value.code == 1
    stderr = capsys.readouterr().err
    assert error in stderr
    if fault == "missing_publication":
        assert publication.name not in stderr
    assert task["metadata"]["pending_publication"] is None
    if fault == "transient":
        assert "publication_blocker" not in task["metadata"]
        assert "Use a new /review-bot re-review request" not in stderr
    else:
        assert "Use a new /review-bot re-review request" in stderr
        blocker = task["metadata"]["publication_blocker"]
        assert blocker["failed_at"]
        assert {key: val for key, val in blocker.items() if key != "failed_at"} == {
            "head_sha": HEAD, "base_sha": BASE, "operation": operation, "reason": "validation",
        }
    assert "task_document_update" not in [tool for tool, _ in calls]
    assert document["revision"] == 1


@pytest.mark.parametrize(("mode", "reason"), [
    ("legacy", "the task is no longer working on this revision"),
    ("dispatched", "the task is no longer working on this revision"),
    ("inactive-verification", "the task no longer has an active verification"),
])
def test_publication_failure_reports_why_no_blocker_was_recorded(
    runner, tmp_path, monkeypatch, capsys, mode, reason,
):
    task, _, _, _, _, _ = runner
    task["metadata"].update(
        pending_publication=None, active_base_sha=BASE,
        active_head_sha=HEAD if mode == "inactive-verification" else OLD,
    )
    state_file = tmp_path / "pending-state.json"
    state_file.write_text("{" if mode != "legacy" else json.dumps({
        "repo": REPO, "pr": PR, "operation": "verify", "head_sha": HEAD, "base_sha": BASE,
        "publication_json_path": "wrong.json",
    }))
    argv = [
        "persist_pending_publication.py", "--task-key", TASK, "--publication", "publication.json",
        "--pending-state", str(state_file),
    ]
    if mode != "legacy":
        argv.extend(["--head-sha", HEAD, "--base-sha", BASE, "--operation", "verify"])
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as failure:
        pending_publication.main()
    assert failure.value.code == 1
    assert f"Publication blocker was not recorded: {reason}." in capsys.readouterr().err.splitlines()
    assert "publication_blocker" not in task["metadata"]


@pytest.mark.parametrize("second_attempt", [
    "different-finding", "successful-save", "head_sha", "base_sha", "document_revision",
])
def test_terminal_edit_retry_limit(runner, tmp_path, monkeypatch, capsys, second_attempt):
    task, document, _, _, calls, _ = runner
    task["metadata"].update(
        pending_publication=None, active_head_sha=HEAD, active_base_sha=BASE,
        pending_verification={"command_ids": [23]},
    )
    terminal = [FINDINGS[0], {**FINDINGS[0], "id": "F2"}]
    document["data"]["findings"] = terminal

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return path

    ledger = write("ledger.json", [working_finding(), terminal[1]])
    state = {
        "repo": REPO, "pr": PR, "operation": "verify", "head_sha": HEAD, "base_sha": BASE,
        "update_count": 2, "ledger_path": str(ledger),
        "publication_json_path": str(write("publication.json", {"body": body()})),
        "inline_comments_path": str(write("inline-comments.json", [])),
        "risk_assessment_path": str(write("risk-assessment.json", risk_assessment())),
    }
    state_file = write("pending-state.json", state)
    monkeypatch.setattr(sys, "argv", [
        "persist_pending_publication.py", "--task-key", TASK,
        "--publication", state["publication_json_path"], "--pending-state", str(state_file),
    ])
    counter = pending_publication.TERMINAL_EDIT_KEY
    with pytest.raises(SystemExit) as failure:
        pending_publication.main()
    assert failure.value.code == 1
    stderr = capsys.readouterr().err
    assert "Terminal finding F1 changed unexpectedly" in stderr
    assert "terminal finding edit 1/2" in stderr
    assert task["metadata"][counter]["attempts"] == 1
    assert task["metadata"].get("publication_blocker") is None

    if second_attempt == "successful-save":
        write("ledger.json", terminal)
        pending_publication.main()
        assert json.loads(capsys.readouterr().out)["persisted"] is True
        assert task["metadata"][counter] is None
        return

    if second_attempt == "different-finding":
        write("ledger.json", [terminal[0], {**working_finding(), "id": "F2"}])
    elif second_attempt in {"head_sha", "base_sha"}:
        state[second_attempt] = task["metadata"][f"active_{second_attempt}"] = OLD
        write("pending-state.json", state)
        write("publication.json", {"body": body(head=state["head_sha"], base=state["base_sha"])})
    else:
        document["revision"] += 1

    with pytest.raises(SystemExit) as failure:
        pending_publication.main()
    assert failure.value.code == 1
    stderr = capsys.readouterr().err
    assert "task_document_update" not in [tool for tool, _ in calls]
    assert task["metadata"]["pending_publication"] is None
    if second_attempt != "different-finding":
        assert "Terminal finding F1 changed unexpectedly" in stderr
        assert "terminal finding edit 1/2" in stderr
        assert task["metadata"][counter]["attempts"] == 1
        assert task["metadata"].get("publication_blocker") is None
        return

    assert "Terminal finding F2 changed unexpectedly" in stderr
    assert "2 matching failures" in stderr
    assert "Use a new /review-bot re-review request" in stderr
    blocker = task["metadata"]["publication_blocker"]
    assert blocker["reason"] == "validation"
    assert (blocker["head_sha"], blocker["base_sha"], blocker["operation"]) == (HEAD, BASE, "verify")
    assert task["metadata"][counter] is None


@pytest.mark.parametrize("operation", ["review", "verify"])
def test_review_state_accepts_expired_human_decision_and_superseded_comment(runner, operation):
    _, document, _, _, _, _ = runner
    open_finding = public_ledger([working_finding()])[0]
    f1 = {**open_finding, "status": "rejected", "human_decision": {
        "status": "rejected", "author_type": "User", "author": "reviewer",
        "url": f"https://github.com/{REPO}/pull/{PR}#discussion_r100",
        "comment_key": "review-comment:100", "updated_at": "2026-12-09T12:00:00Z",
        "summary": "Rejected.",
    }}
    c1 = participant_feedback("C1", "addressed", "addressed", 101)
    document["data"]["findings"] = public_ledger([f1, c1])
    revised = {
        **document["data"], "update_count": 2 if operation == "verify" else 3,
        "findings": public_ledger([
            open_finding,
            dict(c1, status="superseded", disposition="informational", status_note="The comment was edited."),
            dict(c1, id="C2", status="open", disposition="accepted", source_comment_updated_at="2026-12-11T12:00:00Z"),
        ]),
    }
    saved = task_state.store_state(TASK, REPO, PR, revised, verification=operation == "verify")
    assert saved["revision"] == 2

    unexpected = {**revised, "findings": [*revised["findings"]]}
    unexpected["findings"][0] = dict(open_finding, status="addressed")
    unexpected["update_count"] += 1
    task_state.store_state(TASK, REPO, PR, unexpected)
    reopened = {**unexpected, "update_count": unexpected["update_count"] + 1, "findings": revised["findings"]}
    with pytest.raises(task_state.TaskDocumentError, match="Terminal finding F1") as exc:
        task_state.store_state(TASK, REPO, PR, reopened)
    assert not isinstance(exc.value, task_state.TaskDocumentValidationError)


@pytest.mark.parametrize("failure", ["wrong-task", "paused", "wrong-id", "wrong-author", "base-changed",
                                     "head-changed", "missing-document", "pending-mismatch",
                                     "pending-body-mismatch", "pending-comments", "pending-stale-draft"])
def test_fails_closed_without_materializing_anything(runner, capsys, failure):
    task, _, responses, _, _, _ = runner
    review = responses[REVIEW_ENDPOINT]
    pending = task["metadata"]["pending_publication"]
    if failure == "wrong-task":
        task["instance_id"] = "other-instance"
    elif failure == "paused":
        task["status"] = "paused"
    elif failure == "wrong-id":
        task["metadata"]["review_id"] = REVIEW + 1
    elif failure == "wrong-author":
        review["user"]["login"] = "another-user"
        sys.argv.append("--pending")
    elif failure in {"base-changed", "head-changed"}:
        responses[PR_ENDPOINT][failure.split("-")[0]]["sha"] = OLD
    elif failure == "missing-document":
        task["missing_document"] = True
    else:
        sys.argv.append("--pending")
        if failure == "pending-mismatch":
            pending["update_count"] = 3
        elif failure == "pending-body-mismatch":
            pending["publication_json"]["body"] = "different"
        else:
            review.update(state="PENDING", body="", commit_id=HEAD)
            if failure == "pending-comments":
                responses[f"{REVIEW_ENDPOINT}/comments"] = [[{"id": 1}]]
            else:
                review["commit_id"] = OLD

    with pytest.raises(SystemExit) as exc:
        restore.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert not captured.out and "Ledger restoration blocked" in captured.err
    assert not Path("data").exists()


def test_legacy_comment_payload_is_ignored(runner, capsys):
    _, _, responses, _, _, _ = runner
    responses[REVIEW_ENDPOINT]["body"] = (
        "## Review 3\n\nOld human-readable summary.\n"
        "<!-- dev-review-bot:review-ledger:v1:malformed -->"
    )
    restore.main()
    output = json.loads(capsys.readouterr().out)
    assert json.loads(Path(output["ledger_path"]).read_text()) == FINDINGS


@pytest.mark.parametrize("failure", [None, "wrong-owner", "changed-head", "legacy"])
def test_restore_helper_runs_from_profile_without_pythonpath(tmp_path, failure):
    home = tmp_path / "private" / "home"
    app = home / "app"
    profile_root = app / "data/remote-config" if failure == "legacy" else app
    workflow = profile_root / "instance/rbac-config-review/agent/workflows/review-only"
    shutil.copytree(Path(restore.__file__).parent, workflow)
    agent = workflow.parents[1]
    shutil.copy2(Path(__file__).resolve().parents[3] / "instance.yaml", agent / "instance.yaml")
    bot = app / "bot"
    bot.mkdir()
    (bot / "__init__.py").write_text("")
    task = {"external_key": TASK, "source_type": "github", "instance_id": (
        "other-instance" if failure == "wrong-owner" else "review-instance"
    ), "status": "pr_open", "metadata": {"review_id": REVIEW}}
    document = {
        "id": 91, "revision": 1, "name": "review-ledger-v1", "external_key": TASK,
        "source_type": "github", "data": review_state(),
    }
    (bot / "memory_mcp.py").write_text(
        "import json\n"
        f"task = json.loads({json.dumps(json.dumps(task))})\n"
        f"document = json.loads({json.dumps(json.dumps(document))})\n"
        "def memory_call(tool, arguments):\n"
        "    if tool == 'task_get': return task\n"
        "    if tool == 'task_document_list': return [{'name': 'review-ledger-v1'}]\n"
        "    if tool == 'task_document_get': return document\n"
        "    raise AssertionError(tool)\n"
        "def memory_cleanup(): pass\n"
    )
    responses = {
        PR_ENDPOINT: {"state": "open", "head": {"sha": OLD if failure == "changed-head" else HEAD},
                      "base": {"sha": BASE}},
        REVIEW_ENDPOINT: {"state": "COMMENTED", "user": {"login": "review-bot"}, "body": body(OLD, OLD)},
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"responses = json.loads({json.dumps(json.dumps(responses))})\n"
        "print(json.dumps(responses[sys.argv[2]]))\n"
    )
    gh.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{bin_dir}:{os.defpath}", "REHOR_INPUT_SOURCE": "sandbox",
           "BOT_CONFIG_PATH": "instance/rbac-config-review", "BOT_INSTANCE_ID": "review-instance",
           "GH_USER_NAME": "review-bot"}
    if failure == "legacy":
        env.pop("REHOR_INPUT_SOURCE")
    context_help = subprocess.run(
        [sys.executable, str(workflow / "build_context.py"), "--help"],
        cwd=app, env=env, capture_output=True, text=True, check=False,
    )
    assert context_help.returncode == 0, context_help.stderr
    command = [sys.executable, str(workflow / "restore_review_ledger.py"), "--repo", REPO,
               "--pr", str(PR), "--head-sha", HEAD, "--base-sha", BASE,
               "--review-id", str(REVIEW), "--task-key", TASK]
    result = subprocess.run(command, cwd=app, env=env, capture_output=True, text=True, check=False)
    if failure in {"wrong-owner", "changed-head"}:
        assert result.returncode != 0
        assert "Ledger restoration blocked" in result.stderr
        assert not (app / "data").exists()
    else:
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert Path(output["ledger_path"]).is_relative_to(app / "data")
        assert json.loads(Path(output["ledger_path"]).read_text()) == FINDINGS
