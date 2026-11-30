"""The code change to check: the branch's diff, with secrets masked and a size limit."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from speckeeper.exceptions import NothingToCheckError
from speckeeper.git import GitClient
from speckeeper.patch import split_sections
from speckeeper.redact import Redaction, redact_secrets

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Diff:
    """A diff ready to send to the model."""

    text: str
    base: str
    original_chars: int
    # Files whose section was cut off entirely by the size limit.
    omitted_files: tuple[str, ...] = ()
    # Credentials replaced with [REDACTED ...] markers before anything is sent.
    redactions: tuple[Redaction, ...] = ()

    @property
    def truncated(self) -> bool:
        return self.original_chars > len(self.text)

    @property
    def files(self) -> tuple[str, ...]:
        """Files changed in the part of the diff that is sent."""
        return tuple(s.name for s in split_sections(self.text) if s.is_file and s.name)


def truncate_at_line(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` characters, ending on a whole line when possible."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    last_newline = cut.rfind("\n")
    return cut[: last_newline + 1] if last_newline > 0 else cut


def files_after(diff_text: str, kept_chars: int) -> tuple[str, ...]:
    """Names of the files whose section starts at or after ``kept_chars``,
    i.e. the files a cut at that point leaves out completely."""
    omitted: list[str] = []
    offset = 0
    for section in split_sections(diff_text):
        if offset >= kept_chars and section.is_file and section.name:
            omitted.append(section.name)
        offset += len(section.text)
    return tuple(omitted)


def load_diff(
    git: GitClient,
    base: str,
    *,
    max_chars: int,
    exclude_patterns: Sequence[str] = (),
    exclude_paths: Sequence[str] = (),
) -> Diff:
    """The changes since ``base``, redacted first and then cut to ``max_chars``."""
    raw = git.diff_since(base, exclude_patterns=exclude_patterns, exclude_paths=exclude_paths)
    if not raw.strip():
        raise NothingToCheckError(f"No code changes since {base}, so there is nothing to check.")
    # Redact first, so no secret can survive into the text that is sent.
    raw, redactions = redact_secrets(raw)
    text = truncate_at_line(raw, max_chars)
    if len(text) < len(raw):
        logger.info("Diff truncated from %d to %d characters", len(raw), len(text))
    return Diff(
        text=text,
        base=base,
        original_chars=len(raw),
        omitted_files=files_after(raw, len(text)) if len(text) < len(raw) else (),
        redactions=redactions,
    )
