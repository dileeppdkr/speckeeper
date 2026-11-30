from __future__ import annotations

import pytest

from speckeeper import storage
from speckeeper.docs import (
    Context,
    DocFormat,
    Document,
    Section,
    apply_edits,
    build_document,
    markdown_title,
    split_markdown,
)

PAGE = (
    "<p>Owner: payments team</p>"
    "<h1>Orders API</h1><p>POST /orders returns <code>201</code>.</p>"
    '<ac:structured-macro ac:name="code"><ac:plain-text-body>'
    '<![CDATA[if a < b: print("<h2>not a heading</h2>")]]>'
    "</ac:plain-text-body></ac:structured-macro>"
    "<h2>Limits</h2><p>An order holds at most 50 items.</p>"
    '<ac:layout><ac:layout-section ac:type="two_equal">'
    "<ac:layout-cell><p>Left intro</p><h2>Left</h2><p>left body</p></ac:layout-cell>"
    "<ac:layout-cell><h3>Right</h3><ul><li>one</li><li>two &amp; three</li></ul></ac:layout-cell>"
    "</ac:layout-section></ac:layout>"
    '<ac:structured-macro ac:name="expand"><ac:rich-text-body><h2>Hidden</h2><p>x</p>'
    "</ac:rich-text-body></ac:structured-macro>"
)


def _page() -> Document:
    return build_document(
        "D1", title="Orders", source="url", format=DocFormat.CONFLUENCE, text=PAGE
    )


def _headings(document: Document) -> list[str]:
    return [section.heading for section in document.sections]


# ---------------------------------------------------------------- Confluence


def test_page_sections_follow_headings_outside_macros() -> None:
    document = _page()
    assert _headings(document) == ["", "Orders API", "Limits", "Left", "Right"]
    assert [s.id for s in document.sections] == ["D1.S1", "D1.S2", "D1.S3", "D1.S4", "D1.S5"]
    limits = document.sections[2]
    assert document.body(limits) == "<p>An order holds at most 50 items.</p>"


def test_cdata_with_angle_brackets_stays_inside_its_section() -> None:
    body = _page().body(_page().sections[1])
    assert body.startswith("<p>POST /orders")
    assert body.endswith("</ac:structured-macro>")


def test_sections_never_cross_layout_cells() -> None:
    document = _page()
    left, right = document.sections[3], document.sections[4]
    assert document.body(left) == "<p>left body</p>"
    assert document.body(right).startswith("<ul>")
    contexts = [storage.visible_text(c.sent) for c in document.chunks if isinstance(c, Context)]
    assert contexts == ["Left intro", "Hidden\nx"]


def test_page_without_headings_is_one_section() -> None:
    assert storage.split("<p>Just text</p>") == [storage.Span("", 0, 16)]
    assert storage.split("   ") == []


def test_visible_text() -> None:
    assert storage.visible_text("<ul><li>one</li><li>two &amp; three</li></ul>") == (
        "- one\n- two & three"
    )
    assert storage.visible_text("<table><tr><td>a</td><td>b</td></tr></table>") == "| a | b"
    assert storage.visible_text("<p>x<!-- hidden --></p><![CDATA[a < b]]>") == "x\na < b"


@pytest.mark.parametrize(
    ("new", "problem"),
    [
        ("<p>An order holds at most 100 items.</p>", None),
        ("<p>broken</b>", "well-formed"),
        ("<p>unclosed", "well-formed"),
    ],
)
def test_edit_problem_checks_well_formedness(new: str, problem: str | None) -> None:
    found = storage.edit_problem("<p>An order holds at most 50 items.</p>", new)
    assert (found is None) if problem is None else (problem in (found or ""))


def test_edit_problem_keeps_macros_exactly() -> None:
    old = (
        '<p>See</p><ac:structured-macro ac:name="info">'
        '<ac:parameter ac:name="t">x</ac:parameter></ac:structured-macro>'
    )
    kept = old.replace("<p>See</p>", "<p>See below</p>")
    changed = old.replace(">x<", ">y<")
    assert storage.edit_problem(old, kept) is None
    assert "macro" in (storage.edit_problem(old, changed) or "")
    assert "macro" in (storage.edit_problem(old, "<p>See</p>") or "")


def test_void_and_stray_tags() -> None:
    assert storage.edit_problem("", "<p>a<br>b</p><hr/>") is None
    assert storage.edit_problem("", "<p>a</p></div>") is not None


def test_page_edit_replaces_only_that_section() -> None:
    document = _page()
    limits = document.sections[2]
    text = apply_edits(document, [(limits, "  <p>An order holds at most 100 items.</p>\n")])
    assert text == PAGE.replace("at most 50 items", "at most 100 items")


# ---------------------------------------------------------------- Markdown

MARKDOWN = (
    "Intro text.\n\n# Orders\n\nHow orders work.\n\n```\n# not a heading\n```\n\n"
    "## Limits ##\nAt most 50.\n\n~~~~\n## also not\n~~~\n~~~~\n\n## Empty\n## Last\nEnd.\n"
)


def test_markdown_sections_skip_fenced_code() -> None:
    spans = split_markdown(MARKDOWN)
    assert [span.heading for span in spans] == ["", "Orders", "Limits", "Empty", "Last"]
    assert MARKDOWN[spans[0].start : spans[0].end] == "Intro text.\n\n"
    assert MARKDOWN[spans[2].start : spans[2].end].startswith("At most 50.\n\n~~~~\n## also not")


def test_markdown_without_headings() -> None:
    assert split_markdown("just text\n") == [storage.Span("", 0, 10)]
    assert split_markdown("\n\n") == []
    assert split_markdown("#\ntext") == [storage.Span("(untitled)", 2, 6)]


def test_markdown_title() -> None:
    assert markdown_title(MARKDOWN, "fallback.md") == "Orders"
    assert markdown_title("no headings", "fallback.md") == "fallback.md"


def _markdown() -> Document:
    return build_document(
        "D2", title="Orders", source="docs/o.md", format=DocFormat.MARKDOWN, text=MARKDOWN
    )


def _section(document: Document, heading: str) -> Section:
    return next(s for s in document.sections if s.heading == heading)


def test_markdown_edit_keeps_surrounding_blank_lines() -> None:
    document = _markdown()
    orders = _section(document, "Orders")
    text = apply_edits(document, [(orders, "\nOrders are created with POST.\n\n\n")])
    assert "# Orders\n\nOrders are created with POST.\n\n## Limits ##" in text


def test_markdown_edits_in_empty_and_last_sections() -> None:
    document = _markdown()
    edits = [(_section(document, "Empty"), "Now filled."), (_section(document, "Last"), "The end.")]
    text = apply_edits(document, edits)
    assert text.endswith("## Empty\n\nNow filled.\n\n## Last\nThe end.\n")


def test_empty_last_section_gets_one_trailing_newline() -> None:
    document = build_document(
        "D1", title="t", source="a.md", format=DocFormat.MARKDOWN, text="# A\n"
    )
    assert apply_edits(document, [(document.sections[0], "Body")]) == "# A\n\nBody\n"


def test_secrets_are_masked_and_lock_the_section() -> None:
    text = "# Setup\n\nUse key AKIAABCDEFGHIJKLMNOP here.\n\n# Other\n\nFine.\n"
    document = build_document(
        "D1", title="t", source="README.md", format=DocFormat.MARKDOWN, text=text, path="README.md"
    )
    setup, other = document.sections
    assert "AKIA" not in setup.sent
    assert not setup.editable
    assert other.editable
    assert [(r.path, r.kind) for r in document.redactions] == [("README.md", "AWS access key")]
    assert document.label == "README.md"
    assert document.sent_chars == len(setup.sent) + len(other.sent)
