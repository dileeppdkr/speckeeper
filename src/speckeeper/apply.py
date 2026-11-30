"""Turning findings into document edits, previewing them, and writing them back.

Nothing is written without a person saying yes. A document is only written if it
is still exactly what was read: a file edited since, or a page someone saved since,
is left alone.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from speckeeper import storage
from speckeeper.atlassian import AtlassianClient
from speckeeper.docs import DocFormat, Document, Section, apply_edits
from speckeeper.exceptions import ConflictError, DocError
from speckeeper.models import DriftReport, Finding


@dataclass(frozen=True, slots=True)
class Located:
    """A finding with the document and section it is about (None if Claude named an
    unknown section)."""

    finding: Finding
    document: Document | None
    section: Section | None

    @property
    def where(self) -> str:
        if self.document is None or self.section is None:
            return f"unknown section {self.finding.section_id}"
        return f"{self.document.label} > {self.section.heading or 'Introduction'}"


@dataclass(frozen=True, slots=True)
class Edit:
    document: Document
    section: Section
    finding: Finding

    @property
    def where(self) -> str:
        return f"{self.document.label} > {self.section.heading or 'Introduction'}"

    @property
    def new_body(self) -> str:
        return without_heading(self.document, self.section, self.finding.proposed_text)

    def preview(self) -> str:
        """A unified diff of the section, as a person reads it (Confluence markup dropped)."""
        old = self.document.display(self.document.body(self.section)).strip()
        new = self.document.display(self.new_body).strip()
        lines = difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=f"{self.where} (now)",
            tofile=f"{self.where} (proposed)",
            lineterm="",
            n=2,
        )
        return "\n".join(lines)


_MARKDOWN_HEADING = re.compile(r"\A\s*#{1,6}[ \t]+(.*?)[ \t#]*(?:\r?\n|\Z)")
_STORAGE_HEADING = re.compile(r"\A\s*<h[1-6]\b[^>]*>(.*?)</h[1-6]\s*>", re.DOTALL)


def without_heading(document: Document, section: Section, text: str) -> str:
    """``text`` minus a copy of the section's own heading at the top. The section body
    excludes the heading, so a repeated one would show up twice."""
    if document.format is DocFormat.CONFLUENCE:
        match = _STORAGE_HEADING.match(text)
        title = storage.visible_text(match.group(1)) if match else None
    else:
        match = _MARKDOWN_HEADING.match(text)
        title = match.group(1).strip() if match else None
    if match and title and " ".join(title.split()) == section.heading:
        return text[match.end() :]
    return text


@dataclass(frozen=True, slots=True)
class EditPlan:
    located: tuple[Located, ...]
    edits: tuple[Edit, ...]
    notes: tuple[str, ...]  # why some proposed updates can't be applied automatically


def locate(report: DriftReport, documents: Sequence[Document]) -> tuple[Located, ...]:
    sections = {s.id: (d, s) for d in documents for s in d.sections}
    located = []
    for finding in report.findings:
        document, section = sections.get(finding.section_id, (None, None))
        located.append(Located(finding, document, section))
    return tuple(located)


def plan_edits(report: DriftReport, documents: Sequence[Document]) -> EditPlan:
    located = locate(report, documents)
    edits: list[Edit] = []
    notes: list[str] = []
    seen: set[str] = set()
    for item in located:
        finding = item.finding
        if not finding.kind.updates_document:
            continue
        if item.document is None or item.section is None:
            notes.append(f"{item.where}: Claude named a section that doesn't exist; skipped.")
            continue
        problem = _problem(item.document, item.section, finding, seen)
        if problem:
            notes.append(f"{item.where}: {problem}.")
        else:
            seen.add(item.section.id)
            edits.append(Edit(item.document, item.section, finding))
    return EditPlan(located, tuple(edits), tuple(notes))


def _problem(document: Document, section: Section, finding: Finding, seen: set[str]) -> str:
    if not section.editable:
        return "it contains a masked secret, so update it by hand"
    if not finding.proposed_text:
        return "no new text was proposed, so update it by hand"
    if section.id in seen:
        return "a second change was proposed for the same section; only the first is offered"
    old = document.body(section)
    new = without_heading(document, section, finding.proposed_text)
    if new.strip() == old.strip():
        return "the proposed text is the same as what's there"
    if document.format is DocFormat.CONFLUENCE:
        return storage.edit_problem(old, new) or ""
    return ""


def write_markdown(root: Path, document: Document, edits: Sequence[Edit]) -> str:
    """Write the edited file. Returns what was done, for the user."""
    if document.path is None:
        raise DocError(f"{document.label} is not a file in the repository.")
    file = root / document.path
    try:
        current = file.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DocError(f"Could not read {document.path} again: {exc}") from exc
    if current != document.text:
        raise ConflictError(f"{document.path} changed after it was checked; run speckeeper again.")
    text = apply_edits(document, [(edit.section, edit.new_body) for edit in edits])
    try:
        file.write_bytes(text.encode("utf-8"))
    except OSError as exc:
        raise DocError(f"Could not write {document.path}: {exc}") from exc
    return f"Updated {document.path}"


def write_confluence(
    atlassian: AtlassianClient, document: Document, edits: Sequence[Edit], message: str
) -> str:
    """Save the edited page as a new version. Returns what was done, for the user."""
    if document.page_id is None:
        raise DocError(f"{document.label} is not a Confluence page.")
    page = atlassian.get_page(document.page_id)
    if page.version != document.version or page.storage != document.text:
        raise ConflictError(
            f'"{document.title}" was saved by someone after it was checked; run speckeeper again.'
        )
    text = apply_edits(document, [(edit.section, edit.new_body) for edit in edits])
    version = atlassian.update_page(page, text, message)
    return f'Updated Confluence page "{document.title}" (now version {version})'


def comment_paragraphs(
    plan: EditPlan, *, base: str, branch: str | None, written: Sequence[str]
) -> list[str]:
    """The Jira comment that sums up a check."""
    change = f"branch {branch}" if branch else "this change"
    paragraphs = [f"speckeeper checked the docs against {change} (compared with {base})."]
    for item in plan.located:
        line = f"{item.finding.kind.label}: {item.where}. {item.finding.summary}"
        if item.finding.code_fix:
            line += f" Suggested code fix: {item.finding.code_fix}"
        paragraphs.append(line)
    paragraphs.extend(written)
    return paragraphs
