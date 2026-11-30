from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def write(repo: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def commit(repo: Path, files: dict[str, str], message: str = "change") -> None:
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", message)


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real git repository, isolated from the user's git config, with one commit on
    main: a spec in docs/ and the code it describes."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for prefix in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{prefix}_NAME", "Test User")
        monkeypatch.setenv(f"{prefix}_EMAIL", "test@example.com")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    commit(
        repo,
        {
            "docs/orders.md": (
                "# Orders\n\nHow orders work.\n\n## Limits\n\nAn order holds at most 50 items.\n\n"
                "## Status codes\n\nPOST /orders returns 201.\n"
            ),
            "app/orders.py": "MAX_ITEMS = 50\n\n\ndef create(items):\n    return 201\n",
        },
        "Initial commit",
    )
    return repo


@pytest.fixture
def feature_branch(git_repo: Path) -> Path:
    """``git_repo`` on branch feature/PROJ-7-bigger-orders, with the limit raised to 100."""
    git(git_repo, "checkout", "--quiet", "-b", "feature/PROJ-7-bigger-orders")
    commit(git_repo, {"app/orders.py": "MAX_ITEMS = 100\n\n\ndef create(items):\n    return 201\n"})
    return git_repo
