"""Load the shared agent catalog from a local file or a GitLab file URL."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

MAX_CATALOG_BYTES = 1024 * 1024
DEFAULT_IMPLEMENTATION_AGENT = "rbac-config"
_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
_HOST = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


class CatalogError(ValueError):
    """The configured catalog cannot be read or parsed."""


def gitlab_location(value: str) -> tuple[str, str, str]:
    """Resolve a configured GitLab blob/raw URL to a repository, ref and file."""
    try:
        url = urlsplit(value)
    except ValueError as exc:
        raise CatalogError("Catalog URL must be a GitLab file URL") from exc
    if (url.scheme != "https" or not url.hostname or url.netloc != url.hostname
            or not _HOST.fullmatch(url.hostname)
            or url.fragment or url.query not in ("", "ref_type=heads", "ref_type=tags")):
        raise CatalogError("Catalog URL must be a GitLab file URL")
    parts = [unquote(part) for part in url.path.strip("/").split("/")]
    if "-" not in parts:
        raise CatalogError("Catalog URL must contain /-/blob/ or /-/raw/")
    index = parts.index("-")
    repo, rest = parts[:index], parts[index + 1:]
    if (len(repo) < 2 or len(rest) < 3 or rest[0] not in {"blob", "raw"}
            or any(not _SEGMENT.fullmatch(part) for part in [*repo, *rest[2:]])):
        raise CatalogError("Catalog URL must identify a GitLab repository and file")
    ref = rest[1]
    if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", ref)
            or ".." in ref or ref.endswith((".", "/")) or "//" in ref):
        raise CatalogError("Catalog URL contains an invalid Git ref")
    repository = f"https://{url.hostname}/" + "/".join(quote(part, safe="") for part in repo)
    return repository.removesuffix(".git") + ".git", ref, "/".join(rest[2:])


def _git(directory: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(directory), *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=90,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CatalogError("Cannot fetch the GitLab catalog") from exc
    if result.returncode:
        raise CatalogError("Cannot fetch the GitLab catalog")
    return result.stdout


@lru_cache(maxsize=1)
def _gitlab_content(value: str, *, use_ssh: bool = False) -> bytes:
    repository, ref, filename = gitlab_location(value)
    if use_ssh:
        repository = "ssh://git@" + repository.removeprefix("https://")
        transport = [
            "-c", "protocol.ssh.allow=always",
            "-c", "core.sshCommand=ssh -o BatchMode=yes -o ConnectTimeout=8",
        ]
    else:
        transport = ["-c", "protocol.https.allow=always", "-c", "protocol.http.allow=always"]
    with tempfile.TemporaryDirectory(prefix="fabric-agent-catalog-") as scratch:
        directory = Path(scratch)
        _git(directory, "init", "--bare", "--quiet")
        # Git's runtime-injected rewrite supplies credentials for the plain URL.
        # The legacy runner rewrites it to its in-cluster HTTP auth proxy.
        _git(directory, "-c", "http.followRedirects=false", "-c", "protocol.allow=never",
             *transport,
             "fetch", "--no-tags", "--depth=1", "--", repository, ref)
        entries = _git(directory, "ls-tree", "-z", "FETCH_HEAD", "--", filename).split(b"\0")
        expected = f"\t{filename}".encode()
        matches = [entry for entry in entries if entry.endswith(expected)]
        if len(matches) != 1 or not matches[0].startswith((b"100644 blob ", b"100755 blob ")):
            raise CatalogError("GitLab catalog file is missing or is not a regular file")
        obj = f"FETCH_HEAD:{filename}"
        try:
            size = int(_git(directory, "cat-file", "-s", obj).strip())
        except ValueError as exc:
            raise CatalogError("GitLab catalog size is invalid") from exc
        if size < 0 or size > MAX_CATALOG_BYTES:
            raise CatalogError("GitLab catalog exceeds the size limit")
        return _git(directory, "cat-file", "blob", obj)


def fetch_gitlab_catalog_over_ssh(value: str) -> bytes:
    """Fetch a catalog with the local user's GitLab SSH credentials."""
    return _gitlab_content(value, use_ssh=True)


def load_catalog() -> dict:
    """Read the catalog named by AGENTS_CONFIG_PATH."""
    import yaml

    configured = os.environ.get("AGENTS_CONFIG_PATH", "").strip()
    if not configured:
        raise CatalogError("AGENTS_CONFIG_PATH is required")
    try:
        content = _gitlab_content(configured) if "://" in configured else Path(configured).read_bytes()
        data = yaml.safe_load(content)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise CatalogError("Cannot read the catalog configured by AGENTS_CONFIG_PATH") from exc
    if not isinstance(data, dict):
        raise CatalogError("Catalog must be a mapping")
    return data
