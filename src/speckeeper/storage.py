"""Confluence's storage format: the XHTML (with ``ac:`` and ``ri:`` elements) a page is saved as.

Sections are found from the page's headings, with exact character offsets, so an
edit replaces one section's body and leaves every other byte of the page alone.
Headings inside macros (expand, panel, ...) don't start sections, and a section
never crosses a layout cell: it ends where its container ends.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_MACRO = "ac:structured-macro"
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)
# Tags that end a line in the plain-text view.
_BLOCKS = frozenset(
    {"p", "div", "pre", "blockquote", "table", "tr", "ul", "ol", "li", "br", "hr", *_HEADINGS}
)


@dataclass(frozen=True, slots=True)
class Span:
    """A stretch of the page. ``heading`` is the section title, "" for untitled text
    before the first heading, or None for text that isn't part of any section."""

    heading: str | None
    start: int
    end: int


@dataclass(eq=False)
class _Node:
    tag: str
    start: int
    open_end: int
    parent: _Node | None
    close_start: int = -1
    end: int = -1
    children: list[_Node] = field(default_factory=list)


class _TreeBuilder(HTMLParser):
    """Builds an element tree that remembers where each tag starts and ends."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=False)
        self._text = text
        self._line_starts = [0, *(m.end() for m in re.finditer("\n", text))]
        self.root = _Node("", 0, 0, None, close_start=len(text), end=len(text))
        self._stack = [self.root]
        self.errors = 0

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._line_starts[line - 1] + column

    def _open(self, tag: str) -> _Node:
        start = self._offset()
        raw = self.get_starttag_text() or ""
        node = _Node(tag, start, start + len(raw), self._stack[-1])
        self._stack[-1].children.append(node)
        return node

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = self._open(tag)
        if tag in _VOID:
            node.close_start = node.end = node.open_end
        else:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = self._open(tag)
        node.close_start = node.end = node.open_end

    def handle_endtag(self, tag: str) -> None:
        start = self._offset()
        end = self._text.find(">", start) + 1 or len(self._text)
        for depth in range(len(self._stack) - 1, 0, -1):
            if self._stack[depth].tag == tag:
                for unclosed in self._stack[depth + 1 :]:
                    self.errors += 1
                    unclosed.close_start = unclosed.end = start
                node = self._stack[depth]
                node.close_start, node.end = start, end
                del self._stack[depth:]
                return
        if tag not in _VOID:
            self.errors += 1  # a closing tag with nothing to close

    def close(self) -> None:
        super().close()
        for unclosed in self._stack[1:]:
            self.errors += 1
            unclosed.close_start = unclosed.end = len(self._text)
        del self._stack[1:]


def _parse(text: str) -> tuple[_Node, int]:
    """The element tree of ``text`` and how many tags were left unbalanced.

    CDATA sections and comments are blanked out first (same length, so offsets
    still match): code macros keep raw ``<`` and ``>`` in CDATA, which must not be
    read as tags.
    """
    masked = _COMMENT.sub(_blank, _CDATA.sub(_blank, text))
    builder = _TreeBuilder(masked)
    builder.feed(masked)
    builder.close()
    return builder.root, builder.errors


def _blank(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group())


def _children_outside_macros(node: _Node) -> list[_Node]:
    return [] if node.tag == _MACRO else node.children


def _has_heading(node: _Node, memo: dict[int, bool]) -> bool:
    key = id(node)
    if key not in memo:
        memo[key] = node.tag in _HEADINGS or any(
            _has_heading(child, memo) for child in _children_outside_macros(node)
        )
    return memo[key]


def _headings(node: _Node) -> list[_Node]:
    found: list[_Node] = []
    for child in _children_outside_macros(node):
        if child.tag in _HEADINGS:
            found.append(child)
        else:
            found.extend(_headings(child))
    return found


def split(text: str) -> list[Span]:
    """The page as ordered spans: one per heading's section, untitled text before the
    first heading, and anything else as non-section context. Heading tags themselves
    are left out (a section's title travels with it)."""
    root, _errors = _parse(text)
    headings = _headings(root)
    if not headings:
        return [Span("", 0, len(text))] if text.strip() else []
    memo: dict[int, bool] = {}
    spans: list[Span] = []
    # Text before the first top-level element that holds a heading.
    first = next(child for child in root.children if _has_heading(child, memo))
    if visible_text(text[: first.start]) or _has_macro(text[: first.start]):
        spans.append(Span("", 0, first.start))
    for heading in headings:
        parent = heading.parent
        if parent is None:  # never: the root isn't a heading
            continue
        siblings = parent.children
        after = siblings[siblings.index(heading) + 1 :]
        end = next((s.start for s in after if _has_heading(s, memo)), parent.close_start)
        title = visible_text(text[heading.open_end : heading.close_start]) or "(untitled)"
        spans.append(Span(" ".join(title.split()), heading.end, end))
    spans.extend(_gaps(text, spans, headings))
    return sorted(spans, key=lambda span: span.start)


def _gaps(text: str, spans: list[Span], headings: list[_Node]) -> list[Span]:
    """Context spans for whatever the sections and heading tags don't cover."""
    covered = sorted([(s.start, s.end) for s in spans] + [(h.start, h.end) for h in headings])
    gaps: list[Span] = []
    position = 0
    for start, end in [*covered, (len(text), len(text))]:
        if start > position:
            chunk = text[position:start]
            if visible_text(chunk) or _has_macro(chunk):
                gaps.append(Span(None, position, start))
        position = max(position, end)
    return gaps


def _has_macro(fragment: str) -> bool:
    return f"<{_MACRO}" in fragment


def _special_elements(fragment: str) -> list[str]:
    """The outermost ``ac:`` / ``ri:`` elements (macros, images, links, mentions), raw."""
    root, _errors = _parse(fragment)
    found: list[str] = []

    def walk(node: _Node) -> None:
        for child in node.children:
            if child.tag.startswith(("ac:", "ri:")):
                found.append(fragment[child.start : child.end])
            else:
                walk(child)

    walk(root)
    return found


def edit_problem(old: str, new: str) -> str | None:
    """Why replacing section body ``old`` with ``new`` would be unsafe, or None if it's fine.

    The new text must be well-formed, and must keep every macro, image, link and
    mention of the old text exactly as it was (Claude may move them, not change them).
    """
    _root, errors = _parse(new)
    if errors:
        return "the proposed text isn't well-formed XHTML"
    for element in set(_special_elements(old)):
        if new.count(element) < old.count(element):
            return "it would change or drop a Confluence macro, image or link; edit it by hand"
    return None


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCKS:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")
        elif tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def visible_text(fragment: str) -> str:
    """A readable plain-text view of storage XHTML, one block per line. Code inside
    macros is kept; markup is dropped."""
    fragment = _CDATA.sub(lambda m: html.escape(m.group(1)), _COMMENT.sub("", fragment))
    extractor = _TextExtractor()
    extractor.feed(fragment)
    extractor.close()
    lines = (" ".join(line.split()) for line in "".join(extractor.parts).splitlines())
    return "\n".join(line for line in lines if line)
