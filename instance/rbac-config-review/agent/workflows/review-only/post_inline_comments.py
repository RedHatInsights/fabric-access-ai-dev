#!/usr/bin/env python3
"""Post or refresh evidence-validated inline review comments idempotently."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

from public_comment_safety import PublicContentError, ensure_public_content
from review_comment_footer import with_footer


def add_payload_fields(command: list[str], payload: dict) -> None:
    """Append scalar JSON fields for the runner's remote gh API bridge."""
    for key, value in payload.items():
        if not isinstance(key, str) or not key:
            raise ValueError("GitHub API payload keys must be non-empty strings")
        if not isinstance(value, (str, int, float, bool)) and value is not None:
            raise ValueError("GitHub API payload fields must be scalar values")
        rendered = value if isinstance(value, str) else json.dumps(value)
        command.extend(["--field", f"{key}={rendered}"])


def has_ordered_scenario(body: str) -> bool:
    marker = "**Scenario:**"
    if marker not in body:
        return False
    scenario = body.split(marker, 1)[1].split("**Impact:**", 1)[0]
    matches = re.findall(r"(?m)^(\d+)\.\s+(.+)$", scenario)
    numbers = [int(number) for number, _step in matches]
    steps = [step for _number, step in matches]
    return (len(steps) >= 2 and numbers == list(range(1, len(steps) + 1))
            and all(scenario.find(step) < scenario.find(next_step)
                    for step, next_step in zip(steps, steps[1:])))


def api(endpoint: str, method: str, payload: dict | None = None) -> object:
    command = ["gh", "api", endpoint]
    if payload is None:
        command.extend(["--paginate", "--slurp"])
    else:
        command.extend(["--method", method])
        add_payload_fields(command, payload)
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"gh api failed: {endpoint}")
        return json.loads(result.stdout) if result.stdout.strip() else {}

    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"gh api failed: {endpoint}")
    pages = json.loads(result.stdout) if result.stdout.strip() else []
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise RuntimeError("GitHub returned an invalid inline-comment page list")
    return [comment for page in pages for comment in page]


def current_head(repo: str, pr: int) -> str:
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}", "--jq", ".head.sha"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Could not verify the PR head")
    return result.stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub owner/repository")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--status-url", help="Existing submitted status review URL, when available")
    parser.add_argument("--comments", required=True, type=Path)
    parser.add_argument("--ledger", type=Path, help="Ledger used to link carried findings in the status summary")
    parser.add_argument("--comment-links-output", type=Path,
                        help="Write finding ID to GitHub comment URL mappings")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("--repo must be owner/repository")
    if args.pr < 1 or not re.fullmatch(r"[0-9a-f]{40}", args.head_sha):
        parser.error("--pr and --head-sha are invalid")

    comments = json.loads(args.comments.read_text())
    if not isinstance(comments, list):
        parser.error("--comments must contain a JSON array")
    link_ids = ({comment.get("id") for comment in comments if isinstance(comment, dict)}
                if args.comment_links_output else set())
    if args.ledger and args.comment_links_output:
        ledger = json.loads(args.ledger.read_text())
        if not isinstance(ledger, list) or any(not isinstance(item, dict) for item in ledger):
            parser.error("--ledger must contain a JSON array of findings")
        # Rejected findings never receive inline comments and the summary
        # never links them, so they carry no thread URL to require.
        link_ids.update(
            item.get("id") for item in ledger
            if isinstance(item.get("id"), str) and item.get("status") != "rejected"
        )
    if any(not isinstance(ident, str) or not re.fullmatch(r"F[1-9]\d*", ident) for ident in link_ids):
        parser.error("Finding links need IDs in the F1, F2, ... format")
    if not comments and not link_ids:
        if args.comment_links_output:
            args.comment_links_output.write_text("{}")
            print(json.dumps({"posted": 0, "updated": 0, "unchanged": 0, "comment_urls": {}}))
        else:
            print(json.dumps({"posted": 0, "updated": 0, "unchanged": 0}))
        return

    for comment in comments:
        if not isinstance(comment, dict):
            parser.error("Each inline comment must be a JSON object")
        ident = comment.get("id")
        body = comment.get("body")
        if not isinstance(ident, str) or not re.fullmatch(r"F[1-9]\d*", ident):
            parser.error("Each inline comment needs an ID in the F1, F2, ... format")
        format_name = comment.get("format", "standard")
        if not isinstance(body, str) or format_name not in {"standard", "custom"}:
            parser.error(f"Inline comment {ident} has an invalid body or format")
        try:
            ensure_public_content(body, f"Finding {ident}")
        except PublicContentError as exc:
            parser.error(str(exc))
        if format_name == "custom":
            if f"[{ident}]" not in body:
                parser.error(f"Custom inline comment {ident} must include its finding ID")
            labels = ("Severity", "Dimension", "Location", "Trigger", "Scenario",
                      "Expected result", "Actual result", "Impact", "Evidence", "Suggested fix")
            if any(f"**{label}:**" not in body for label in labels):
                parser.error(f"Custom inline comment {ident} must include all bold finding labels and a real scenario")
        else:
            if not body.startswith(f"**[{ident}]** "):
                parser.error(f"Inline comment {ident} must start with its finding ID")
            labels = ("Severity", "Dimension", "Location", "Trigger", "Scenario",
                      "Expected result", "Actual result", "Impact", "Evidence", "Suggested fix")
            if any(f"**{label}:**" not in body for label in labels):
                parser.error(f"Inline comment {ident} must include all bold finding labels")
        if not has_ordered_scenario(body):
            parser.error(f"Inline comment {ident} must include an ordered, multi-step scenario")
        marker = f"<!-- dev-review-bot:fabric-access-finding:{ident} -->"
        legacy_marker = f"<!-- fabric-access-finding:{ident} -->"
        if body.count(marker) + body.count(legacy_marker) != 1:
            parser.error(f"Inline comment {ident} is missing its idempotency marker")
        comment["body"] = with_footer(body.replace(legacy_marker, marker),
                                      args.repo, args.pr, args.status_url)
        ensure_public_content(comment["body"], f"Finding {ident}")
        if not isinstance(comment.get("path"), str) or not comment["path"]:
            parser.error(f"Inline comment {ident} needs a path")
        if not isinstance(comment.get("line"), int) or comment["line"] < 1:
            parser.error(f"Inline comment {ident} needs a positive line")
        if comment.get("side") not in {"LEFT", "RIGHT"}:
            parser.error(f"Inline comment {ident} needs a LEFT or RIGHT side")

    comment_ids = [comment["id"] for comment in comments]
    if len(comment_ids) != len(set(comment_ids)):
        parser.error("Inline comment finding IDs must be unique")
    if current_head(args.repo, args.pr) != args.head_sha:
        raise RuntimeError("PR head changed before inline comments could be posted")
    if not comments and not link_ids:
        print(json.dumps({"posted": 0, "updated": 0, "unchanged": 0, "comment_urls": {}}))
        return
    endpoint = f"repos/{args.repo}/pulls/{args.pr}/comments"
    existing = api(endpoint, "GET")
    if not isinstance(existing, list):
        raise RuntimeError("GitHub returned an invalid inline-comment list")
    posted = updated = unchanged = 0
    for comment in comments:
        ident = comment["id"]
        marker = f"<!-- dev-review-bot:fabric-access-finding:{ident} -->"
        legacy_marker = f"<!-- fabric-access-finding:{ident} -->"
        candidates = [
            item for item in existing
            if (marker in (item.get("body") or "")
                or legacy_marker in (item.get("body") or ""))
            and item.get("commit_id") == args.head_sha
            and item.get("path") == comment["path"]
        ]
        exact = next((
            item for item in candidates
            if item.get("line") == comment["line"] and item.get("side") == comment["side"]
        ), None)
        if candidates and exact is None:
            raise RuntimeError(f"Finding {ident} already has a current-head comment at a different location")
        if exact:
            if exact.get("body") == comment["body"]:
                unchanged += 1
                continue
            api(
                f"repos/{args.repo}/pulls/comments/{exact['id']}",
                "PATCH",
                {"body": comment["body"]},
            )
            updated += 1
            continue
        created = api(endpoint, "POST", {
            "commit_id": args.head_sha,
            "path": comment["path"],
            "line": comment["line"],
            "side": comment["side"],
            "body": comment["body"],
        })
        if not isinstance(created, dict) or not created.get("id"):
            raise RuntimeError(f"GitHub did not confirm inline comment {ident}")
        existing.append(created)
        posted += 1

    comment_urls = {}
    for ident in sorted(link_ids):
        marker = f"<!-- dev-review-bot:fabric-access-finding:{ident} -->"
        legacy_marker = f"<!-- fabric-access-finding:{ident} -->"
        matches = [item for item in existing if marker in (item.get("body") or "")
                   or legacy_marker in (item.get("body") or "")]
        matches.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "", reverse=True)
        if matches and isinstance(matches[0].get("html_url"), str):
            comment_urls[ident] = matches[0]["html_url"]
    missing_links = sorted(link_ids - comment_urls.keys())
    if args.comment_links_output and missing_links:
        raise RuntimeError("No inline comment URL found for finding(s): " + ", ".join(missing_links))
    if args.comment_links_output:
        args.comment_links_output.write_text(json.dumps(comment_urls, indent=2))
        print(json.dumps({"posted": posted, "updated": updated, "unchanged": unchanged,
                          "comment_urls": comment_urls}))
    else:
        print(json.dumps({"posted": posted, "updated": updated, "unchanged": unchanged}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Inline comment posting failed: {exc}") from exc
