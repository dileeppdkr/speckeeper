"""Documents split into sections: what Claude reads, and what an edit replaces."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from speckeeper import storage
from speckeeper.redact import Redaction, redact_file
from speckeeper.storage import Span


class DocFormat(StrEnum):
    MARKDOWN = "markdown"
    CONFLUENCE = "confluence"  # Confluence storage format (XHTML)


@dataclass(frozen=True, slots=True)
class Section:
    """One heading's body: ``Document.text[start:end]``, heading line excluded."""

    id: str  # e.g. "D2.S4"
    heading: str  # "" for text before the first heading
    start: int
    end: int
    sent: str  # the body as sent to Claude, secrets masked
    editable: bool  # False when masking changed it: an edit could overwrite a real secret


@dataclass(frozen=True, slots=True)
class Context:
    """Text that belongs to no section (e.g. inside a page layout). Read, never edited."""

    sent: str


Chunk = Section | Context


@dataclass(frozen=True, slots=True)
class Document:
    id: str  # e.g. "D2"
    title: str
    source: str  # repository path or page URL
    format: DocFormat
    text: str  # exactly as read
    chunks: tuple[Chunk, ...]
    redactions: tuple[Redaction, ...] = ()
    path: str | None = None  # Markdown: path from the repository root
    page_id: str | None = None  # Confluence
    version: int | None = None  # Confluence: the page version that was read

    @property
    def sections(self) -> tuple[Section, ...]:
        return tuple(chunk for chunk in self.chunks if isinstance(chunk, Section))

    @property
    def sent_chars(self) -> int:
        return sum(len(chunk.sent) for chunk in self.chunks)

    @property
    def label(self) -> str:
        """How the document is named to people: its path, or its page title."""
        return self.path or self.title

    def body(self, section: Section) -> str:
        return self.text[section.start : section.end]

    def display(self, text: str) -> str:
        """``text`` in this document's format, as a person would read it."""
        return storage.visible_text(text) if self.format is DocFormat.CONFLUENCE else text


# ---------------------------------------------------------------- Markdown

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_CLOSING_HASHES = re.compile(r"(?:^|[ \t]+)#+$")


def split_markdown(text: str) -> list[Span]:
    """One span per ATX heading (``#`` to ``######``), plus any text before the first.
    Lines inside fenced code blocks are never headings."""
    headings: list[tuple[int, int, str]] = []  # (line start, line end, title)
    fence: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        if fence is not None:
            stripped = content.strip()
            if stripped and set(stripped) == {fence[0]} and len(stripped) >= len(fence):
                fence = None
        elif match := _FENCE.match(content):
            fence = match.group(1)
        elif match := _ATX_HEADING.match(content):
            title = _CLOSING_HASHES.sub("", match.group(2) or "").strip()
            headings.append((offset, offset + len(line), title or "(untitled)"))
        offset += len(line)
    if not headings:
        return [Span("", 0, len(text))] if text.strip() else []
    spans: list[Span] = []
    if text[: headings[0][0]].strip():
        spans.append(Span("", 0, headings[0][0]))
    for index, (_start, line_end, title) in enumerate(headings):
        end = headings[index + 1][0] if index + 1 < len(headings) else len(text)
        spans.append(Span(title, line_end, end))
    return spans


def markdown_title(text: str, fallback: str) -> str:
    for span in split_markdown(text):
        if span.heading:
            return span.heading
    return fallback


# ---------------------------------------------------------------- building and editing


def build_document(
    doc_id: str,
    *,
    title: str,
    source: str,
    format: DocFormat,
    text: str,
    path: str | None = None,
    page_id: str | None = None,
    version: int | None = None,
) -> Document:
    """Split ``text`` into sections and mask any secrets in what will be sent."""
    spans = split_markdown(text) if format is DocFormat.MARKDOWN else storage.split(text)
    chunks: list[Chunk] = []
    redactions: set[Redaction] = set()
    for span in spans:
        raw = text[span.start : span.end]
        sent, found = redact_file(path or source, raw)
        redactions.update(found)
        if span.heading is None:
            chunks.append(Context(sent))
        else:
            number = sum(isinstance(chunk, Section) for chunk in chunks) + 1
            chunks.append(
                Section(
                    f"{doc_id}.S{number}", span.heading, span.start, span.end, sent, sent == raw
                )
            )
    return Document(
        id=doc_id,
        title=title,
        source=source,
        format=format,
        text=text,
        chunks=tuple(chunks),
        redactions=tuple(sorted(redactions, key=lambda r: r.kind)),
        path=path,
        page_id=page_id,
        version=version,
    )


def _fit(document: Document, section: Section, new_body: str) -> str:
    """``new_body`` with the old body's surrounding whitespace, so the blank lines
    around headings stay as they were."""
    old = document.body(section)
    core = new_body.strip()
    if document.format is DocFormat.CONFLUENCE:
        lead = old[: len(old) - len(old.lstrip())]
        trail = old[len(old.rstrip()) :]
        return f"{lead}{core}{trail}"
    if not old.strip():
        at_end = section.end == len(document.text)
        return f"\n{core}\n" if at_end else f"\n{core}\n\n"
    lead = old[: len(old) - len(old.lstrip("\r\n"))]
    trail = old[len(old.rstrip()) :]
    return f"{lead}{core}{trail}"


def apply_edits(document: Document, edits: list[tuple[Section, str]]) -> str:
    """The document's text with each section's body replaced. Sections don't overlap,
    so replacing from the end keeps the earlier offsets valid."""
    text = document.text
    for section, new_body in sorted(edits, key=lambda edit: edit[0].start, reverse=True):
        text = text[: section.start] + _fit(document, section, new_body) + text[section.end :]
    return text
