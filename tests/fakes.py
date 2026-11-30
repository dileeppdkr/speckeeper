"""Test doubles: a fake Claude checker and a fake Atlassian Cloud site."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx2

from speckeeper.atlassian import AtlassianClient
from speckeeper.models import CheckOutcome, DriftReport, Finding, FindingKind, TokenUsage

SITE = "https://example.atlassian.net"
USAGE = TokenUsage(model="claude-sonnet-5-5", input_tokens=20_000, output_tokens=1_500)


def finding(
    section_id: str,
    kind: FindingKind = FindingKind.OUTDATED,
    *,
    proposed: str = "",
    summary: str = "The doc says 50; the code now allows 100.",
    code_fix: str = "",
) -> Finding:
    return Finding(
        section_id=section_id,
        kind=kind,
        summary=summary,
        evidence="app/orders.py:3",
        proposed_text=proposed,
        code_fix=code_fix,
    )


def report(*findings: Finding, summary: str = "One limit changed.") -> DriftReport:
    return DriftReport(summary=summary, findings=list(findings))


class FakeChecker:
    """Returns a canned report and remembers the prompts it was given."""

    def __init__(self, result: DriftReport) -> None:
        self.result = result
        self.prompts: list[tuple[str, str]] = []

    def check(self, system: str, user: str) -> CheckOutcome:
        self.prompts.append((system, user))
        return CheckOutcome(self.result, USAGE)


@dataclass
class FakeSite:
    """Just enough of the Confluence and Jira Cloud REST APIs for the tests."""

    pages: dict[str, dict[str, Any]] = field(default_factory=dict)
    issues: dict[str, dict[str, Any]] = field(default_factory=dict)
    remote_links: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    comments: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)
    status_override: int | None = None

    def add_page(self, page_id: str, title: str, storage: str, version: int = 3) -> None:
        self.pages[page_id] = {"title": title, "storage": storage, "version": version}

    def client(self) -> AtlassianClient:
        return AtlassianClient(
            SITE, "dev@example.com", "token", transport=httpx2.MockTransport(self.handle)
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.status_override is not None:
            return httpx2.Response(self.status_override, json={"message": "nope"})
        path = request.url.path
        if match := re.fullmatch(r"/wiki/api/v2/pages/(\d+)", path):
            return self._page(request, match.group(1))
        if match := re.fullmatch(r"/rest/api/3/issue/([A-Z0-9_]+-\d+)", path):
            issue = self.issues.get(match.group(1))
            if issue is None:
                return httpx2.Response(404, json={"errorMessages": ["Issue does not exist"]})
            return httpx2.Response(200, json={"key": match.group(1), "fields": issue})
        if match := re.fullmatch(r"/rest/api/3/issue/([A-Z0-9_]+-\d+)/remotelink", path):
            return httpx2.Response(200, json=self.remote_links.get(match.group(1), []))
        if match := re.fullmatch(r"/rest/api/3/issue/([A-Z0-9_]+-\d+)/comment", path):
            body = json.loads(request.content)
            self.comments.setdefault(match.group(1), []).append(body)
            return httpx2.Response(201, json={"id": "1"})
        return httpx2.Response(404, json={"message": "no such endpoint"})

    def _page(self, request: httpx2.Request, page_id: str) -> httpx2.Response:
        page = self.pages.get(page_id)
        if page is None:
            return httpx2.Response(404, json={"message": "not found"})
        if request.method == "PUT":
            body = json.loads(request.content)
            if body["version"]["number"] != page["version"] + 1:
                return httpx2.Response(409, json={"message": "version conflict"})
            page.update(
                storage=body["body"]["value"],
                version=body["version"]["number"],
                message=body["version"]["message"],
            )
        return httpx2.Response(
            200,
            json={
                "id": page_id,
                "title": page["title"],
                "version": {"number": page["version"]},
                "body": {"storage": {"value": page["storage"], "representation": "storage"}},
                "_links": {"base": f"{SITE}/wiki", "webui": f"/spaces/ENG/pages/{page_id}/x"},
            },
        )
