"""Find the documents to check and read them: Markdown files in the repository,
Confluence pages given by URL, and the pages linked from the Jira issue."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from speckeeper.atlassian import AtlassianClient, Issue, PageRef, parse_page_url
from speckeeper.docs import DocFormat, Document, build_document, markdown_title
from speckeeper.exceptions import ConfigError
from speckeeper.git import GitClient
from speckeeper.redact import Redaction, redact_file

logger = logging.getLogger(__name__)

_ATLASSIAN_HELP = "set ATLASSIAN_SITE, ATLASSIAN_EMAIL and ATLASSIAN_API_TOKEN"


def is_url(spec: str) -> bool:
    return spec.strip().lower().startswith(("https://", "http://"))


@dataclass(frozen=True, slots=True)
class IssueContext:
    """The Jira issue the branch is for, as sent to Claude (secrets masked)."""

    issue: Issue
    sent: str
    redactions: tuple[Redaction, ...] = ()


@dataclass(frozen=True, slots=True)
class Sources:
    documents: tuple[Document, ...]
    issue: IssueContext | None = None
    warnings: tuple[str, ...] = ()

    @property
    def redactions(self) -> tuple[Redaction, ...]:
        found = [r for document in self.documents for r in document.redactions]
        return (*found, *(self.issue.redactions if self.issue else ()))


class DocumentCollector:
    """Reads documents in a fixed order (Jira-linked pages, then pages, then local
    files) until the size budget for documents is used up."""

    def __init__(
        self,
        git: GitClient,
        root: Path,
        atlassian: AtlassianClient | None,
        *,
        max_chars: int,
    ) -> None:
        self._git = git
        self._root = root
        self._atlassian = atlassian
        self._max_chars = max_chars

    def local_paths(self, specs: Sequence[str]) -> list[str]:
        """Tracked files matching the non-URL specs (paths or globs), in order."""
        globs = [spec for spec in specs if not is_url(spec)]
        return list(dict.fromkeys(self._git.ls_files(globs)))

    def collect(
        self, *, local_paths: Sequence[str], page_urls: Sequence[str], issue_key: str | None
    ) -> Sources:
        warnings: list[str] = []
        issue = self._issue(issue_key, warnings) if issue_key else None
        refs = self._page_refs(issue, page_urls, warnings)
        documents: list[Document] = []
        used = 0

        def add(document: Document) -> None:
            nonlocal used
            if used + document.sent_chars > self._max_chars:
                warnings.append(
                    f"Skipped {document.label}: the documents would pass the "
                    f"{self._max_chars:,}-character limit (--max-doc-chars)."
                )
                return
            used += document.sent_chars
            documents.append(document)

        atlassian = self._atlassian
        for ref in refs:
            if atlassian is None:  # never: refs are only kept when it is set up
                break
            page = atlassian.get_page(ref.page_id)
            add(
                build_document(
                    f"D{len(documents) + 1}",
                    title=page.title,
                    source=page.url,
                    format=DocFormat.CONFLUENCE,
                    text=page.storage,
                    page_id=page.page_id,
                    version=page.version,
                )
            )
        for path in local_paths:
            try:
                text = (self._root / path).read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                warnings.append(f"Skipped {path}: could not read it as UTF-8 text ({exc}).")
                continue
            add(
                build_document(
                    f"D{len(documents) + 1}",
                    title=markdown_title(text, path),
                    source=path,
                    format=DocFormat.MARKDOWN,
                    text=text,
                    path=path,
                )
            )
        context = None
        if issue is not None:
            sent, found = redact_file(issue.key, f"{issue.summary}\n\n{issue.description}")
            context = IssueContext(issue, sent.strip(), found)
        return Sources(tuple(documents), context, tuple(warnings))

    def _issue(self, key: str, warnings: list[str]) -> Issue | None:
        if self._atlassian is None:
            warnings.append(f"Skipped Jira issue {key}: {_ATLASSIAN_HELP} to use it.")
            return None
        issue = self._atlassian.get_issue(key)
        if issue is None:
            warnings.append(f"Skipped Jira issue {key}: not found on {self._atlassian.site}.")
        return issue

    def _page_refs(
        self, issue: Issue | None, page_urls: Sequence[str], warnings: list[str]
    ) -> list[PageRef]:
        refs: list[PageRef] = []
        for url in issue.links if issue else ():
            ref = parse_page_url(url)
            # Links in an issue can point anywhere: only follow ones on our own site.
            if ref and self._atlassian and self._atlassian.owns(ref):
                refs.append(ref)
        for url in page_urls:
            ref = parse_page_url(url)
            if ref is None:
                raise ConfigError(f"Not a Confluence page link: {url}")
            if self._atlassian is None:
                warnings.append(f"Skipped {url}: {_ATLASSIAN_HELP} to read Confluence pages.")
            elif not self._atlassian.owns(ref):
                warnings.append(
                    f"Skipped {url}: it isn't on {self._atlassian.site}, and your Atlassian "
                    "credentials are only sent there."
                )
            else:
                refs.append(ref)
        return list(dict.fromkeys(refs))
