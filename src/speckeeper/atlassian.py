"""Confluence pages and Jira issues, through Atlassian Cloud's REST APIs.

Credentials (an Atlassian account email and API token) are only ever sent to the
one configured site. Links found in a Jira issue that point anywhere else are
ignored, so a planted link can't collect them.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx2

from speckeeper.exceptions import AtlassianError, ConfigError, ConflictError

logger = logging.getLogger(__name__)

ENV_EMAIL = "ATLASSIAN_EMAIL"
ENV_API_TOKEN = "ATLASSIAN_API_TOKEN"  # noqa: S105 - the variable's name, not a secret

_ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
# A key inside free text such as a branch name: feature/PROJ-123-add-limits.
_ISSUE_KEY_IN_TEXT = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*)(?![0-9])")
_PAGE_IN_PATH = re.compile(r"/wiki/(?:spaces/[^/]+/)?pages/(?:edit-v2/)?(\d+)(?:/|$)")
_PAGE_IN_QUERY = re.compile(r"(?:^|&)pageId=(\d+)(?:&|$)")
_URL_IN_TEXT = re.compile(r"https://[^\s\"'<>()\[\]]+")
_ADF_BLOCKS = frozenset(
    {"paragraph", "heading", "listItem", "codeBlock", "blockquote", "tableRow", "rule"}
)


def find_issue_key(text: str) -> str | None:
    """The first thing in ``text`` that looks like a Jira issue key, upper-cased."""
    match = _ISSUE_KEY_IN_TEXT.search(text)
    return match.group(1).upper() if match else None


def normalize_site(site: str) -> str:
    """``https://your-site.atlassian.net``, from anything starting with that."""
    parts = urlsplit(site.strip())
    if parts.scheme != "https" or not parts.netloc:
        raise ConfigError(f"Atlassian site must be an https:// URL, got {site!r}.")
    return f"https://{parts.netloc.lower()}"


@dataclass(frozen=True, slots=True)
class PageRef:
    site: str
    page_id: str


def parse_page_url(url: str) -> PageRef | None:
    """The site and page id of a Confluence page link, or None if it isn't one."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.netloc:
        return None
    match = _PAGE_IN_PATH.search(parts.path) or _PAGE_IN_QUERY.search(parts.query)
    return PageRef(f"https://{parts.netloc.lower()}", match.group(1)) if match else None


@dataclass(frozen=True, slots=True)
class Page:
    page_id: str
    title: str
    version: int
    storage: str  # the body in Confluence storage format
    url: str


@dataclass(frozen=True, slots=True)
class Issue:
    key: str
    summary: str
    description: str  # plain text
    links: tuple[str, ...]  # every https link in the description and the issue's web links
    url: str


class AtlassianClient:
    """One Atlassian Cloud site, with one account's email and API token."""

    def __init__(
        self,
        site: str,
        email: str,
        api_token: str,
        *,
        transport: httpx2.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.site = normalize_site(site)
        self._http = httpx2.Client(
            base_url=self.site,
            auth=httpx2.BasicAuth(email, api_token),
            headers={"Accept": "application/json"},
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    @classmethod
    def from_env(cls, site: str | None, env: Mapping[str, str]) -> AtlassianClient | None:
        """A client when the site, email and token are all set; otherwise None."""
        email = env.get(ENV_EMAIL, "").strip()
        token = env.get(ENV_API_TOKEN, "").strip()
        if not (site and email and token):
            return None
        return cls(site, email, token)

    def close(self) -> None:
        self._http.close()

    def owns(self, ref: PageRef) -> bool:
        return ref.site == self.site

    # ------------------------------------------------------------ Confluence

    def get_page(self, page_id: str) -> Page:
        page_id = _check_page_id(page_id)
        data = self._json(
            "GET",
            f"/wiki/api/v2/pages/{page_id}",
            what=f"Confluence page {page_id}",
            params={"body-format": "storage"},
        )
        try:
            links = data.get("_links") or {}
            webui = links.get("webui") or f"/pages/{page_id}"
            return Page(
                page_id=str(data["id"]),
                title=str(data["title"]),
                version=int(data["version"]["number"]),
                storage=str(data["body"]["storage"]["value"]),
                url=f"{links.get('base') or self.site + '/wiki'}{webui}",
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AtlassianError(f"Unexpected reply for Confluence page {page_id}.") from exc

    def update_page(self, page: Page, storage: str, message: str) -> int:
        """Save ``storage`` as the page's next version. Returns the new version number.
        Fails with :class:`ConflictError` if someone saved the page in the meantime."""
        data = self._json(
            "PUT",
            f"/wiki/api/v2/pages/{_check_page_id(page.page_id)}",
            what=f'Confluence page "{page.title}"',
            json={
                "id": page.page_id,
                "status": "current",
                "title": page.title,
                "body": {"representation": "storage", "value": storage},
                "version": {"number": page.version + 1, "message": message},
            },
        )
        try:
            return int(data["version"]["number"])
        except (KeyError, TypeError, ValueError):
            return page.version + 1

    # ------------------------------------------------------------ Jira

    def get_issue(self, key: str) -> Issue | None:
        """The issue, or None if it doesn't exist (or this account can't see it)."""
        key = _check_issue_key(key)
        response = self._request(
            "GET",
            f"/rest/api/3/issue/{key}",
            what=f"Jira issue {key}",
            params={"fields": "summary,description"},
            allow_missing=True,
        )
        if response is None:
            return None
        data = _decode(response, f"Jira issue {key}")
        fields = data.get("fields") or {}
        description = fields.get("description")
        text = adf_text(description) if isinstance(description, dict) else str(description or "")
        links = [*adf_links(description), *_URL_IN_TEXT.findall(text)]
        remote = self._json("GET", f"/rest/api/3/issue/{key}/remotelink", what=f"Links of {key}")
        for item in remote if isinstance(remote, list) else []:
            url = (item.get("object") or {}).get("url") if isinstance(item, dict) else None
            if isinstance(url, str):
                links.append(url)
        return Issue(
            key=key,
            summary=str(fields.get("summary") or ""),
            description=text,
            links=tuple(dict.fromkeys(links)),
            url=f"{self.site}/browse/{key}",
        )

    def add_comment(self, key: str, paragraphs: list[str]) -> None:
        key = _check_issue_key(key)
        self._json(
            "POST",
            f"/rest/api/3/issue/{key}/comment",
            what=f"Comment on {key}",
            json={"body": adf_document(paragraphs)},
        )

    # ------------------------------------------------------------ HTTP

    def _json(self, method: str, path: str, *, what: str, **kwargs: Any) -> Any:
        response = self._request(method, path, what=what, **kwargs)
        if response is None:  # only when allow_missing is set
            raise AtlassianError(f"{what} was not found on {self.site}.")
        return _decode(response, what)

    def _request(
        self, method: str, path: str, *, what: str, allow_missing: bool = False, **kwargs: Any
    ) -> httpx2.Response | None:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx2.TimeoutException as exc:
            raise AtlassianError(f"{what}: {self.site} timed out.") from exc
        except httpx2.RequestError as exc:
            raise AtlassianError(f"Could not reach {self.site}: {exc}") from exc
        status = response.status_code
        logger.info("%s %s -> %s", method, path, status)
        if status == 404 and allow_missing:
            return None
        if status in (401, 403):
            raise AtlassianError(
                f"{what}: {self.site} refused access ({status}). Check {ENV_EMAIL} and "
                f"{ENV_API_TOKEN}, and that the account can see it."
            )
        if status == 404:
            raise AtlassianError(
                f"{what} was not found on {self.site}, or this account can't see it."
            )
        if status == 409:
            raise ConflictError(f"{what} changed while speckeeper was working. Run it again.")
        if status >= 300:
            raise AtlassianError(f"{what}: {self.site} answered {status}. {_error_text(response)}")
        return response


def _decode(response: httpx2.Response, what: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise AtlassianError(f"{what}: the reply was not JSON.") from exc


def _error_text(response: httpx2.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return ""
    if isinstance(data, dict):
        messages = data.get("errorMessages") or data.get("errors") or data.get("message")
        return str(messages)[:300] if messages else ""
    return ""


def _check_issue_key(key: str) -> str:
    key = key.strip().upper()
    if not _ISSUE_KEY.match(key):
        raise ConfigError(f"{key!r} doesn't look like a Jira issue key (e.g. PROJ-123).")
    return key


def _check_page_id(page_id: str) -> str:
    if not page_id.isdigit():
        raise ConfigError(f"{page_id!r} isn't a Confluence page id.")
    return page_id


# ---------------------------------------------------------------- Atlassian Document Format


def adf_text(node: Any) -> str:
    """Plain text of a Jira rich-text (ADF) value, one block per line."""
    parts: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
            return
        if not isinstance(value, dict):
            return
        kind = value.get("type")
        if kind == "text":
            parts.append(str(value.get("text", "")))
        elif kind == "hardBreak":
            parts.append("\n")
        elif kind in ("inlineCard", "blockCard"):
            parts.append(str((value.get("attrs") or {}).get("url", "")))
        walk(value.get("content"))
        if kind in _ADF_BLOCKS:
            parts.append("\n")

    walk(node)
    lines = [line.rstrip() for line in "".join(parts).splitlines()]
    return "\n".join(line for line in lines if line).strip()


def adf_links(node: Any) -> Iterator[str]:
    """Every link target in an ADF value: smart links and linked text."""
    if isinstance(node, list):
        for item in node:
            yield from adf_links(item)
    elif isinstance(node, dict):
        attrs = node.get("attrs") or {}
        for key in ("url", "href"):
            if isinstance(attrs.get(key), str):
                yield attrs[key]
        for mark in node.get("marks") or []:
            href = (mark.get("attrs") or {}).get("href") if isinstance(mark, dict) else None
            if isinstance(href, str):
                yield href
        yield from adf_links(node.get("content"))


def adf_document(paragraphs: list[str]) -> dict[str, Any]:
    """An ADF document with one paragraph per string (blank strings are skipped)."""
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": text}]}
            for text in paragraphs
            if text.strip()
        ],
    }
