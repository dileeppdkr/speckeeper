"""Command-line interface: ``speckeeper check``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from speckeeper import __version__
from speckeeper.apply import (
    Edit,
    EditPlan,
    comment_paragraphs,
    plan_edits,
    write_confluence,
    write_markdown,
)
from speckeeper.atlassian import AtlassianClient, find_issue_key, parse_page_url
from speckeeper.checker import Checker, SupportsCheck
from speckeeper.config import EFFORT_LEVELS, Settings, load_settings
from speckeeper.diff import load_diff
from speckeeper.docs import DocFormat
from speckeeper.exceptions import (
    ConfigError,
    DocError,
    ExitCode,
    NothingToCheckError,
    SpeckeeperError,
)
from speckeeper.git import GitClient, check_revision
from speckeeper.prompts import SYSTEM_PROMPT, user_message
from speckeeper.redact import Redaction
from speckeeper.render import CheckResult, OutputFormat, render
from speckeeper.sources import DocumentCollector, IssueContext, is_url

CheckerFactory = Callable[[Settings], SupportsCheck]
AtlassianFactory = Callable[[str | None, Mapping[str, str]], AtlassianClient | None]


@dataclass
class Runtime:
    """Everything the CLI touches outside itself, so tests can swap it."""

    stdin: TextIO = field(default_factory=lambda: sys.stdin)
    stdout: TextIO = field(default_factory=lambda: sys.stdout)
    stderr: TextIO = field(default_factory=lambda: sys.stderr)
    environ: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    cwd: Path | None = None
    checker_factory: CheckerFactory = Checker.from_settings
    atlassian_factory: AtlassianFactory = AtlassianClient.from_env
    interactive: bool | None = None  # None: ask only when stdin is a terminal

    @property
    def can_ask(self) -> bool:
        return self.stdin.isatty() if self.interactive is None else self.interactive


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speckeeper",
        description="Keep your specs and docs true to your code.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    check = commands.add_parser(
        "check",
        help="check the docs against this branch's changes",
        description=(
            "Compare this branch's changes (since it left the base branch, uncommitted "
            "edits included) with your docs, and report where they no longer match. "
            "With --apply, review each proposed update and write the ones you accept."
        ),
    )
    where = check.add_argument_group("what to check")
    where.add_argument(
        "--base",
        metavar="REF",
        help="branch or commit to compare with (default: the pull request's base in "
        "GitHub Actions, then origin's default branch, then main or master)",
    )
    where.add_argument(
        "--doc",
        action="append",
        metavar="PATH_OR_URL",
        help="a Markdown file or glob in the repository, or a Confluence page link; "
        "repeat for more. Replaces the docs and pages in .speckeeper.toml",
    )
    jira = where.add_mutually_exclusive_group()
    jira.add_argument(
        "--jira",
        metavar="KEY",
        help="the Jira issue this change is for (default: found in the branch name)",
    )
    jira.add_argument("--no-jira", action="store_true", help="don't look up a Jira issue")
    where.add_argument(
        "--jira-from",
        metavar="TEXT",
        help="look for the Jira key in TEXT (e.g. a PR title) instead of the branch name",
    )
    where.add_argument(
        "-x",
        "--exclude",
        action="append",
        metavar="GLOB",
        help="leave matching files out of the diff; repeat for more",
    )
    where.add_argument(
        "--no-default-excludes",
        action="store_true",
        help="don't leave out lock files, minified bundles and other generated files",
    )
    act = check.add_argument_group("output and updates")
    act.add_argument(
        "--format",
        choices=[f.value for f in OutputFormat],
        default=OutputFormat.TEXT.value,
        help="report format (markdown suits a PR comment)",
    )
    act.add_argument(
        "--apply",
        action="store_true",
        help="review each proposed update and write the ones you accept",
    )
    act.add_argument(
        "--yes",
        action="store_true",
        help="with --apply: accept every update and post the Jira comment without asking",
    )
    act.add_argument(
        "--fail-on-drift",
        action="store_true",
        help=f"exit with {int(ExitCode.DRIFT_FOUND)} when the docs don't match the code",
    )
    model = check.add_argument_group("model")
    model.add_argument("--model", help="Claude model id (default: claude-sonnet-5-5)")
    model.add_argument("--effort", choices=EFFORT_LEVELS, help="thinking effort (default: medium)")
    model.add_argument("--max-tokens", type=_positive_int, metavar="N")
    model.add_argument("--max-diff-chars", type=_positive_int, metavar="N")
    model.add_argument("--max-doc-chars", type=_positive_int, metavar="N")
    check.add_argument("-v", "--verbose", action="store_true", help="log what happens")
    return parser


def main(argv: Sequence[str] | None = None, runtime: Runtime | None = None) -> int:
    runtime = runtime or Runtime()
    args = build_parser().parse_args(argv)
    if args.verbose:
        logging.basicConfig(level=logging.INFO, stream=runtime.stderr, format="%(message)s")
    try:
        return int(run_check(args, runtime))
    except SpeckeeperError as exc:
        runtime.stderr.write(f"speckeeper: {exc}\n")
        return int(exc.exit_code)
    except KeyboardInterrupt:
        runtime.stderr.write("\nInterrupted.\n")
        return int(ExitCode.INTERRUPTED)


def _resolve_base(configured: str | None, git: GitClient, environ: Mapping[str, str]) -> str:
    if configured:
        return check_revision(configured)
    if pull_request_base := environ.get("GITHUB_BASE_REF"):
        return check_revision(f"origin/{pull_request_base}")
    if remote_default := git.remote_default_branch():
        return remote_default
    for candidate in ("origin/main", "origin/master", "main", "master"):
        if git.has_revision(candidate):
            return candidate
    raise ConfigError("Could not tell which branch to compare with. Pass --base, e.g. --base main.")


def _settings(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> Settings:
    settings = load_settings(root, environ)
    return settings.with_overrides(
        model=args.model,
        effort=args.effort,
        max_tokens=args.max_tokens,
        max_diff_chars=args.max_diff_chars,
        max_doc_chars=args.max_doc_chars,
        base=args.base,
        exclude=(*settings.exclude, *args.exclude) if args.exclude else None,
        default_excludes=False if args.no_default_excludes else None,
    )


def _warn_about_secrets(redactions: Sequence[Redaction], stderr: TextIO) -> None:
    if not redactions:
        return
    places = sorted({f"{r.kind} in {r.path}" if r.path else r.kind for r in redactions})
    stderr.write(
        "Masked before sending (Claude never sees these values): " + "; ".join(places) + "\n"
    )


def run_check(args: argparse.Namespace, runtime: Runtime) -> ExitCode:
    git = GitClient(runtime.cwd)
    git.ensure_repository()
    root = git.toplevel()
    git = GitClient(root)
    settings = _settings(args, root, runtime.environ)
    specs = tuple(args.doc) if args.doc else (*settings.docs, *settings.pages)
    page_urls = [spec for spec in specs if is_url(spec)]
    base = _resolve_base(settings.base, git, runtime.environ)
    branch = git.current_branch() or runtime.environ.get("GITHUB_HEAD_REF") or None

    site = settings.atlassian_site
    if site is None:
        site = next((ref.site for url in page_urls if (ref := parse_page_url(url))), None)
    atlassian = runtime.atlassian_factory(site, runtime.environ)
    collector = DocumentCollector(git, root, atlassian, max_chars=settings.max_doc_chars)
    local_paths = collector.local_paths(specs)
    # The docs themselves are sent whole, so their own changes are left out of the diff.
    diff = load_diff(
        git,
        base,
        max_chars=settings.max_diff_chars,
        exclude_patterns=settings.exclude_patterns,
        exclude_paths=local_paths,
    )
    issue_key = None
    if not args.no_jira:
        issue_key = args.jira or (
            find_issue_key(args.jira_from or branch or "") if atlassian else None
        )
    sources = collector.collect(local_paths=local_paths, page_urls=page_urls, issue_key=issue_key)
    for warning in sources.warnings:
        runtime.stderr.write(f"{warning}\n")
    if not sources.documents:
        raise NothingToCheckError(
            "No documents to check. List them in .speckeeper.toml (docs, pages) or pass --doc."
        )
    _warn_about_secrets((*diff.redactions, *sources.redactions), runtime.stderr)
    count = len(sources.documents)
    runtime.stderr.write(
        f"Checking {count} document{'s' if count != 1 else ''} against the changes since "
        f"{base} with {settings.model}...\n"
    )
    runtime.stderr.flush()

    checker = runtime.checker_factory(settings)
    outcome = checker.check(SYSTEM_PROMPT, user_message(sources.documents, diff, sources.issue))
    plan = plan_edits(outcome.report, sources.documents)
    result = CheckResult(outcome.report, plan, sources.documents, diff, outcome.usage)
    runtime.stdout.write(render(result, OutputFormat(args.format), applying=args.apply))
    runtime.stdout.flush()

    status = ExitCode.OK
    if args.apply:
        updater = _Updater(runtime, root, atlassian, accept_all=args.yes)
        if not updater.run(plan, sources.issue, base=base, branch=branch):
            status = ExitCode.ERROR
    if status is ExitCode.OK and plan.located and args.fail_on_drift:
        status = ExitCode.DRIFT_FOUND
    return status


class _Updater:
    """The --apply step: asks about each update, writes the accepted ones, and offers
    to post a summary on the Jira issue."""

    def __init__(
        self,
        runtime: Runtime,
        root: Path,
        atlassian: AtlassianClient | None,
        *,
        accept_all: bool,
    ) -> None:
        self._runtime = runtime
        self._root = root
        self._atlassian = atlassian
        self._yes = accept_all

    def _say(self, text: str) -> None:
        self._runtime.stderr.write(f"{text}\n")
        self._runtime.stderr.flush()

    def _ask(self, question: str, choices: str) -> str:
        """One letter from ``choices``; anything else (or end of input) means no."""
        self._runtime.stderr.write(question)
        self._runtime.stderr.flush()
        answer = self._runtime.stdin.readline().strip().lower()[:1]
        return answer if answer and answer in choices else "n"

    def run(
        self, plan: EditPlan, issue: IssueContext | None, *, base: str, branch: str | None
    ) -> bool:
        """Returns False if an accepted update could not be written."""
        if not (plan.edits or (issue and plan.located)):
            self._say("Nothing to apply.")
            return True
        if not self._yes and not self._runtime.can_ask:
            self._say("Not applying anything: no terminal to ask in. Add --yes to accept all.")
            return True
        accepted = self._choose(plan.edits)
        written, ok = self._write(accepted, change=branch or f"changes since {base}")
        if issue and plan.located and self._atlassian:
            key = issue.issue.key
            if self._yes or self._ask(f"Post a summary comment on {key}? [y/N] ", "y") == "y":
                paragraphs = comment_paragraphs(plan, base=base, branch=branch, written=written)
                try:
                    self._atlassian.add_comment(key, paragraphs)
                except DocError as exc:
                    self._say(f"Could not comment on {key}: {exc}")
                    return False
                self._say(f"Commented on {issue.issue.url}")
        return ok

    def _choose(self, edits: Sequence[Edit]) -> list[Edit]:
        accepted: list[Edit] = []
        take_rest = self._yes
        for number, edit in enumerate(edits, 1):
            self._say(f"\n[{number}/{len(edits)}] {edit.finding.kind.label}: {edit.where}")
            self._say(edit.preview())
            if not take_rest:
                answer = self._ask(
                    "Apply this update? [y]es, [n]o, [a]ll the rest, [q]uit: ", "ynaq"
                )
                if answer == "q":
                    break
                take_rest = answer == "a"
                if answer == "n":
                    continue
            accepted.append(edit)
        return accepted

    def _write(self, accepted: Sequence[Edit], *, change: str) -> tuple[list[str], bool]:
        by_document: dict[str, list[Edit]] = {}
        for edit in accepted:
            by_document.setdefault(edit.document.id, []).append(edit)
        written: list[str] = []
        ok = True
        for edits in by_document.values():
            document = edits[0].document
            try:
                if document.format is DocFormat.MARKDOWN:
                    done = write_markdown(self._root, document, edits)
                elif self._atlassian is None:  # never: pages are only read through it
                    raise DocError(f"{document.label} needs Atlassian set up to be saved.")
                else:
                    message = f"speckeeper: match the code in {change}"
                    done = write_confluence(self._atlassian, document, edits, message)
            except DocError as exc:
                self._say(f"Not updated: {exc}")
                ok = False
                continue
            written.append(done)
            self._say(done)
        return written, ok
