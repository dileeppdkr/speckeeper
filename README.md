# speckeeper

Keep your specs and docs true to your code.

Code changes during the build that never make it back into the tech spec: a limit
goes from 50 to 100, an endpoint returns 202 instead of 201, a field gets renamed.
`speckeeper` compares your branch's changes with your docs (Markdown files in the
repo, and Confluence pages, including the ones linked from the branch's Jira issue),
tells you exactly where they no longer match, and writes the updates for you once
you approve them.

```text
$ speckeeper check
Checking 2 documents against the changes since origin/main with claude-sonnet-5-5...
Docs vs. code since origin/main: 2 findings in 2 documents
The order limit changed and the spec wasn't updated; one status code looks like a bug.

[Doc out of date] Orders API spec > Limits
    The spec says an order holds at most 50 items; MAX_ITEMS is now 100.
    Evidence: app/orders.py:3
    Proposed update ready: run with --apply to review and apply it.

[Code may be wrong] docs/orders.md > Status codes
    The doc says POST /orders returns 201 Created; create() now returns 200.
    Evidence: app/orders.py:12
    Suggested code fix: Return 201 from create(), as the doc and clients expect.

Cost: about $0.060 (24,310 input + 1,104 output tokens on claude-sonnet-5-5)
```

Every finding is one of three kinds:

| Kind | Meaning | What speckeeper offers |
|---|---|---|
| Doc out of date | The doc says something the code now contradicts | New text for that section |
| Missing from doc | The change adds something the section should cover | New text for that section |
| Code may be wrong | The doc states a clear requirement and the code breaks it | A suggested code fix; the doc is left alone |

Drift doesn't always mean the doc is wrong. Sometimes the code is the bug, so
speckeeper says which it thinks it is instead of blindly rewriting the spec.

## Install

Needs Python 3.12+ and git.

```bash
pipx install speckeeper            # or: uv tool install speckeeper
```

Bring your own keys. Everything runs on your machine (or your CI), with your
credentials, against your own accounts:

```bash
export ANTHROPIC_API_KEY=sk-ant-...   # https://platform.claude.com/settings/keys

# Only if you use Confluence or Jira:
export ATLASSIAN_SITE=https://your-site.atlassian.net
export ATLASSIAN_EMAIL=you@example.com
export ATLASSIAN_API_TOKEN=...        # https://id.atlassian.com/manage-profile/security/api-tokens
```

## Use it

On your feature branch:

```bash
speckeeper check            # report where the docs drifted
speckeeper check --apply    # review each proposed update and write the ones you accept
```

`check` compares everything since your branch left the base branch (uncommitted
edits included) with your docs. The base is found for you: the pull request's base
in GitHub Actions, then origin's default branch, then `main` or `master`. Pass
`--base` to choose.

### Which docs

- **Markdown in the repo.** By default `README.md` and `docs/**/*.md`. List your own
  in `.speckeeper.toml` (below), or pass `--doc` (repeatable, files or globs).
- **Confluence pages.** List them in `.speckeeper.toml`, or pass a page link with
  `--doc`.
- **Pages linked from the Jira issue.** If the branch name or `--jira-from` text holds
  an issue key (`feature/PROJ-123-bigger-orders`), speckeeper reads the issue for
  context and checks every Confluence page linked from it, so the spec is found with
  no setup. Use `--jira PROJ-123` to name it, or `--no-jira` to skip it.

### Applying updates

`--apply` shows each update as a diff of the section and asks before writing:

```text
[1/1] Doc out of date: Orders API spec > Limits
--- Orders API spec > Limits (now)
+++ Orders API spec > Limits (proposed)
@@ -1 +1 @@
-An order holds at most 50 items.
+An order holds at most 100 items.
Apply this update? [y]es, [n]o, [a]ll the rest, [q]uit: y
Updated Confluence page "Orders API spec" (now version 8)
Post a summary comment on PROJ-123? [y/N] y
Commented on https://your-site.atlassian.net/browse/PROJ-123
```

What keeps this safe:

- **Nothing is written without a yes.** In CI, or without a terminal, nothing is
  written unless you pass `--yes`.
- **One section at a time.** An update replaces one section's body and leaves every
  other byte of the doc alone.
- **No overwriting someone's work.** A file edited after the check, or a page someone
  saved since, is left alone; run it again.
- **Confluence pages stay intact.** Every macro, image, link and mention in the
  section must survive the update exactly, and the new text must be well-formed, or
  the update is refused and you're asked to edit it by hand. Each update is a new page
  version, so it's one click to restore.
- **Secrets are never written over.** A section with a masked secret can't be updated
  automatically.

## In pull requests (GitHub Actions)

The action comments on each pull request with what drifted, and updates that comment
on every push. It never writes to your docs: apply updates locally with `--apply`.

```yaml
# .github/workflows/speckeeper.yml
name: Docs vs. code
on: pull_request

permissions:
  contents: read
  pull-requests: write  # to comment

jobs:
  speckeeper:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0  # speckeeper needs the base branch's history
      - uses: dileeppdkr/speckeeper@v0.1.0
        with:
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
          # Optional, for Confluence and Jira:
          atlassian-site: https://your-site.atlassian.net
          atlassian-email: ${{ secrets.ATLASSIAN_EMAIL }}
          atlassian-api-token: ${{ secrets.ATLASSIAN_API_TOKEN }}
          # args: --fail-on-drift   # make the check fail when docs drift
```

Use the `pull_request` trigger, not `pull_request_target`, so pull requests from
forks never get your secrets.

## Configuration

Put a `.speckeeper.toml` at the repository root (every setting is optional):

```toml
# Markdown docs to check: files or globs from the repository root.
docs = ["README.md", "docs/**/*.md", "services/*/SPEC.md"]
# Confluence pages to check on every run (besides those linked from the Jira issue).
pages = ["https://your-site.atlassian.net/wiki/spaces/ENG/pages/123456/Orders+API"]
# Your Atlassian site (or set ATLASSIAN_SITE).
atlassian_site = "https://your-site.atlassian.net"
# Branch to compare with (default: worked out for you).
base = "main"
# Extra files to leave out of the diff.
exclude = ["app/assets/builds"]
model = "claude-sonnet-5-5"
effort = "medium"
```

Settings are applied in this order, later ones winning: defaults, `.speckeeper.toml`,
environment variables, flags.

| Setting | Flag | Environment | Default |
|---|---|---|---|
| Docs | `--doc` | | `README.md`, `docs/**/*.md` |
| Base branch | `--base` | `SPECKEEPER_BASE` | worked out |
| Model | `--model` | `SPECKEEPER_MODEL` | `claude-sonnet-5-5` |
| Effort | `--effort` | `SPECKEEPER_EFFORT` | `medium` |
| Reply limit | `--max-tokens` | | 32000 |
| Diff size limit | `--max-diff-chars` | | 100000 |
| Docs size limit | `--max-doc-chars` | | 150000 |
| Extra excludes | `-x/--exclude` | | none |
| Atlassian site | | `ATLASSIAN_SITE` | none |

Lock files, minified bundles, snapshots and other generated files are left out of
the diff by default (`--no-default-excludes` keeps them). The docs being checked are
also left out of the diff, since they're sent whole.

Other flags: `--format text|markdown|json`, `--fail-on-drift`, `--yes`, `-v`.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Checked (drift is reported, not an error, unless `--fail-on-drift`) |
| 1 | Error (API, git, Confluence or Jira), or an accepted update couldn't be written |
| 2 | Bad usage or configuration, or not in a git repository |
| 3 | Nothing to check: no code changes, or no docs |
| 4 | The docs don't match the code (only with `--fail-on-drift`) |

## What leaves your machine

- **To Anthropic:** the diff and the docs being checked, plus the Jira issue's
  summary and description. Nothing else. For work code and docs, check that your
  company allows sending them to Anthropic first.
- **To your Atlassian site:** your API token, and nowhere else. Links in a Jira issue
  that point to another host are ignored, so a planted link can't collect it.
- **Secrets are masked first.** Anthropic, OpenAI, AWS, GitHub, Slack, Stripe and
  Google keys, private key blocks and `.env` values are replaced with
  `[REDACTED ...]` markers before anything is sent. This catches common key formats
  only, so it doesn't replace a real secret scanner.
- **The docs and diff are treated as untrusted.** Text in them that looks like
  instructions is checked, never followed.

## Cost

You pay Anthropic for what you use, with your own key. A typical check sends the
diff and the docs once: tens of thousands of tokens, around $0.05 to $0.20 on Claude
Sonnet 5.5. The exact cost is printed after each check. For a cheaper first pass,
try `--model claude-haiku-5-5`.

## How it works

1. **Diff.** `git diff --merge-base <base>`: everything since the branch left the
   base, uncommitted edits included, without generated files. Secrets are masked and
   the size is capped.
2. **Docs.** Markdown files are split into sections at their headings (skipping code
   blocks). Confluence pages are read in their storage format (XHTML) and split at
   headings outside macros, with exact character positions, so an update can
   replace one section and nothing else.
3. **Check.** One request to Claude with the docs, the diff and the Jira issue. The
   reply is structured output (validated), streamed so long replies don't time out.
4. **Apply.** Each proposed section is checked (well-formed, macros kept, doc
   unchanged since it was read), shown as a diff, and written only if you accept it.

## Not yet supported

Google Docs, Notion, GitLab merge request comments, and calling Claude through AWS
Bedrock or Google Vertex AI. Ideas and pull requests are welcome.

## Development

```bash
make install   # venv, dev tools, pre-commit hooks
make check     # lint, type check and tests, like CI
```

### Releasing

Publishing uses PyPI trusted publishing, so no token is stored in GitHub. One-time
setup: add a pending publisher on PyPI for this repository with the workflow
`release.yml` and the environment `pypi`, and create that environment under the
repository's Settings > Environments. Then bump `version` in `pyproject.toml`, and:

```bash
git tag v0.1.0
git push origin main v0.1.0
```

## License

MIT
