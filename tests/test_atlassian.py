from __future__ import annotations

import json

import httpx2
import pytest

from speckeeper.atlassian import (
    AtlassianClient,
    PageRef,
    adf_document,
    adf_links,
    adf_text,
    find_issue_key,
    normalize_site,
    parse_page_url,
)
from speckeeper.exceptions import AtlassianError, ConfigError, ConflictError
from tests.fakes import SITE, FakeSite


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("feature/PROJ-123-add-limits", "PROJ-123"),
        ("proj-42_fix", "PROJ-42"),
        ("PROJ-7: Raise the order limit", "PROJ-7"),
        ("main", None),
        ("v2-0", None),
        ("", None),
    ],
)
def test_find_issue_key(text: str, key: str | None) -> None:
    assert find_issue_key(text) == key


@pytest.mark.parametrize(
    ("url", "ref"),
    [
        (f"{SITE}/wiki/spaces/ENG/pages/12345/Orders+Spec", PageRef(SITE, "12345")),
        (f"{SITE}/wiki/spaces/ENG/pages/edit-v2/12345", PageRef(SITE, "12345")),
        (f"{SITE}/wiki/pages/viewpage.action?pageId=987&x=1", PageRef(SITE, "987")),
        ("https://EXAMPLE.atlassian.net/wiki/pages/5", PageRef(SITE, "5")),
        (f"{SITE}/wiki/x/AbCd", None),
        ("http://example.atlassian.net/wiki/pages/5", None),
        ("not a url", None),
    ],
)
def test_parse_page_url(url: str, ref: PageRef | None) -> None:
    assert parse_page_url(url) == ref


def test_normalize_site() -> None:
    assert normalize_site("https://Example.atlassian.net/wiki/") == SITE
    with pytest.raises(ConfigError):
        normalize_site("example.atlassian.net")


def test_from_env_needs_site_email_and_token() -> None:
    env = {"ATLASSIAN_EMAIL": "a@b.c", "ATLASSIAN_API_TOKEN": "t"}
    assert AtlassianClient.from_env(None, env) is None
    assert AtlassianClient.from_env(SITE, {"ATLASSIAN_EMAIL": "a@b.c"}) is None
    client = AtlassianClient.from_env(SITE, env)
    assert client is not None
    assert client.site == SITE
    client.close()


def test_get_and_update_page() -> None:
    site = FakeSite()
    site.add_page("12", "Orders spec", "<p>old</p>", version=4)
    client = site.client()
    page = client.get_page("12")
    assert (page.title, page.version, page.storage) == ("Orders spec", 4, "<p>old</p>")
    assert page.url == f"{SITE}/wiki/spaces/ENG/pages/12/x"
    assert client.update_page(page, "<p>new</p>", "speckeeper: sync") == 5
    assert site.pages["12"]["storage"] == "<p>new</p>"
    assert site.pages["12"]["message"] == "speckeeper: sync"
    auth = site.requests[0].headers["Authorization"]
    assert auth.startswith("Basic ")


def test_update_conflict() -> None:
    site = FakeSite()
    site.add_page("12", "Orders spec", "<p>old</p>", version=4)
    client = site.client()
    page = client.get_page("12")
    site.pages["12"]["version"] = 5  # someone else saved meanwhile
    with pytest.raises(ConflictError, match="changed while speckeeper was working"):
        client.update_page(page, "<p>new</p>", "m")


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "refused access"), (404, "was not found"), (500, "answered 500"), (302, "answered")],
)
def test_http_errors(status: int, message: str) -> None:
    site = FakeSite(status_override=status)
    with pytest.raises(AtlassianError, match=message):
        site.client().get_page("12")


def test_network_errors() -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("boom", request=request)

    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    for handler, message in ((fail, "Could not reach"), (slow, "timed out")):
        client = AtlassianClient(SITE, "e", "t", transport=httpx2.MockTransport(handler))
        with pytest.raises(AtlassianError, match=message):
            client.get_page("1")


def test_bad_replies() -> None:
    def not_json(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="<html>")

    def wrong_shape(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"id": "1"})

    for handler, message in ((not_json, "not JSON"), (wrong_shape, "Unexpected reply")):
        client = AtlassianClient(SITE, "e", "t", transport=httpx2.MockTransport(handler))
        with pytest.raises(AtlassianError, match=message):
            client.get_page("1")


def test_ids_are_checked_before_use() -> None:
    client = FakeSite().client()
    with pytest.raises(ConfigError):
        client.get_page("12/../../admin")
    with pytest.raises(ConfigError):
        client.get_issue("../PROJ-1")


def test_get_issue_collects_links() -> None:
    site = FakeSite()
    description = {
        "type": "doc",
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "Spec: "},
                    {"type": "inlineCard", "attrs": {"url": f"{SITE}/wiki/spaces/E/pages/1/A"}},
                    {"type": "hardBreak"},
                    {
                        "type": "text",
                        "text": "design",
                        "marks": [{"type": "link", "attrs": {"href": f"{SITE}/wiki/pages/2"}}],
                    },
                ],
            },
            {"type": "paragraph", "content": [{"type": "text", "text": "see https://x.io/d"}]},
        ],
    }
    site.issues["PROJ-7"] = {"summary": "Bigger orders", "description": description}
    site.remote_links["PROJ-7"] = [{"object": {"url": f"{SITE}/wiki/pages/3"}}, {"object": {}}]
    issue = site.client().get_issue("proj-7")
    assert issue is not None
    assert issue.key == "PROJ-7"
    assert issue.summary == "Bigger orders"
    assert issue.description == f"Spec: {SITE}/wiki/spaces/E/pages/1/A\ndesign\nsee https://x.io/d"
    assert issue.links == (
        f"{SITE}/wiki/spaces/E/pages/1/A",
        f"{SITE}/wiki/pages/2",
        "https://x.io/d",
        f"{SITE}/wiki/pages/3",
    )
    assert issue.url == f"{SITE}/browse/PROJ-7"


def test_missing_issue_is_none() -> None:
    assert FakeSite().client().get_issue("PROJ-1") is None


def test_add_comment_sends_adf() -> None:
    site = FakeSite()
    site.client().add_comment("PROJ-7", ["First.", "", "Second."])
    body = site.comments["PROJ-7"][0]["body"]
    assert body["type"] == "doc"
    assert [p["content"][0]["text"] for p in body["content"]] == ["First.", "Second."]
    assert json.loads(site.requests[0].content) == {"body": adf_document(["First.", "Second."])}


def test_adf_helpers_ignore_odd_values() -> None:
    assert adf_text(None) == ""
    assert adf_text([{"type": "text", "text": "a"}, "junk"]) == "a"
    assert list(adf_links({"marks": ["junk"], "attrs": {"url": 3}})) == []
