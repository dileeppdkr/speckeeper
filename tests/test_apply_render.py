from __future__ import annotations

import json
from pathlib import Path

import pytest

from speckeeper.apply import (
    comment_paragraphs,
    plan_edits,
    write_confluence,
    write_markdown,
)
from speckeeper.diff import Diff
from speckeeper.docs import DocFormat, Document, build_document
from speckeeper.exceptions import ConflictError, DocError
from speckeeper.models import FindingKind
from speckeeper.render import COMMENT_MARKER, CheckResult, OutputFormat, render
from tests.fakes import USAGE, FakeSite, finding, report

SPEC = (
    "# Orders\n\nHow orders work.\n\n## Limits\n\nAn order holds at most 50 items.\n\n"
    "## Keys\n\nAKIAABCDEFGHIJKLMNOP\n"
)
PAGE = (
    "<h1>Limits</h1><p>At most 50 items.</p>"
    '<h1>Info</h1><ac:structured-macro ac:name="info"><ac:rich-text-body><p>x</p>'
    "</ac:rich-text-body></ac:structured-macro>"
)


def _markdown(text: str = SPEC) -> Document:
    return build_document(
        "D1",
        title="Orders",
        source="docs/orders.md",
        format=DocFormat.MARKDOWN,
        text=text,
        path="docs/orders.md",
    )


def _page(site: FakeSite | None = None) -> Document:
    if site is not None:
        site.add_page("7", "Orders spec", PAGE, version=3)
    return build_document(
        "D2",
        title="Orders spec",
        source="https://example.atlassian.net/wiki/pages/7",
        format=DocFormat.CONFLUENCE,
        text=PAGE,
        page_id="7",
        version=3,
    )


def test_plan_edits_and_the_reasons_some_cant_apply() -> None:
    drift = report(
        finding("D1.S2", proposed="An order holds at most 100 items."),
        finding("D1.S2", proposed="Another take."),
        finding("D1.S3", proposed="new keys"),
        finding("D1.S1", proposed=""),
        finding("D1.S1", FindingKind.MISSING, proposed="How orders work."),
        finding("D2.S1", proposed="<p>broken</b>"),
        finding("D2.S2", proposed="<p>No more macro.</p>"),
        finding("D9.S1", proposed="x"),
        finding("D2.S1", FindingKind.CODE_MAY_BE_WRONG, code_fix="Cap it at 50."),
    )
    plan = plan_edits(drift, [_markdown(), _page()])
    assert [edit.where for edit in plan.edits] == ["docs/orders.md > Limits"]
    assert plan.notes == (
        "docs/orders.md > Limits: a second change was proposed for the same section; "
        "only the first is offered.",
        "docs/orders.md > Keys: it contains a masked secret, so update it by hand.",
        "docs/orders.md > Orders: no new text was proposed, so update it by hand.",
        "docs/orders.md > Orders: the proposed text is the same as what's there.",
        "Orders spec > Limits: the proposed text isn't well-formed XHTML.",
        "Orders spec > Info: it would change or drop a Confluence macro, image or link; "
        "edit it by hand.",
        "unknown section D9.S1: Claude named a section that doesn't exist; skipped.",
    )
    assert len(plan.located) == 9


def test_previews() -> None:
    plan = plan_edits(
        report(
            finding("D1.S2", proposed="An order holds at most 100 items."),
            finding("D2.S1", proposed="<p>At most 100 items.</p>"),
        ),
        [_markdown(), _page()],
    )
    markdown, page = (edit.preview().splitlines() for edit in plan.edits)
    assert markdown[:2] == [
        "--- docs/orders.md > Limits (now)",
        "+++ docs/orders.md > Limits (proposed)",
    ]
    assert "-An order holds at most 50 items." in markdown
    assert "+An order holds at most 100 items." in markdown
    assert "-At most 50 items." in page
    assert "+At most 100 items." in page


def test_a_repeated_heading_is_dropped() -> None:
    plan = plan_edits(
        report(
            finding("D1.S2", proposed="## Limits\n\nAt most 100."),
            finding("D2.S1", proposed="<h1>Limits</h1><p>At most 100 items.</p>"),
            finding("D1.S1", proposed="## Not the heading\nText."),
        ),
        [_markdown(), _page()],
    )
    assert [edit.new_body for edit in plan.edits] == [
        "\nAt most 100.",
        "<p>At most 100 items.</p>",
        "## Not the heading\nText.",
    ]


def test_write_markdown(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    file = tmp_path / "docs" / "orders.md"
    file.write_text(SPEC)
    document = _markdown()
    plan = plan_edits(report(finding("D1.S2", proposed="At most 100.")), [document])
    assert write_markdown(tmp_path, document, plan.edits) == "Updated docs/orders.md"
    assert "## Limits\n\nAt most 100.\n\n## Keys" in file.read_text()
    with pytest.raises(ConflictError, match="changed after it was checked"):
        write_markdown(tmp_path, document, plan.edits)
    file.unlink()
    with pytest.raises(DocError, match="Could not read"):
        write_markdown(tmp_path, document, plan.edits)
    page = _page()
    with pytest.raises(DocError, match="not a file in the repository"):
        write_markdown(tmp_path, page, [])


def test_write_confluence() -> None:
    site = FakeSite()
    document = _page(site)
    plan = plan_edits(report(finding("D2.S1", proposed="<p>At most 100 items.</p>")), [document])
    client = site.client()
    done = write_confluence(client, document, plan.edits, "speckeeper: sync")
    assert done == 'Updated Confluence page "Orders spec" (now version 4)'
    assert site.pages["7"]["storage"] == PAGE.replace("50", "100")
    with pytest.raises(ConflictError, match="saved by someone"):
        write_confluence(client, document, plan.edits, "again")
    with pytest.raises(DocError, match="not a Confluence page"):
        write_confluence(client, _markdown(), [], "m")


def test_comment_paragraphs() -> None:
    plan = plan_edits(
        report(
            finding("D1.S2", proposed="At most 100."),
            finding("D1.S1", FindingKind.CODE_MAY_BE_WRONG, code_fix="Return 201."),
        ),
        [_markdown()],
    )
    paragraphs = comment_paragraphs(
        plan, base="main", branch="feature/x", written=["Updated docs/orders.md"]
    )
    assert paragraphs == [
        "speckeeper checked the docs against branch feature/x (compared with main).",
        "Doc out of date: docs/orders.md > Limits. The doc says 50; the code now allows 100.",
        "Code may be wrong: docs/orders.md > Orders. The doc says 50; the code now allows 100. "
        "Suggested code fix: Return 201.",
        "Updated docs/orders.md",
    ]
    assert comment_paragraphs(plan, base="main", branch=None, written=[])[0].startswith(
        "speckeeper checked the docs against this change"
    )


def _result(*findings: object, usage: bool = True) -> CheckResult:
    drift = report(*findings)  # type: ignore[arg-type]
    documents = (_markdown(),)
    return CheckResult(
        drift,
        plan_edits(drift, documents),
        documents,
        Diff(text="+x\n", base="main", original_chars=3),
        USAGE if usage else None,
    )


def test_render_text() -> None:
    result = _result(
        finding("D1.S2", proposed="At most 100."),
        finding("D1.S1", FindingKind.CODE_MAY_BE_WRONG, code_fix="Return 201."),
        finding("D1.S3", proposed="keys"),
    )
    text = render(result, OutputFormat.TEXT)
    assert text.startswith("Docs vs. code since main: 3 findings in 1 document\n")
    assert "[Doc out of date] docs/orders.md > Limits" in text
    assert "    Evidence: app/orders.py:3" in text
    assert "Proposed update ready: run with --apply" in text
    assert "Suggested code fix: Return 201." in text
    assert "Needs a manual update:\n  - docs/orders.md > Keys: it contains a masked secret" in text
    assert "Cost: about $" in text
    assert "Proposed update ready" not in render(result, OutputFormat.TEXT, applying=True)


def test_render_markdown() -> None:
    result = _result(
        finding("D1.S2", proposed="At most ``` 100 | items.", summary="Says 50 | now 100."),
        finding("D1.S1", FindingKind.CODE_MAY_BE_WRONG, code_fix="Return 201."),
        usage=False,
    )
    markdown = render(result, OutputFormat.MARKDOWN)
    assert markdown.startswith(f"{COMMENT_MARKER}\n### speckeeper: docs vs. code\n")
    assert (
        "| Doc out of date | docs/orders.md > Limits | Says 50 \\| now 100. (app/orders.py:3) |"
        in markdown
    )
    assert "**Fix:** Return 201." in markdown
    assert "<details><summary>Proposed update: docs/orders.md > Limits</summary>" in markdown
    assert "\n````diff\n" in markdown  # longer than the ``` inside the preview
    assert "Run `speckeeper check --apply`" in markdown
    assert "<sub>" not in markdown


def test_render_markdown_when_clean() -> None:
    markdown = render(_result(), OutputFormat.MARKDOWN)
    assert "0 findings in 1 document" in markdown
    assert "| |" not in markdown


def test_render_json() -> None:
    result = _result(
        finding("D1.S2", proposed="At most 100."),
        finding("D1.S1", FindingKind.CODE_MAY_BE_WRONG, code_fix="Return 201."),
    )
    data = json.loads(render(result, OutputFormat.JSON))
    assert data["base"] == "main"
    assert data["drift"] is True
    assert data["documents"] == [
        {"id": "D1", "title": "Orders", "source": "docs/orders.md", "format": "markdown"}
    ]
    assert [(f["kind"], f["can_apply"]) for f in data["findings"]] == [
        ("outdated", True),
        ("code_may_be_wrong", False),
    ]
    assert data["usage"]["model"] == "claude-sonnet-5-5"
    clean = json.loads(render(_result(usage=False), OutputFormat.JSON))
    assert clean["drift"] is False
    assert "usage" not in clean
