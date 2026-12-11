"""Validate, digest, and materialize sanitized pending-review artifacts."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from public_comment_safety import ensure_public_content
from review_ledger import REVIEW_NUMBER_RE, REVISION_RE, encode_risk_assessment, public_ledger


ARTIFACT_PATHS = {
    "ledger": "ledger_path",
    "inline_comments": "inline_comments_path",
    "context_question_comments": "context_question_comments_path",
    "context_response_comments": "context_response_comments_path",
    "risk_assessment": "risk_assessment_path",
    "comment_links": "comment_links_path",
}
MAX_ARTIFACT_BYTES = 1_500_000


class ArtifactError(ValueError):
    """A pending publication artifact is missing, unsafe, or mismatched."""


def load_json(path: Path, description: str) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # OSError's full string can include a sensitive local path in CLI stderr.
        message = exc.strerror if isinstance(exc, OSError) else str(exc)
        raise ArtifactError(f"Could not read {description} JSON: {type(exc).__name__}: {message}") from exc


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _validate_artifact(name: str, value: object, repo: str, pr: int,
                       head: str, base: str, *, verification: bool) -> None:
    if value is None:
        return
    expected_types = {
        "ledger": list,
        "inline_comments": list,
        "context_question_comments": list,
        "context_response_comments": list,
        "risk_assessment": dict,
        "comment_links": dict,
    }
    if not isinstance(value, expected_types[name]):
        raise ArtifactError(f"Pending {name.replace('_', ' ')} artifact has an invalid shape")
    if name == "ledger":
        public_ledger(value)
    if name == "risk_assessment":
        stale = value.get("head_sha") != head or value.get("base_sha") != base
        fields = {"risk", "explanation", "evidence_files", "head_sha", "base_sha"}
        if stale:
            if not verification:
                raise ArtifactError("Full review risk assessment must match the current PR revision")
            if value.get("stale") is not True:
                raise ArtifactError("Prior verification risk assessment must be marked stale")
            fields.add("stale")
        if set(value) != fields:
            raise ArtifactError("Pending risk assessment has unsupported fields")
        encode_risk_assessment(value)
    if name == "comment_links":
        for ident, url in value.items():
            expected_url = re.compile(
                rf"https://github\.com/{re.escape(repo)}/pull/{pr}(?:#(?:discussion_r|issuecomment-)[1-9][0-9]*)?"
            )
            if (not isinstance(ident, str) or not re.fullmatch(r"F[1-9][0-9]*", ident)
                    or not isinstance(url, str) or not expected_url.fullmatch(url)):
                raise ArtifactError("Pending comment links contain an invalid finding URL")
    if name in {"inline_comments", "context_question_comments", "context_response_comments"}:
        for item in value:
            if not isinstance(item, dict):
                raise ArtifactError(f"Pending {name.replace('_', ' ')} entries must be objects")
            body = item.get("body", item.get("text"))
            if not isinstance(body, str) or not body.strip():
                raise ArtifactError(f"Pending {name.replace('_', ' ')} entry needs public text")
            ensure_public_content(body, f"Pending {name.replace('_', ' ')}")
    ensure_public_content(canonical(value), f"Pending {name.replace('_', ' ')}")


def collect_cycle_artifacts(state: dict, state_path: Path,
                            repo: str, pr: int, head: str, base: str) -> dict:
    root = state_path.parent.resolve()
    verification = state.get("operation") == "verify"
    artifacts: dict[str, object] = {}
    total_bytes = 0
    for name, field in ARTIFACT_PATHS.items():
        raw_path = state.get(field)
        if raw_path is None:
            artifacts[name] = None
            continue
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ArtifactError(f"Pending state {field} must be a JSON path or null")
        path = Path(raw_path).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ArtifactError(f"Pending {name.replace('_', ' ')} must be inside the cycle directory")
        value = load_json(path, f"pending {name.replace('_', ' ')}")
        if name == "ledger":
            value = public_ledger(value)
        if name == "risk_assessment" and isinstance(value, dict):
            if verification:
                # A restored assessment describes the last full review. Its
                # old stale flag was relative to that document's revision.
                value.pop("stale", None)
                if value.get("head_sha") != head or value.get("base_sha") != base:
                    value["stale"] = True
            elif value.get("stale") is False:
                value.pop("stale")
        _validate_artifact(name, value, repo, pr, head, base, verification=verification)
        total_bytes += len(canonical(value).encode("utf-8"))
        artifacts[name] = value
    if total_bytes > MAX_ARTIFACT_BYTES:
        raise ArtifactError("Sanitized publication artifacts exceed the recovery size limit")
    bundle = {
        "version": 1,
        "sha256": {name: digest(value) for name, value in artifacts.items()},
        "artifacts": artifacts,
    }
    validate_bundle(bundle, repo, pr, head, base, verification=verification)
    return bundle


def validate_bundle(bundle: object, repo: str, pr: int, head: str,
                    base: str, *, verification: bool = False) -> dict:
    if (not isinstance(bundle, dict) or bundle.get("version") != 1
            or not isinstance(bundle.get("artifacts"), dict)
            or not isinstance(bundle.get("sha256"), dict)):
        raise ArtifactError("Pending publication has no supported artifact bundle")
    artifacts = bundle["artifacts"]
    expected_names = set(ARTIFACT_PATHS)
    if set(artifacts) != expected_names or set(bundle["sha256"]) != expected_names:
        raise ArtifactError("Pending publication artifact bundle is incomplete")
    total_bytes = 0
    for name, value in artifacts.items():
        _validate_artifact(name, value, repo, pr, head, base, verification=verification)
        if name == "ledger" and public_ledger(value) != value:
            raise ArtifactError("Pending ledger contains fields outside the public resume schema")
        if bundle["sha256"].get(name) != digest(value):
            raise ArtifactError("Pending publication artifact digest does not match")
        total_bytes += len(canonical(value).encode("utf-8"))
    if total_bytes > MAX_ARTIFACT_BYTES:
        raise ArtifactError("Sanitized publication artifacts exceed the recovery size limit")
    if not isinstance(artifacts.get("ledger"), list):
        raise ArtifactError("Pending publication is missing its ledger artifact")
    if not isinstance(artifacts.get("inline_comments"), list):
        raise ArtifactError("Pending publication is missing its inline-comments artifact")
    if not verification and not isinstance(artifacts.get("risk_assessment"), dict):
        raise ArtifactError("Pending publication is missing its risk-assessment artifact")
    return artifacts


def materialize(bundle: object, destination: Path, repo: str, pr: int,
                head: str, base: str, publication: dict, *, verification: bool = False) -> dict:
    artifacts = validate_bundle(bundle, repo, pr, head, base, verification=verification)
    body = publication.get("body")
    if not isinstance(body, str):
        raise ArtifactError("Pending prepared publication JSON has no body")
    ensure_public_content(canonical(publication), "Pending publication JSON")
    combined_bytes = len(canonical(publication).encode("utf-8"))
    combined_bytes += sum(
        len(canonical(value).encode("utf-8"))
        for value in artifacts.values() if value is not None
    )
    if combined_bytes > MAX_ARTIFACT_BYTES:
        raise ArtifactError("Sanitized publication bundle exceeds the recovery size limit")
    ensure_public_content(body, "Pending status review")
    if REVISION_RE.findall(body) != [(head, base)]:
        raise ArtifactError("Pending publication belongs to another PR revision")
    if len(REVIEW_NUMBER_RE.findall(body)) != 1:
        raise ArtifactError("Pending publication must contain one review heading")
    if ("<!-- dev-review-bot:review-ledger:v1:" in body
            or "<!-- dev-review-bot:risk-assessment:v1:" in body):
        raise ArtifactError("Pending status review must not contain machine-readable review state")
    destination.mkdir(parents=True, exist_ok=True)
    paths: dict[str, str | None] = {}
    filenames = {
        "publication": "publication.json",
        "ledger": "ledger.json",
        "inline_comments": "inline-comments.json",
        "context_question_comments": "context-question-comments.json",
        "context_response_comments": "context-response-comments.json",
        "risk_assessment": "risk-assessment.json",
        "comment_links": "comment-links.json",
    }
    for name, value in {"publication": publication, **artifacts}.items():
        if value is None:
            paths[name] = None
            continue
        path = destination / filenames[name]
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        paths[name] = str(path.resolve())
    return paths
