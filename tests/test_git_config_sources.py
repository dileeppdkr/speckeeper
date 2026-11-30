from __future__ import annotations

from pathlib import Path

import pytest

from speckeeper.config import CONFIG_FILE, DEFAULT_EXCLUDE_PATTERNS, Settings, load_settings
from speckeeper.diff import files_after, load_diff, truncate_at_line
from speckeeper.docs import DocFormat
from speckeeper.exceptions import (
    ConfigError,
    GitCommandError,
    GitError,
    NotAGitRepositoryError,
    NothingToCheckError,
)
from speckeeper.git import GitClient, check_revision
from speckeeper.sources import DocumentCollector
from tests.conftest import commit, git, write
from tests.fakes import SITE, FakeSite

# ---------------------------------------------------------------- git and diff


def test_diff_since_includes_uncommitted_edits(feature_branch: Path) -> None:
    write(feature_branch, {"app/orders.py": "MAX_ITEMS = 200\n"})
    diff = load_diff(GitClient(feature_branch), "main", max_chars=10_000)
    assert "+MAX_ITEMS = 200" in diff.text
    assert diff.files == ("app/orders.py",)
    assert not diff.truncated


def test_diff_excludes_docs_and_patterns(feature_branch: Path) -> None:
    commit(feature_branch, {"docs/orders.md": "# Orders\n", "yarn.lock": "x\n"})
    diff = load_diff(
        GitClient(feature_branch),
        "main",
        max_chars=10_000,
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        exclude_paths=["docs/orders.md"],
    )
    assert diff.files == ("app/orders.py",)


def test_empty_diff(git_repo: Path) -> None:
    with pytest.raises(NothingToCheckError, match="No code changes since main"):
        load_diff(GitClient(git_repo), "main", max_chars=10_000)


def test_truncation_lists_omitted_files(feature_branch: Path) -> None:
    commit(feature_branch, {"zz/later.py": "x = 1\n"})
    diff = load_diff(GitClient(feature_branch), "main", max_chars=200)
    assert diff.truncated
    assert diff.omitted_files == ("zz/later.py",)


def test_secrets_in_the_diff_are_masked(feature_branch: Path) -> None:
    commit(feature_branch, {"app/keys.py": 'KEY = "AKIAABCDEFGHIJKLMNOP"\n'})
    diff = load_diff(GitClient(feature_branch), "main", max_chars=10_000)
    assert "AKIAABCDEFGHIJKLMNOP" not in diff.text
    assert [r.kind for r in diff.redactions] == ["AWS access key"]


def test_truncate_helpers() -> None:
    assert truncate_at_line("abc\ndef\n", 5) == "abc\n"
    assert truncate_at_line("abcdef", 3) == "abc"
    assert files_after("diff --git a/x b/x\n+1\n", 0) == ("x",)


def test_git_helpers(feature_branch: Path) -> None:
    client = GitClient(feature_branch)
    client.ensure_repository()
    assert client.toplevel().resolve() == feature_branch.resolve()
    assert client.current_branch() == "feature/PROJ-7-bigger-orders"
    assert client.has_revision("main")
    assert not client.has_revision("nope")
    assert client.remote_default_branch() is None
    assert client.ls_files(["docs/**/*.md", "README.md"]) == ["docs/orders.md"]
    assert client.ls_files([]) == []
    git(feature_branch, "checkout", "--quiet", "--detach")
    assert client.current_branch() is None


def test_git_errors(tmp_path: Path) -> None:
    with pytest.raises(NotAGitRepositoryError):
        GitClient(tmp_path).ensure_repository()
    with pytest.raises(GitCommandError):
        GitClient(tmp_path).toplevel()
    with pytest.raises(GitError, match="Could not find"):
        GitClient(tmp_path, executable="no-such-git").toplevel()
    with pytest.raises(ConfigError):
        check_revision("--output=/tmp/x")


# ---------------------------------------------------------------- settings


def test_settings_from_file_env_and_flags(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILE).write_text(
        'docs = ["specs/*.md"]\npages = ["https://x.atlassian.net/wiki/pages/1"]\n'
        'model = "from-file"\neffort = "high"\nmax_doc_chars = 500\ndefault_excludes = false\n'
        'exclude = ["build"]\n'
    )
    settings = load_settings(tmp_path, {"SPECKEEPER_MODEL": "from-env", "SPECKEEPER_EFFORT": "LOW"})
    assert settings.docs == ("specs/*.md",)
    assert settings.pages == ("https://x.atlassian.net/wiki/pages/1",)
    assert (settings.model, settings.effort, settings.max_doc_chars) == ("from-env", "low", 500)
    assert settings.exclude_patterns == ("build",)
    assert settings.with_overrides(model="from-flag", base=None).model == "from-flag"
    assert Settings().exclude_patterns == DEFAULT_EXCLUDE_PATTERNS


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("modle = 'x'", "Unknown setting 'modle'"),
        ("docs = 'README.md'", "must be a list of strings"),
        ("max_tokens = '5'", "must be a whole number"),
        ("default_excludes = 1", "must be true or false"),
        ("model = 5", "must be a string"),
        ("effort = 'extreme'", "Unknown effort"),
        ("max_tokens = 0", "must be a positive number"),
        ("model = ' '", "must not be empty"),
        ("docs = [", "not valid TOML"),
    ],
)
def test_bad_config(tmp_path: Path, content: str, message: str) -> None:
    (tmp_path / CONFIG_FILE).write_text(content)
    with pytest.raises(ConfigError, match=message):
        load_settings(tmp_path, {})


# ---------------------------------------------------------------- collecting documents


def _collector(
    repo: Path, site: FakeSite | None = None, max_chars: int = 100_000
) -> DocumentCollector:
    atlassian = site.client() if site else None
    return DocumentCollector(GitClient(repo), repo, atlassian, max_chars=max_chars)


def test_collects_local_markdown(git_repo: Path) -> None:
    collector = _collector(git_repo)
    paths = collector.local_paths(["README.md", "docs/**/*.md", "https://x.atlassian.net/p"])
    assert paths == ["docs/orders.md"]
    sources = collector.collect(local_paths=paths, page_urls=[], issue_key=None)
    (document,) = sources.documents
    assert (document.id, document.title, document.path) == ("D1", "Orders", "docs/orders.md")
    assert document.format is DocFormat.MARKDOWN
    assert sources.issue is None
    assert sources.warnings == ()


def test_collects_pages_from_the_issue_and_skips_foreign_links(git_repo: Path) -> None:
    site = FakeSite()
    site.add_page("1", "Orders spec", "<h1>Limits</h1><p>50</p>")
    site.add_page("2", "Ops runbook", "<p>Restart it.</p>")
    site.issues["PROJ-7"] = {"summary": "Bigger orders", "description": None}
    site.remote_links["PROJ-7"] = [
        {"object": {"url": f"{SITE}/wiki/spaces/E/pages/1/Orders"}},
        {"object": {"url": "https://evil.example.com/wiki/pages/9"}},
    ]
    sources = _collector(git_repo, site).collect(
        local_paths=["docs/orders.md"],
        page_urls=[
            f"{SITE}/wiki/pages/2",
            f"{SITE}/wiki/pages/1",
            "https://other.net/wiki/pages/3",
        ],
        issue_key="PROJ-7",
    )
    assert [d.title for d in sources.documents] == ["Orders spec", "Ops runbook", "Orders"]
    assert [d.id for d in sources.documents] == ["D1", "D2", "D3"]
    assert sources.documents[0].version == 3
    assert sources.issue is not None
    assert sources.issue.sent == "Bigger orders"
    assert sources.warnings == (
        "Skipped https://other.net/wiki/pages/3: it isn't on https://example.atlassian.net, "
        "and your Atlassian credentials are only sent there.",
    )
    hosts = {request.url.host for request in site.requests}
    assert hosts == {"example.atlassian.net"}


def test_issue_and_pages_need_atlassian(git_repo: Path) -> None:
    sources = _collector(git_repo).collect(
        local_paths=[], page_urls=[f"{SITE}/wiki/pages/2"], issue_key="PROJ-7"
    )
    assert sources.documents == ()
    assert len(sources.warnings) == 2
    assert all("ATLASSIAN_SITE" in warning for warning in sources.warnings)


def test_missing_issue_and_bad_page_link(git_repo: Path) -> None:
    collector = _collector(git_repo, FakeSite())
    sources = collector.collect(local_paths=[], page_urls=[], issue_key="PROJ-404")
    assert sources.warnings == (
        "Skipped Jira issue PROJ-404: not found on https://example.atlassian.net.",
    )
    with pytest.raises(ConfigError, match="Not a Confluence page link"):
        collector.collect(local_paths=[], page_urls=["https://example.com/"], issue_key=None)


def test_size_budget_and_unreadable_files(git_repo: Path) -> None:
    (git_repo / "docs" / "binary.md").write_bytes(b"\xff\xfe")
    (git_repo / "docs" / "huge.md").write_text("# Huge\n" + "x" * 500)
    sources = _collector(git_repo, max_chars=200).collect(
        local_paths=["docs/binary.md", "docs/orders.md", "docs/huge.md"],
        page_urls=[],
        issue_key=None,
    )
    assert [d.path for d in sources.documents] == ["docs/orders.md"]
    assert sources.warnings[0].startswith("Skipped docs/binary.md: could not read it as UTF-8")
    assert "200-character limit" in sources.warnings[1]


def test_secrets_in_the_issue_are_masked(git_repo: Path) -> None:
    site = FakeSite()
    site.issues["PROJ-7"] = {"summary": "Key AKIAABCDEFGHIJKLMNOP", "description": "plain"}
    sources = _collector(git_repo, site).collect(local_paths=[], page_urls=[], issue_key="PROJ-7")
    assert sources.issue is not None
    assert "AKIA" not in sources.issue.sent
    assert [r.kind for r in sources.redactions] == ["AWS access key"]
