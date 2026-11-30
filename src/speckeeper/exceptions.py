"""Exception hierarchy.

Every error the tool expects to happen derives from :class:`SpeckeeperError` and
carries the process exit code the CLI should return for it. Anything else is a
bug and is allowed to surface as a traceback.
"""

from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    ERROR = 1
    USAGE = 2
    NOTHING_TO_CHECK = 3
    DRIFT_FOUND = 4  # only with --fail-on-drift
    INTERRUPTED = 130


class SpeckeeperError(Exception):
    """Base class for all expected errors."""

    exit_code: ExitCode = ExitCode.ERROR


class ConfigError(SpeckeeperError):
    """Invalid settings, flags, config file or environment."""

    exit_code = ExitCode.USAGE


class GitError(SpeckeeperError):
    """A git command failed or git is unavailable."""


class GitCommandError(GitError):
    """git ran but exited with a non-zero status."""


class NotAGitRepositoryError(GitError):
    """The working directory is not inside a git repository."""

    exit_code = ExitCode.USAGE


class NothingToCheckError(SpeckeeperError):
    """No code changes, or no documents to check them against."""

    exit_code = ExitCode.NOTHING_TO_CHECK


class CheckError(SpeckeeperError):
    """The Claude API call failed."""


class CheckRefusedError(CheckError):
    """Claude declined the request."""


class CheckIncompleteError(CheckError):
    """Claude's reply was cut off or did not match the expected shape."""


class DocError(SpeckeeperError):
    """Reading or writing a document failed."""


class AtlassianError(DocError):
    """A Confluence or Jira request failed."""


class ConflictError(DocError):
    """The document changed after it was read, so an edit would overwrite someone's work."""
