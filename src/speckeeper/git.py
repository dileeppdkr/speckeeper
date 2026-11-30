"""Thin, testable wrapper around the git command line."""

from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from speckeeper.exceptions import ConfigError, GitCommandError, GitError, NotAGitRepositoryError

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 30.0


def check_revision(revision: str) -> str:
    """A revision safe to pass to git: not empty and not something git would read as an option."""
    revision = revision.strip()
    if not revision or revision.startswith("-"):
        raise ConfigError(f"Invalid git revision {revision!r}.")
    return revision


class GitClient:
    """Runs git commands in one working directory.

    Commands are always passed as an argument list, never through a shell, so
    user-supplied values such as revisions cannot inject shell syntax.
    """

    def __init__(
        self,
        cwd: Path | None = None,
        *,
        executable: str = "git",
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._cwd = cwd
        self._executable = executable
        self._timeout = timeout

    def ensure_repository(self) -> None:
        """Raise :class:`NotAGitRepositoryError` unless ``cwd`` is inside a work tree."""
        try:
            output = self._run("rev-parse", "--is-inside-work-tree")
        except GitCommandError as exc:
            raise NotAGitRepositoryError(
                "Not inside a git repository. Run this from your project folder."
            ) from exc
        if output.strip() != "true":
            raise NotAGitRepositoryError("Not inside a git work tree.")

    def toplevel(self) -> Path:
        """The repository's root folder."""
        return Path(self._run("rev-parse", "--show-toplevel").strip())

    def current_branch(self) -> str | None:
        """The checked-out branch, or None on a detached HEAD (as in most CI checkouts)."""
        name = self._run("rev-parse", "--abbrev-ref", "HEAD").strip()
        return None if name == "HEAD" else name

    def has_revision(self, revision: str) -> bool:
        output = self._run(
            "rev-parse",
            "--verify",
            "--quiet",
            f"{check_revision(revision)}^{{commit}}",
            ok_returncodes=(0, 1),
        )
        return bool(output.strip())

    def remote_default_branch(self) -> str | None:
        """``origin/main`` (or whatever origin's HEAD points at), if git knows it."""
        output = self._run(
            "symbolic-ref",
            "--quiet",
            "--short",
            "refs/remotes/origin/HEAD",
            ok_returncodes=(0, 1, 128),
        )
        return output.strip() or None

    def diff_since(
        self,
        base: str,
        *,
        exclude_patterns: Sequence[str] = (),
        exclude_paths: Sequence[str] = (),
    ) -> str:
        """Everything that changed since this branch left ``base``: the merge base of
        ``base`` and HEAD against the working tree, so uncommitted edits count too.

        ``exclude_patterns`` are globs from the repository root; ``exclude_paths`` are
        exact paths.
        """
        args = [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--merge-base",
            check_revision(base),
            "--",
            ":/",
        ]
        args.extend(f":(top,exclude){pattern}" for pattern in exclude_patterns)
        args.extend(f":(top,exclude,literal){path}" for path in exclude_paths)
        return self._run(*args)

    def ls_files(self, globs: Sequence[str]) -> list[str]:
        """Tracked files matching any of ``globs`` (from the repository root; ``**``
        matches any number of folders, ``*`` doesn't cross ``/``)."""
        if not globs:
            return []
        pathspecs = [f":(top,glob){glob.strip().lstrip('/')}" for glob in globs]
        output = self._run("ls-files", "-z", "--full-name", "--", *pathspecs)
        return [path for path in output.split("\0") if path]

    def _run(self, *args: str, ok_returncodes: tuple[int, ...] = (0,)) -> str:
        executable = shutil.which(self._executable)
        if executable is None:
            raise GitError(f"Could not find the {self._executable!r} executable on PATH.")
        command = [executable, *args]
        logger.debug("Running %s", " ".join(command))
        try:
            completed = subprocess.run(
                command,
                cwd=self._cwd,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {args[0]} timed out after {self._timeout:g}s.") from exc
        except OSError as exc:
            raise GitError(f"Could not run git: {exc}") from exc
        if completed.returncode not in ok_returncodes:
            detail = completed.stderr.strip() or completed.stdout.strip() or "no output"
            raise GitCommandError(f"git {args[0]} failed (exit {completed.returncode}): {detail}")
        return completed.stdout
