"""The report Claude returns, and what a check used."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class FindingKind(StrEnum):
    OUTDATED = "outdated"  # the document says something the code now contradicts
    MISSING = "missing"  # the code added something the document should mention
    CODE_MAY_BE_WRONG = "code_may_be_wrong"  # the document is right; the code looks like a bug

    @property
    def label(self) -> str:
        return _LABELS[self]

    @property
    def updates_document(self) -> bool:
        return self is not FindingKind.CODE_MAY_BE_WRONG


_LABELS: dict[FindingKind, str] = {
    FindingKind.OUTDATED: "Doc out of date",
    FindingKind.MISSING: "Missing from doc",
    FindingKind.CODE_MAY_BE_WRONG: "Code may be wrong",
}


class Finding(BaseModel):
    """One mismatch. Field descriptions are sent to the model as part of the schema."""

    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    section_id: str = Field(description="The id of the document section, e.g. D1.S3.")
    kind: FindingKind = Field(
        description="outdated: the document states something the changed code contradicts. "
        "missing: the change adds behavior the section should cover but doesn't. "
        "code_may_be_wrong: the document states a clear requirement and the code breaks it "
        "in a way that looks like a bug, not a decision."
    )
    summary: str = Field(
        description="One or two sentences: what the document says and what the code now "
        "does, quoting both briefly."
    )
    evidence: str = Field(description="Where the code shows it, as file:line from the diff.")
    proposed_text: str = Field(
        description="For outdated or missing in an editable section: the section's full new "
        "body, in the document's own format, without the heading. Keep everything that is "
        "still true word for word. Empty string otherwise."
    )
    code_fix: str = Field(
        description="For code_may_be_wrong: what the code should do instead. Empty string "
        "otherwise."
    )


class DriftReport(BaseModel):
    """What Claude returns. Field descriptions are sent to the model as part of the schema."""

    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    summary: str = Field(
        description="One or two sentences on how well the documents match the change."
    )
    findings: list[Finding] = Field(
        description="Every mismatch, most important first. Empty if the documents match."
    )


@dataclass(frozen=True, slots=True)
class RequestTokens:
    """What one API request used. Pricing tiers depend on each request's prompt size."""

    input_tokens: int  # uncached input
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        """The whole prompt, cached or not."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """What a check used, summed over every API call it made."""

    model: str  # the model that answered (a refusal fallback can differ from the one asked)
    input_tokens: int  # uncached input
    output_tokens: int  # includes thinking tokens, which are billed as output
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    tool_calls: int = 0
    # Each request on its own, for per-request pricing; empty means one request
    # with the totals above.
    requests: tuple[RequestTokens, ...] = ()

    def per_request(self) -> tuple[RequestTokens, ...]:
        return self.requests or (
            RequestTokens(
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
            ),
        )


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """A report plus what it cost to make."""

    report: DriftReport
    usage: TokenUsage | None = None
