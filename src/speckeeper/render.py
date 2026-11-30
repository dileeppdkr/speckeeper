"""Showing a check's result: plain text for a terminal, Markdown for a PR comment, or JSON."""

from __future__ import annotations

import json
import re
import textwrap
from dataclasses import dataclass
from enum import StrEnum

from speckeeper.apply import EditPlan
from speckeeper.diff import Diff
from speckeeper.docs import Document
from speckeeper.models import DriftReport, FindingKind, TokenUsage
from speckeeper.pricing import describe_usage, estimate_cost

# The first line of the PR comment, so the GitHub Action can find and update it.
COMMENT_MARKER = "<!-- speckeeper -->"


class OutputFormat(StrEnum):
    TEXT = "text"
    MARKDOWN = "markdown"
    JSON = "json"


@dataclass(frozen=True, slots=True)
class CheckResult:
    report: DriftReport
    plan: EditPlan
    documents: tuple[Document, ...]
    diff: Diff
    usage: TokenUsage | None = None


def _counts(result: CheckResult) -> str:
    findings = len(result.report.findings)
    docs = len(result.documents)
    noun = "finding" if findings == 1 else "findings"
    return f"{findings} {noun} in {docs} document{'s' if docs != 1 else ''}"


def render_text(result: CheckResult, *, applying: bool = False) -> str:
    lines = [f"Docs vs. code since {result.diff.base}: {_counts(result)}"]
    if result.report.summary:
        lines.append(textwrap.fill(result.report.summary, width=88))
    ready = {edit.finding for edit in result.plan.edits}
    for item in result.plan.located:
        finding = item.finding
        lines.append("")
        lines.append(f"[{finding.kind.label}] {item.where}")
        lines.append(
            textwrap.fill(finding.summary, 88, initial_indent="    ", subsequent_indent="    ")
        )
        if finding.evidence:
            lines.append(f"    Evidence: {finding.evidence}")
        if finding.code_fix:
            fix = f"Suggested code fix: {finding.code_fix}"
            lines.append(textwrap.fill(fix, 88, initial_indent="    ", subsequent_indent="    "))
        if finding in ready and not applying:
            lines.append("    Proposed update ready: run with --apply to review and apply it.")
    if result.plan.notes:
        lines.append("")
        lines.append("Needs a manual update:")
        lines.extend(f"  - {note}" for note in result.plan.notes)
    if result.usage is not None:
        lines.append("")
        lines.append(describe_usage(result.usage))
    return "\n".join(lines) + "\n"


def _fence(text: str) -> str:
    """A code fence longer than any run of backticks in ``text``."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def render_markdown(result: CheckResult) -> str:
    lines = [COMMENT_MARKER, "### speckeeper: docs vs. code", ""]
    lines.append(f"Compared with `{result.diff.base}`: {_counts(result)}.")
    if result.report.summary:
        lines += ["", result.report.summary]
    if result.plan.located:
        lines += ["", "| | Where | What |", "|---|---|---|"]
        for item in result.plan.located:
            what = item.finding.summary
            if item.finding.code_fix:
                what += f" **Fix:** {item.finding.code_fix}"
            if item.finding.evidence:
                what += f" ({item.finding.evidence})"
            lines.append(f"| {item.finding.kind.label} | {_cell(item.where)} | {_cell(what)} |")
    for edit in result.plan.edits:
        preview = edit.preview()
        fence = _fence(preview)
        lines += [
            "",
            f"<details><summary>Proposed update: {_cell(edit.where)}</summary>",
            "",
            f"{fence}diff",
            preview,
            fence,
            "</details>",
        ]
    if result.plan.notes:
        lines += ["", "**Needs a manual update:**"]
        lines += [f"- {note}" for note in result.plan.notes]
    if result.plan.edits:
        lines += [
            "",
            "Run `speckeeper check --apply` on the branch to review and apply the updates.",
        ]
    if result.usage is not None:
        lines += ["", f"<sub>{describe_usage(result.usage)}</sub>"]
    return "\n".join(lines) + "\n"


def render_json(result: CheckResult) -> str:
    ready = {edit.finding for edit in result.plan.edits}
    data: dict[str, object] = {
        "base": result.diff.base,
        "summary": result.report.summary,
        "documents": [
            {"id": d.id, "title": d.title, "source": d.source, "format": str(d.format)}
            for d in result.documents
        ],
        "findings": [
            {
                **item.finding.model_dump(mode="json"),
                "where": item.where,
                "can_apply": item.finding in ready,
            }
            for item in result.plan.located
        ],
        "notes": list(result.plan.notes),
        "drift": any(
            item.finding.kind is not FindingKind.CODE_MAY_BE_WRONG for item in result.plan.located
        ),
    }
    if result.usage is not None:
        data["usage"] = {
            "model": result.usage.model,
            "input_tokens": result.usage.input_tokens,
            "output_tokens": result.usage.output_tokens,
            "estimated_cost_usd": estimate_cost(result.usage),
        }
    return json.dumps(data, indent=2) + "\n"


def render(result: CheckResult, output: OutputFormat, *, applying: bool = False) -> str:
    if output is OutputFormat.MARKDOWN:
        return render_markdown(result)
    if output is OutputFormat.JSON:
        return render_json(result)
    return render_text(result, applying=applying)
