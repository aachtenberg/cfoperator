# Working notes for Claude

Project context lives in `docs/`. This file is about *how work gets done here* —
the loop from a backlog item to a merged PR, and the handful of local gotchas
that otherwise cost half an hour each time.

## Issue tracking: Plane

Work is tracked in Plane, not GitHub Issues. Reached over the `plane` MCP
server — upstream's Python one, `uvx plane-mcp-server@<pinned> stdio`, needing
`uv` on PATH. The old npm `@makeplane/plane-mcp-server` is a dead generation
(its `get_issue_comments` 500s and never got fixed); if you find a document
describing `get_issue_using_readable_identifier`, `list_states` or
`add_issue_comment`, it predates CFOP-157 and none of those tools exist now.

- Workspace project: **cfoperator**, identifier **CFOP** (so issues read `CFOP-12`)
- States: Backlog → Todo → In Progress → Done (plus Cancelled)

Tools are one per *resource*, each taking an `action`: `workitem`,
`workitem_comment`, `cycle`, `module`, `state`, `label`, `project`, plus
attachments, links, activity, pages, work logs and relations. So reading an
issue is `workitem` with `action: "retrieve_by_identifier"`, and commenting is
`workitem_comment` with `action: "create"`.

**Four things about this server will waste your time once each.** All four were
found by driving it against the live instance, not read from release notes.

- **Never pass `pql`.** This Plane is Community Edition, and CE ignores PQL
  filters *silently* — `state = "In Progress"` returns the unfiltered set with
  HTTP 200 and no warning (measured: 100 rows back, 97 of them not In Progress).
  It does not fail, it lies. `action: "list"` and filter client-side. Same for
  `pql` on `cycle` and `module`. Upstream #192.
- **`retrieve_by_identifier` takes `CFOP-157`, and refuses `project_id`.**
  Passing the project is an error, and the whole identifier is wanted — not the
  bare number.
- **`add_ids` / `remove_ids` are a single id string, not an array.** Putting an
  array there is a validation error, so cycle and module assignment fails.
- **Errors come back as text with `isError: false`.** A failed call looks like a
  successful one whose content begins `Error:`. Read the content; do not trust
  the flag. The upside is that the message lists the parameters the action does
  accept, which is the fastest way to find the right shape.

There *is* a project-wide list now (`workitem` / `action: "list"`), so nothing
needs the old `CFOP-1`, `CFOP-2`, … walk until a 404.

## The loop

### 1. Verify the issue's premise before planning against it

Read the issue, then check its claims against the code. Issues here are written
carefully and are still sometimes wrong — usually because the codebase moved
after the issue was filed, or because a true observation led to a false
conclusion.

Two from the CFOP-12/13 round, both of which would have produced pointless work:

- CFOP-13 said the console header scrolls away, citing that `index.html` never
  sets `position: sticky`. True, and irrelevant: four of the five pages already
  set it, and `index.html` is an app shell (`body` is `height:100vh` with
  `overflow:hidden`, `header` is `flex-shrink:0`, panes scroll individually) so
  its header cannot leave the viewport. Half the issue evaporated.
- CFOP-8 asked for the Users nav entry to be hidden from members. The route
  comment in `web_server.py` records the opposite decision *and its reason* —
  members use that page to change their own password. **The code's documented
  decision wins over older issue text.** If the code explains itself, believe it.

When a premise does not hold, say so and adjust scope — do not quietly build the
thing anyway, and do not quietly skip it either.

### 2. Write the plan into the Plane issue

Update `description_html` with the plan before writing code, and move the issue
to In Progress. The issue is the durable record; a plan that lives only in a chat
transcript is lost. Keep the original text and append the plan under a dated
heading — CFOP-10 is the reference for the level of detail that has proven
useful (what was decided, what was rejected, and *why*, including the reasoning
that turned out to be wrong).

### 3. Branch and commit

One commit per issue, even when several land in the same PR. Reference the issue
in the trailer as `Refs CFOP-N`.

Commit bodies carry the reasoning, not a restatement of the diff. Anything that
narrows or reinterprets what the issue asked for belongs here explicitly.

### 4. Test before pushing

See below. Run at least the suites your change touches, plus the new ones.

Suites that are not part of a package live in **`tests/`**, and CI collects that
directory as a unit — so a new file there runs in CI with no registration step.
Do not add `test_*.py` at the repo root; `tests/test_workflows.py` fails if you
do, because `pytest tests` would never collect it.

Inside `tests/`, take the repository root from `from repo_paths import
REPO_ROOT`, never `Path(__file__).parent` — that now resolves to `tests/`. It
matters more than it looks: many of these suites work by globbing a tree
(`ui/*.html`, `charts/`, `.github/workflows/`), and a wrong root makes the glob
empty, the loop body unreachable and the assertion vacuous. `repo_paths` checks
the root against sentinel files and raises rather than hand back a bad one.

Prefer a test that guards the *class* of regression over one that pins the
current output. `test_console_nav.py` exists to catch a future page skipping the
shared header, not to assert today's markup. Mutation-check a new guard once
(break the thing on purpose, confirm it fails) so you know it is not vacuous.

### 5. PR

- Include a section for any deviation from what the issues asked for, with the
  reasoning. Reviewers should never have to discover a narrowed scope by reading
  the diff.
- Two reviewers run on their own; neither has to be asked for:
  - **Cursor Bugbot**, a check on the first push only; later pushes do not
    re-run it. Findings arrive as inline comments from `cursor[bot]`. A
    clean run gets an APPROVED review from the Cursor Approval Agent saying
    human review is not required; that approval is not the merge gate.
  - **The agent review** (`agent-review.yml`, the check `review /
    agent-review`), a `github-actions[bot]` comment headed "Agent review"
    with numbered findings by severity, each with what breaks and a
    suggested fix. It is OpenCode on a read-only checkout of the PR, from
    `aachtenberg/agent-review`, on GLM 5.3 Flash through OpenRouter. It is
    the one reviewer that reads past the diff: on #374 it grepped the pages
    and found that the new shared stylesheet's `display` rules had stopped
    the `hidden` attribute working in `nav.js` and `admin.html`, which the
    diff-only LLM review of the time had passed. It runs when a PR is
    opened, reopened or marked ready, **not on a push**, so a fix is not
    re-reviewed on its own: the repo owner comments `/review` to run it
    again (`/review full` for the whole PR rather than what changed). It
    skips drafts and fork PRs.

  Gone, so do not wait for them: the LLM review (`llm-review`,
  CFOP-400/404, the one reviewer that ran on every push; retired in
  CFOP-878, because Reflection ended Beam's free beta on 2026-12-01 and
  from then on every review it posted came from its Haiku fallback), the
  local gemma4 review (CFOP-402: it proposed nothing on 46 of 48 PRs and,
  measured on a real diff, caught a planted shell injection but not the
  off-by-one beside it, which Beam caught), and the automatic Claude
  review, because it reviewed every push and a PR with five review rounds
  paid for five (#322); `tests/test_workflows.py` keeps it off push events.
  CodeRabbit is gone too: the app was removed, and `@coderabbit review`
  now reaches nobody.
  For a second opinion on a PR that deserves one, comment `@claude review`
  (`claude.yml`). **Do not request a Copilot review**: its credit is spent,
  and a request comes back as a "quota limit" comment, not a review.
  Subscribe to the PR.
- Drive CI to green. A failure on your own PR ends with either a pushed fix or
  a reply explaining the blocker.
- **Do not merge until the review comment is in and triaged.** It is a
  `github-actions[bot]` comment headed "Agent review", with up to five
  findings, worst first, or "No issues found"; its footer names the commit
  it read.
  Read the comment, not the status: `agent-review` on the head commit is
  green whenever a review was posted, including one that found things
  (CFOP-133's review sat unfixed until someone asked). A comment headed "No
  review" or "Agent review failed", with a red status, means that run
  failed; look at its log before merging past it.
  **Nothing reviews a push any more.** After a fix the new head has no
  `agent-review` status and the comment is still about the old commit.
  When the fixes are in, comment `/review` once (not after every push:
  each run is paid for) and wait for the status on the new head. That run
  checks the earlier high and medium findings and reads only the commits
  added since. A review that starts "Nothing blocking" or says "No issues
  found" is the last round: fixing what is left of it does not need
  another.
  Bugbot's findings are triaged the same way.
  Then:
  - real finding → smallest fix, reply on the PR, wait for CI
  - nit you agree with → fix it; "non-blocking" is not skip
  - invalid / out of scope → reply dismissing with the concrete reason
- Squash-merge only when CI is green **and** every review's findings are fixed
  or dismissed.
- When reviewing a PR (`/review`), post findings as GitHub review comments on
  the PR. Do not only report them in chat.

### 6. Close the loop in Plane

Move the issue to Done when the PR **merges**, not when it opens and not when
CI goes green. Comment the PR URL, and record anything learned during
implementation back into the issue if it contradicts the plan.

## Running tests

Install `requirements.txt` plus `pytest`. Missing runtime deps here surface as
confusing failures rather than clean skips — `prometheus-client` missing makes
`event_runtime.telemetry` drop `COMPLETION_REQUESTS` and four
`test_http_investigate.py` tests fail on import, which looks like a real
regression. If something fails in a way that seems unrelated to your change,
check the dep before chasing it.

**The suite cannot run as one flat `pytest`.** Several trees ship a top-level
module of the same name (`entrypoint` in five, `llm` in two), and most
directories use bare imports needing their own directory on `sys.path`, so a
single collection run collides. Each directory is its own invocation with
`PYTHONPATH=<dir>:<repo-root>`. `observability`, `auth` and `integrations` are
the exceptions — repo root only. Putting the first two on the path lets
`observability/docker.py` shadow the real `docker` package and `auth/tokens.py`
shadow anything of that name; `integrations` uses absolute
`from integrations...` imports.

`.github/workflows/tests.yml` is the authoritative list of what runs and how.
Mirror it rather than inventing an invocation.

## Console UI conventions

Seven console pages in `ui/` plus `login.html`, no build step, no framework, no
outbound network (a CDN reference hangs rather than fails, and the console is
what gets opened when the WAN is down). No exceptions: third-party code is vendored under
`ui/vendor/` through `scripts/vendor_ui.py` and its hashed manifest, and
`test_console_vendor.py` fails on any `http(s)://` in any page.

The shell is shared, in two files (CFOP-696). `ui/nav.js`, served from
`/nav.js`, draws the rail down the left: brand, section nav, active-page state,
the status card, identity, logout, and the Ask CFOperator button. **Do not
hand-roll a header or a logo on a new page.** Add the mount and the script;
`test_console_nav.py` and `test_console_brand.py` enforce this. The pages
drifted into three markup shapes and five different link sets when each carried
its own copy.

`ui/console.css`, served from `/console.css`, holds the tokens and the kit:
`.chip` (buttons), `.tab`, `.badge`, `.card`, tables, the drawer, toasts. Link
it **before** the page's own `<style>` and keep only what is the page's own in
that `<style>`; `test_console_shell.py` fails a page that skips the link or
restates a shared token. `login.html` cannot use it (it is behind the login).
The font stacks name Inter and JetBrains Mono and load neither.

The console opens on Inbox (CFOP-710): `/` redirects to `/inbox`. The chat is
`/console`, and `/console?investigation=` and `/console?remediation=` are how a
drawer hands its row over. The old `/?investigation=` form still works; `/`
forwards it. Do not put a page at `/`.

Pages that need the current user should `await CFOP.me()` rather than fetching
`/api/auth/me` again — `nav.js` already made that call. Since `nav.js` is
deferred, a page's own bootstrap has to run on `DOMContentLoaded`, not inline.

## Deploying

`docs/auth.md` and `docs/DEPLOYMENT.md` are authoritative. One ordering rule
worth repeating because getting it backwards is an outage rather than a degrade:
when a change spans sealed secrets and deployment manifests, **merge the secret
PR first.** It restarts nothing, whereas the manifest PR restarts all four
workloads — and under `strategy: Recreate` the old pod is gone before the new
one starts, so manifests landing against keys that do not exist yet means
`CreateContainerConfigError` with nothing still serving.
