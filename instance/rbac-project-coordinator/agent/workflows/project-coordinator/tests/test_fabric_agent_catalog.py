"""Catalog URLs use Git transport and the same data for all consumers."""

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW))
sys.path.insert(0, str(WORKFLOW.parents[3] / "rbac-config-review" / "agent" / "workflows" / "review-only"))
jira_stub = types.ModuleType("jira_mcp")
jira_stub.jira_call = lambda *_args, **_kwargs: None
jira_stub.jira_cleanup = lambda: None
sys.modules.setdefault("jira_mcp", jira_stub)
import fabric_agent_catalog as catalog  # noqa: E402

URL = "https://example.invalid/example/project/-/blob/main/dev-bots/shared-agents.yaml"


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def git_catalog(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    path = repo / "dev-bots" / "shared-agents.yaml"
    path.parent.mkdir()
    content = {
        "repositories": {
            "insights-rbac": {"upstream": "https://github.com/example/insights-rbac"},
            "insights-chrome": {"upstream": "https://github.com/example/insights-chrome"},
            "internal-service": {
                "upstream": "https://gitlab.cee.redhat.com/access-management/internal-service",
                "host": "gitlab",
            },
        },
        "teams": {
            "access": {"name": "Access", "jira_team_id": "team-1",
                       "jira_team_field_id": "customfield_10001", "jira-project": "RHCLOUD",
                       "jira_labels": [], "repositories": [{"name": "insights-rbac"}]},
            "framework": {"name": "Framework", "jira_team_id": "team-2",
                           "jira_team_field_id": "customfield_10001", "jira-project": "RHCLOUD",
                           "jira_labels": [], "repositories": [{"name": "insights-chrome"}]},
        },
        "agents": {
            "rbac-project-coordinator": {"teams": ["access"]},
            "rbac-config-review": {"teams": ["access"]},
            "framework-config": {
                "role": "implementation", "teams": ["framework"],
                "trigger": {"jira": {"labels": ["framework-impl"]}, "use_repository_label": True},
                "repositories": [{"name": "insights-chrome", "jira": [{"labels": ["repo:insights-chrome"]}]}],
            },
        },
    }
    path.write_text(json.dumps(content), encoding="utf-8")
    git(repo, "add", "dev-bots/shared-agents.yaml")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
        "commit", "-m", "fixture")
    original = catalog._git
    fetches = []

    def local_git(directory, *args):
        if "fetch" in args:
            fetches.append(args)
            assert args[-1] == "main"
            assert args[-2] in {"https://example.invalid/example/project.git", "ssh://git@example.invalid/example/project.git"}
            git(directory, "-c", "protocol.file.allow=always", "fetch", "--no-tags", "--depth=1", "--", str(repo), "main")
            return b""
        return original(directory, *args)

    catalog._gitlab_content.cache_clear()
    monkeypatch.setattr(catalog, "_git", local_git)
    monkeypatch.setenv("AGENTS_CONFIG_PATH", URL)
    yield content, fetches
    catalog._gitlab_content.cache_clear()


def test_gitlab_catalog_is_used_by_coordinator_registry_and_review(git_catalog):
    import actions
    import coordinator_helpers
    import review_config

    content, fetches = git_catalog
    import coordinator_helpers

    assert coordinator_helpers.bot_team_config("rbac-project-coordinator")["jira_team_id"] == "team-1"
    assert actions.bot_registry() == content
    repositories = coordinator_helpers.load_project_repos()
    assert repositories["insights-rbac"]["upstream"] == "https://github.com/example/insights-rbac"
    assert repositories["internal-service"]["host"] == "gitlab"
    assert coordinator_helpers.delegated_implementations()["insights-chrome"] == {
        "agent": "framework-config", "team_id": "team-2", "label": "framework-impl",
    }
    assert review_config.repository_team_config("project-kessel/insights-rbac")["jira_team_id"] == "team-1"
    assert len(fetches) == 1
    assert fetches[0][-2] == "https://example.invalid/example/project.git"


def test_host_ssh_fetch_uses_same_catalog_ref_and_path(git_catalog):
    content, fetches = git_catalog
    assert json.loads(catalog.fetch_gitlab_catalog_over_ssh(URL)) == content
    assert len(fetches) == 1
    assert fetches[0][-2] == "ssh://git@example.invalid/example/project.git"
    assert "protocol.ssh.allow=always" in fetches[0]


@pytest.mark.parametrize("kind", ["blob", "raw"])
def test_gitlab_file_url_formats(kind):
    value = URL.replace("/-/blob/", f"/-/{kind}/") + "?ref_type=heads"
    assert catalog.gitlab_location(value) == (
        "https://example.invalid/example/project.git", "main", "dev-bots/shared-agents.yaml")
    assert catalog.gitlab_location(value.replace("/main/", "/feature%2Fone/"))[1] == "feature/one"


@pytest.mark.parametrize("url", [
    "http://example.invalid/a/b/-/raw/main/file.yaml",
    "https://user@example.invalid/a/b/-/blob/main/file.yaml",
    "https://example.invalid:8443/a/b/-/blob/main/file.yaml",
    "https://example.invalid/a/b/-/raw/main/../file.yaml",
    "https://example.invalid/a/b/-/raw/main/file.yaml?token=secret",
    "https://example.invalid/a/b/-/raw/-bad/file.yaml",
])
def test_gitlab_url_rejects_unsafe_or_ambiguous_locations(url):
    with pytest.raises(catalog.CatalogError):
        catalog.gitlab_location(url)


def test_unavailable_gitlab_catalog_fails_closed(monkeypatch):
    catalog._gitlab_content.cache_clear()
    monkeypatch.setenv("AGENTS_CONFIG_PATH", URL)
    monkeypatch.setattr(catalog, "_git", lambda *_args: (_ for _ in ()).throw(catalog.CatalogError("failed")))
    with pytest.raises(catalog.CatalogError):
        catalog.load_catalog()


@pytest.mark.parametrize("value", [None, "", "  "])
def test_coordinator_and_review_require_explicit_catalog_path(value, monkeypatch, tmp_path):
    import coordinator_helpers
    import review_config

    monkeypatch.chdir(tmp_path)
    Path("shared-agents.yaml").write_text("agents: {}", encoding="utf-8")
    if value is None:
        monkeypatch.delenv("AGENTS_CONFIG_PATH")
    else:
        monkeypatch.setenv("AGENTS_CONFIG_PATH", value)
    with pytest.raises(ValueError, match="AGENTS_CONFIG_PATH is required"):
        coordinator_helpers.load_bot_catalog()
    with pytest.raises(review_config.ReviewConfigError, match="AGENTS_CONFIG_PATH is required"):
        review_config.bot_catalog()
