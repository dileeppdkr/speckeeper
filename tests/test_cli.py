from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from speckeeper.atlassian import AtlassianClient
from speckeeper.checker import Checker
from speckeeper.cli import Runtime, _resolve_base, main
from speckeeper.exceptions import ConfigError
from speckeeper.models import DriftReport, FindingKind
from speckeeper.render import COMMENT_MARKER
from tests.conftest import commit, git
from tests.fakes import SITE, FakeChecker, FakeSite, finding, report

LIMITS_UPDATE = finding("D1.S2", proposed="An order holds at most 100 items.")


@dataclass
class Run:
    code: int
    stdout: str
    stderr: str
    checker: FakeChecker

    @property
    def prompt(self) -> str:
        return self.checker.prompts[0][1]


def _run(
    repo: Path,
    *args: str,
    result: DriftReport | None = None,
    site: FakeSite | None = None,
    env: Mapping[str, str] | None = None,
    answers: str = "",
    interactive: bool = True,
) -> Run:
    checker = FakeChecker(result if result is not None else report(LIMITS_UPDATE))

    def atlassian(site_url: str | None, _env: Mapping[str, str]) -> AtlassianClient | None:
        return site.client() if site and site_url else None

    stdout, stderr = io.StringIO(), io.StringIO()
    runtime = Runtime(
        stdin=io.StringIO(answers),
        stdout=stdout,
        stderr=stderr,
        environ=dict(env or {}),
        cwd=repo,
        checker_factory=lambda _settings: checker,
        atlassian_factory=atlassian,
        interactive=interactive,
    )
    code = main(["check", *args], runtime)
    return Run(code, stdout.getvalue(), stderr.getvalue(), checker)


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    logging.getLogger().handlers.clear()


def test_reports_drift(feature_branch: Path) -> None:
    run = _run(feature_branch)
    assert run.code == 0
    assert "Checking 1 document against the changes since main with claude-sonnet-5-5" in run.stderr
    assert "[Doc out of date] docs/orders.md > Limits" in run.stdout
    assert "Proposed update ready: run with --apply" in run.stdout
    assert "+MAX_ITEMS = 100" in run.prompt
    assert '<sk_section id="D1.S2" heading="Limits" editable="true">' in run.prompt
    assert "diff --git a/docs/orders.md" not in run.prompt  # docs travel whole, not as diff


def test_apply_after_yes(feature_branch: Path) -> None:
    run = _run(feature_branch, "--apply", answers="y\n")
    assert run.code == 0
    assert "[1/1] Doc out of date: docs/orders.md > Limits" in run.stderr
    assert "+An order holds at most 100 items." in run.stderr
    assert "Updated docs/orders.md" in run.stderr
    assert "at most 100 items" in (feature_branch / "docs/orders.md").read_text()
    assert "Proposed update ready" not in run.stdout


@pytest.mark.parametrize("answer", ["n\n", "q\n", "", "maybe\n"])
def test_apply_declined(feature_branch: Path, answer: str) -> None:
    run = _run(feature_branch, "--apply", answers=answer)
    assert run.code == 0
    assert "at most 50 items" in (feature_branch / "docs/orders.md").read_text()


def test_apply_all_the_rest(feature_branch: Path) -> None:
    result = report(LIMITS_UPDATE, finding("D1.S3", proposed="POST /orders returns 202."))
    run = _run(feature_branch, "--apply", result=result, answers="a\n")
    text = (feature_branch / "docs/orders.md").read_text()
    assert "at most 100 items" in text
    assert "returns 202" in text
    assert run.stderr.count("Apply this update?") == 1


def test_apply_without_a_terminal(feature_branch: Path) -> None:
    run = _run(feature_branch, "--apply", interactive=False)
    assert "no terminal to ask in" in run.stderr
    assert "at most 50 items" in (feature_branch / "docs/orders.md").read_text()
    run = _run(feature_branch, "--apply", "--yes", interactive=False)
    assert "at most 100 items" in (feature_branch / "docs/orders.md").read_text()


def test_apply_with_nothing_to_apply(feature_branch: Path) -> None:
    run = _run(feature_branch, "--apply", result=report())
    assert "Nothing to apply." in run.stderr


def test_apply_reports_a_failed_write(feature_branch: Path) -> None:
    (feature_branch / "docs/orders.md").chmod(0o444)
    try:
        run = _run(feature_branch, "--apply", "--yes")
    finally:
        (feature_branch / "docs/orders.md").chmod(0o644)
    assert run.code == 1
    assert "Not updated: Could not write docs/orders.md" in run.stderr


def test_fail_on_drift(feature_branch: Path) -> None:
    assert _run(feature_branch, "--fail-on-drift").code == 4
    assert _run(feature_branch, "--fail-on-drift", result=report()).code == 0


def test_markdown_and_json_formats(feature_branch: Path) -> None:
    markdown = _run(feature_branch, "--format", "markdown").stdout
    assert markdown.startswith(COMMENT_MARKER)
    assert "```diff" in markdown
    data = json.loads(_run(feature_branch, "--format", "json").stdout)
    assert data["findings"][0]["can_apply"] is True


def test_nothing_to_check(git_repo: Path, feature_branch: Path) -> None:
    git(git_repo, "checkout", "--quiet", "main")
    run = _run(git_repo)
    assert run.code == 3
    assert "No code changes since main" in run.stderr
    git(git_repo, "checkout", "--quiet", "feature/PROJ-7-bigger-orders")
    run = _run(feature_branch, "--doc", "missing.md")
    assert run.code == 3
    assert "No documents to check" in run.stderr


def test_not_a_repository(tmp_path: Path) -> None:
    run = _run(tmp_path)
    assert run.code == 2
    assert "Not inside a git repository" in run.stderr


def test_bad_flags_and_config(feature_branch: Path) -> None:
    (feature_branch / ".speckeeper.toml").write_text("nope = 1\n")
    run = _run(feature_branch)
    assert run.code == 2
    assert "Unknown setting 'nope'" in run.stderr
    with pytest.raises(SystemExit):
        main(["check", "--max-tokens", "0"], Runtime(stderr=io.StringIO()))
    with pytest.raises(SystemExit):
        main(["check", "--max-tokens", "lots"], Runtime(stderr=io.StringIO()))


def test_config_docs_excludes_and_flags(feature_branch: Path) -> None:
    (feature_branch / ".speckeeper.toml").write_text(
        'docs = ["docs/*.md"]\nexclude = ["app/legacy"]\n'
    )
    commit(feature_branch, {"app/legacy/old.py": "x = 1\n", "app/new.py": "y = 2\n"})
    run = _run(
        feature_branch,
        "-x",
        "app/new.py",
        "--model",
        "claude-opus-5-5",
        "--effort",
        "high",
        "--no-default-excludes",
    )
    assert "with claude-opus-5-5" in run.stderr
    assert "app/legacy/old.py" not in run.prompt
    assert "app/new.py" not in run.prompt
    assert "+MAX_ITEMS = 100" in run.prompt


def test_confluence_page_from_jira_issue(feature_branch: Path) -> None:
    site = FakeSite()
    site.add_page("1", "Orders spec", "<h1>Limits</h1><p>At most 50 items.</p>", version=3)
    site.issues["PROJ-7"] = {"summary": "Bigger orders", "description": None}
    site.remote_links["PROJ-7"] = [{"object": {"url": f"{SITE}/wiki/spaces/E/pages/1/Orders"}}]
    result = report(
        finding("D1.S1", proposed="<p>At most 100 items.</p>"),
        finding("D2.S3", FindingKind.CODE_MAY_BE_WRONG, code_fix="Return 201."),
    )
    run = _run(
        feature_branch,
        "--apply",
        result=result,
        site=site,
        env={"ATLASSIAN_SITE": SITE},
        answers="y\ny\n",
    )
    assert run.code == 0, run.stderr
    assert '<sk_issue key="PROJ-7">\nBigger orders\n</sk_issue>' in run.prompt
    assert "Checking 2 documents" in run.stderr
    assert 'Updated Confluence page "Orders spec" (now version 4)' in run.stderr
    assert site.pages["1"]["storage"] == "<h1>Limits</h1><p>At most 100 items.</p>"
    assert site.pages["1"]["message"] == (
        "speckeeper: match the code in feature/PROJ-7-bigger-orders"
    )
    (comment,) = site.comments["PROJ-7"]
    texts = [p["content"][0]["text"] for p in comment["body"]["content"]]
    assert texts[0].startswith("speckeeper checked the docs against branch feature/PROJ-7")
    assert texts[-1] == 'Updated Confluence page "Orders spec" (now version 4)'
    assert f"Commented on {SITE}/browse/PROJ-7" in run.stderr


def test_jira_comment_can_be_declined_or_fail(feature_branch: Path) -> None:
    site = FakeSite()
    site.issues["PROJ-7"] = {"summary": "Bigger orders", "description": None}
    env = {"ATLASSIAN_SITE": SITE}
    _run(feature_branch, "--apply", site=site, env=env, answers="n\nn\n")
    assert site.comments == {}

    class BrokenSite(FakeSite):
        def handle(self, request):  # type: ignore[no-untyped-def]
            if request.method == "POST":
                self.status_override = 500
            return super().handle(request)

    broken = BrokenSite()
    broken.issues["PROJ-7"] = {"summary": "Bigger orders", "description": None}
    run = _run(feature_branch, "--apply", site=broken, env=env, answers="n\ny\n")
    assert run.code == 1
    assert "Could not comment on PROJ-7" in run.stderr


def test_explicit_page_and_jira_flags(feature_branch: Path) -> None:
    site = FakeSite()
    site.add_page("5", "Design", "<p>Plain page.</p>")
    run = _run(
        feature_branch,
        "--doc",
        f"{SITE}/wiki/spaces/E/pages/5/Design",
        "--no-jira",
        result=report(),
        site=site,
    )
    assert run.code == 0
    assert "Checking 1 document" in run.stderr
    assert not any("/issue/" in str(request.url) for request in site.requests)
    run = _run(feature_branch, "--jira", "PROJ-9", result=report())
    assert "Skipped Jira issue PROJ-9: set ATLASSIAN_SITE" in run.stderr


def test_jira_key_from_text(feature_branch: Path) -> None:
    site = FakeSite()
    site.issues["ABC-1"] = {"summary": "From the PR title", "description": None}
    run = _run(
        feature_branch,
        "--jira-from",
        "ABC-1 Raise the limit",
        result=report(),
        site=site,
        env={"ATLASSIAN_SITE": SITE},
    )
    assert '<sk_issue key="ABC-1">' in run.prompt


def test_secret_warning_and_verbose(feature_branch: Path) -> None:
    commit(feature_branch, {"app/keys.py": 'KEY = "AKIAABCDEFGHIJKLMNOP"\n'})
    run = _run(feature_branch, "-v", result=report())
    assert (
        "Masked before sending (Claude never sees these values): AWS access key in app/keys.py"
        in run.stderr
    )
    assert "AKIAABCDEFGHIJKLMNOP" not in run.prompt


def test_interrupt(feature_branch: Path) -> None:
    class Interrupted(FakeChecker):
        def check(self, system: str, user: str):  # type: ignore[no-untyped-def]
            raise KeyboardInterrupt

    stderr = io.StringIO()
    runtime = Runtime(
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=stderr,
        environ={},
        cwd=feature_branch,
        checker_factory=lambda _s: Interrupted(report()),
    )
    assert main(["check"], runtime) == 130
    assert "Interrupted" in stderr.getvalue()


def test_resolve_base() -> None:
    def fake_git(remote: str | None, existing: set[str]) -> SimpleNamespace:
        return SimpleNamespace(
            remote_default_branch=lambda: remote, has_revision=lambda ref: ref in existing
        )

    assert _resolve_base("develop", fake_git(None, set()), {}) == "develop"  # type: ignore[arg-type]
    env = {"GITHUB_BASE_REF": "release"}
    assert _resolve_base(None, fake_git(None, set()), env) == "origin/release"  # type: ignore[arg-type]
    assert _resolve_base(None, fake_git("origin/trunk", set()), {}) == "origin/trunk"  # type: ignore[arg-type]
    assert _resolve_base(None, fake_git(None, {"master"}), {}) == "master"  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="Pass --base"):
        _resolve_base(None, fake_git(None, set()), {})  # type: ignore[arg-type]


def test_runtime_defaults() -> None:
    runtime = Runtime(stdin=io.StringIO())
    assert runtime.checker_factory == Checker.from_settings
    assert runtime.atlassian_factory == AtlassianClient.from_env
    assert runtime.can_ask is False  # a StringIO is not a terminal
