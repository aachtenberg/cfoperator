# Remediation & auto-heal

How CFOperator turns an observed problem into an autonomous (human-gated) fix.
CFOperator never changes anything unattended. Every change has a named human
behind it: the merge on a GitOps PR, which ArgoCD then syncs; the merge of a
change-record PR for a host action (a `node-action` is refused outright when no
change recorder is configured, see
[Imperative lane change records](#imperative-lane-change-records)); or an admin
confirming a command in the console.

## TL;DR

- Findings (alerts, proactive sweeps, the morning summary) are **triaged**.
- Anything the agent can look into itself becomes an **autonomous investigation**
  (logs/metrics/Loki/ssh) → a real outcome: `resolved` / `monitoring` /
  `escalated`, or a concrete recommendation.
- A *mechanizable* recommendation is enqueued on the **remediation queue**; the
  drainer hands it to a **file-aware executor Job** that opens a **PR**.
- You merge → ArgoCD syncs → the **verify** reconciler closes the loop to
  `resolved`. Genuinely human work (hardware, wiring, judgement) → `needs-human`.

Principle the design enforces: **don't punt to a human what the agent can
investigate or mechanize itself.** `needs-human` is the exception, not the dumping ground.
And when a row *is* for a human, it should not sit in the console inviting
another round with the LLM: with `queue_tracker` on, a parked row with no PR is
**filed to an issue tracker** and moves to `filed` — groomed or discarded over
there, and the row follows (CFOP-170).

## Architecture

```mermaid
flowchart TB
  subgraph sources[Signals]
    AL[Alertmanager]
    SW[Proactive sweep]
    MS[Morning summary]
  end
  subgraph ER[event_runtime pod]
    TR[Triage decision engine]
  end
  subgraph AG[cfoperator agent pod]
    INV["Investigation pipeline + deep tier"]
    Q[("RemediationQueue (postgres)")]
    WK["worker thread: reaper / drainer / verify / tracker / re-verify"]
    WEB["web UI :8083 — console + read APIs"]
    INV -->|"mechanizable rec"| Q
    Q --> WK
  end
  subgraph EX[executor Job ephemeral]
    P1["pass 1: list files, pick"] --> P2["pass 2: fetch file, diff"] --> PR
  end
  AL --> TR
  SW --> INV
  MS --> INV
  TR -->|"investigate / escalate"| INV
  WK -->|"spawn"| P1
  PR[["GitHub PR"]] -->|"human merge"| GH[("GitOps repo")]
  GH --> ARGO[ArgoCD] --> CLUSTER[(cluster)]
  EX -->|"callback"| WEB
  WK -->|"poll PR state"| PR
  AG -->|"/metrics"| GRAF[Grafana]
```

**Process topology:** `agent` and `event_runtime` are separate pods sharing one
postgres and one image; the **executor** and deep-investigation **worker** are
ephemeral Jobs (separate images). The drainer runs in the agent; the agent SA has
`batch/jobs` create; the executor SA is read-only.

## End-to-end flow

```mermaid
sequenceDiagram
  participant S as Signal (alert/sweep/summary)
  participant A as Agent
  participant Q as RemediationQueue
  participant X as Executor Job
  participant H as Human
  participant G as ArgoCD
  S->>A: finding
  A->>A: investigate (logs/metrics/ssh) → outcome
  alt mechanizable fix
    A->>Q: queue_remediation(class, risk, conf, repo)
    Q->>X: drainer claims (auto-gate) + spawns
    X->>X: pass1 pick file · pass2 diff vs real content
    X->>H: open PR
    H->>G: merge
    G-->>A: synced; verify reconciler → resolved
  else investigate-shaped
    A->>A: autonomous investigation → resolved/monitoring/escalated
  else genuinely human
    A->>Q: needs-human (tracked, not auto-acted)
  end
```

## The FIX contract

The investigation feed starts with one object. An investigation that ends
`needs_action` is asked to emit a **FIX** beside its prose recommendation — a
typed description of the change it is proposing. The FIX is what decides the
remediation's class, risk and confidence; the prose is what a human reads.
One older path acts on the same investigation without it: the Phase-B
toleration proposer, which opens its own PR and never reaches the queue (see
*Components*).

Before it existed the queue was fed by classifying free-form English, which is
why several parsers still sit upstream of it (see *Feeds*). The FIX replaces
guessing at a sentence with reading a field.

### Shape

```json
{
  "targets":  [{"kind": "gitops-manifest|k8s-object|k8s-imperative|host|database-row|external-system",
                "id": "path, name, or host",
                "repo": "required as owner/name for gitops-manifest; optional for every other kind"}],
  "observed": [{"source": "the command or file you READ",
                "value":  "what it actually said, verbatim"}],
  "steps":    ["ordered action"],
  "verify":   {"command": "check", "expect": "success signal"},
  "rejected": [{"alternative": "what you considered", "why_not": "why not"}],
  "risk":     "low|med|high"
}
```

`repo` is **conditional**, matching the schema line above. For a
`gitops-manifest` target it is required and must resolve in the git registry:
omitted, empty and unresolvable are all refused alike. For every other kind it
is optional: a resolvable value is kept (it becomes the work-order's repo), and
a value that does not resolve is dropped rather than fatal.

It is read from the region after the **last** `STATUS:` in the reply — a
line-anchored `FIX:` first, then a fenced JSON block, and for a nudge reply
the bare object. (`FIX:` is line-anchored on purpose: a substring match also
hits `hotfix:` and `bugfix:`, then grabs the next `{` — usually findings JSON —
and drops the real FIX further down the same region.)

### What makes one invalid

Validation is **parse-or-None and never fills in a missing field**. A FIX is
refused if:

- `targets` is missing, empty, or any target lacks `kind` or `id`
- `steps` is missing, empty, or any step is not a non-empty string
- `verify` lacks either `command` or `expect`
- any `rejected` entry lacks either `alternative` or `why_not`
- `risk` is present but not one of `low` / `med` / `high`
- **`observed` is missing or empty**, or an entry is not an object, or lacks
  either `source` or `value` — every one of these is logged with its reason
  and the target ids
- an `observed` value contains `...` or `…` (logged the same way): an elided
  quote is the failure between empty and fabricated. Row #97 quoted a real log
  line with the timestamps that would have refuted its FIX replaced by `...`,
  and looked like evidence while carrying none (CFOP-155)
- a **`gitops-manifest` target has no resolvable `repo`** — omitted, empty, or
  a value absent from the git registry are refused alike

`observed` is required unconditionally rather than only for steps that change a
value. Deciding which steps those are means classifying free-form step text,
and that is the class of parser this contract exists to remove. A
restart-the-pod FIX records the pod's status and restart count, which is
evidence worth having.

The repo rule is a property of the kind, not a policy: the executor's first act
on a manifest patch is to list that repo's files, so an unresolvable repo can
only bounce. Resolution accepts either the registry short name or the
`owner/name` slug and always emits the slug, which is the form the executor
hands to GitHub. For every other kind an unresolvable repo is dropped rather
than fatal — a `host` target is actionable without one.

### What happens when it is invalid

Nothing is salvaged. On a `needs_action` outcome the agent asks **once** more,
with the schema; if that reply is also invalid the recommendation **degrades to
the CFOP-48 classifier** and still reaches the queue. An invalid FIX loses the
typed hints, not the finding.

### What a valid FIX decides

Class comes from the **first** target's kind:

| target kind | remediation class |
|---|---|
| `gitops-manifest` | `gitops-patch` |
| `k8s-object` | `k8s-action` |
| `k8s-imperative` | `k8s-imperative` |
| `host` | `node-action` |
| `database-row` | `data-fix` |
| `external-system` | `external-system` |
| *any other kind* | `manual` |

**That table is a mapping, not a whitelist.** Validation does not constrain
`kind` to the six names — a target kind of `sprocket` produces a perfectly
valid FIX that maps to `manual` and parks for a human. The enum in *Shape* is
guidance to the model, not a check, so a misspelled or future kind degrades
quietly rather than being refused.

Confidence is deliberately stingy. **Only** a single-target `gitops-manifest`
at `risk: low` gets `0.8` — the one FIX shape that can clear the auto gate.
Everything else gets `None` and parks, including every multi-target FIX. The
local primary reports 1.0 on calls it got wrong, so high confidence is not
inferred from the model's own certainty.

That stinginess has a corollary worth stating plainly: **a `k8s-object` FIX can
never auto-execute**. It maps to `k8s-action`, which is not in the default
auto list (CFOP-128) and which the FIX path never stamps a confidence on.
Putting `k8s-action` back in config would still drain a bare object name into
`run_gitops` — that is CFOP-61, not a stamp to add here. So a model that
reaches for `k8s-object` where a manifest edit was meant writes a row that
parks at needs-human with `attempts=0` and no PR — which is what live row #96
did, and why the prompt now says which kind this installation can act on
(below).

### Telling the model how changes are delivered here

Which target kind is *honest* depends on the site, not on the resource. Editing
a Deployment's probes is a `gitops-manifest` change where manifests live in a
repo and a `k8s-object` change where they do not, and the model cannot tell
which from the cluster alone. Before CFOP-148 it was told nothing: the prompt
carried the bare kind enum and no semantics, so on a GitOps fleet it would
reasonably pick `k8s-object` for a Deployment and write `kubectl apply` steps
that describe a delivery path that does not exist there.

`remediation.delivery.mode` supplies the missing half, and is **off by
default** — `none` renders no guidance at all, which is exactly the prompt that
shipped before. `gitops` names the configured repo (resolved through the git
registry, so it is the same slug the executor uses) and steers manifest-
expressible work to `gitops-manifest`; `direct` says there is no manifest
repo, steers in-cluster work to `k8s-imperative`, and forbids `k8s-object` as
well as `gitops-manifest`. `k8s-object` maps to `k8s-action`, which the
executor also delivers as a PR, so an approved row of that class would still
drain into the PR path a direct site does not have; `k8s-imperative` is the
class that parks with a legible message. Nothing about a specific syncer
is baked in: `tool` is free text that only shapes wording, and a cluster that
is neither GitOps nor k3s is served by `direct` or by saying nothing.

The same text goes to the FIX nudge retry, or the retry would quietly undo the
steer that produced it. See `docs/config-reference.md` for the block.

Two edges worth knowing:

- **`gitops` with an unresolvable repo renders nothing** (and logs a warning).
  `_validate_structured_fix` refuses a `gitops-manifest` target whose repo is
  missing or unresolvable, so preferring that kind with no repo to name would
  steer the model into a FIX that cannot enqueue — the row would fall through
  to the classifier, which is row #96's path one layer over. A GitOps site
  whose manifest repo does not resolve has no working GitOps lane, and saying
  so in the log beats guidance that goes nowhere.
- **The class rubric reads the same config.** `_REMEDIATION_CLASS_RUBRIC` is
  shared verbatim by the needs_action classifier and the morning summary, and
  it used to name this project's own repos — so those two feeds carried the
  assumption the FIX prompt had just been cleaned of. The rubric proper is now
  site-neutral and `_remediation_class_rubric(config, repos)` appends the site
  line from `remediation.delivery`, so all three prompts agree about where a
  manifest change goes or all three stay quiet.

Two further bars sit in front of an auto-execute:

- A **fork-shaped** recommendation ("do X, or do Y") has its confidence cleared
  even when the FIX looks auto-eligible, because the FIX was parsed from the
  pre-rewrite text and may describe the alternative that was not chosen.
- The **mutation judge** gives a frontier model a veto on anything that would
  auto-execute. It is pinned to its own model floor, so a cost downgrade of the
  executor's model cannot demote the model holding the veto, and it **fails
  closed** — unavailable, unparseable, or raising all park the row.
  `confirm` lets the row through. `downgrade` means the judge cannot decide
  (missing evidence, an ambiguous target, or unsure) and the row stays parked.
  `reject` means a specific objection: the row is recorded and then closed,
  with the objection as the note. A repeated problem is judged again, because
  `rejected` is terminal and the dedupe key stops matching. For a
  `gitops-manifest` target the judge is shown that file's current text,
  truncated, from the same contents read as the observed check. A file the
  FIX does not name is not fetched.

`targets`, `observed`, `steps`, `verify` and `rejected` ride onto the queue row
and are rendered in the console drawer, so an operator sees the claimed current
state next to the proposed change.

### Limit worth knowing

`observed` is checked for **presence and shape** in `_validate_structured_fix`,
which stays pure. At enqueue, `_check_observed_against_targets` reads
`gitops-manifest` files through the GitHub contents API and compares the
claimed text to those bytes. It does not run `source`.

A quote that occurs in the file is `verified`. A bare assignment
(`MemoryHigh=8G`, `memory: 256Mi`) **refuses the FIX** when the file assigns
that key once and the claimed value is not it. A key the file assigns more
than once is a list, not a setting — the union of every `value:` in an env
block is not agreement. A claim that pairs `name` with `value` is compared
to that name's own next value, so putting another entry's value on the wrong
name still refuses. Whole-line `#` comments are prose, not settings: a file
that opens `# This file is an nginx:alpine template` does not assign `nginx`
(CFOP-495). They still count for quotes. The refusal is logged and the
recommendation is classified instead of judged. The refused FIX's targets stay
on the row as `fold_targets`, which only the repeat fold reads. A refusal is
about the evidence, not about which file the fix touches, and without them
every rewording of one fix files its own row (CFOP-494).
A quote that is neither (a log line, a pod status, a dotted
path, a bare `value:` with no name) is `unverified`, and the FIX still
enqueues. A failed read, a missing GitHub client, or any kind other than
`gitops-manifest` is also `unverified` — contradiction is only decided when
every gitops-manifest target was actually read.

The queue payload's `observed_check` (`status`, `reason`) is what the drawer
shows, so an unverified claim is not presented as a value that was checked.
The read that fills `observed` is still what puts the file's own comment in
front of the model. k8s, ssh, and database targets are not read here.

## Remediation queue state machine

```mermaid
stateDiagram-v2
  [*] --> queued: auto-eligible (low-risk + mechanizable + conf≥0.8)
  [*] --> needs_human: not eligible
  [*] --> pr_open: the investigation opened the PR itself
  [*] --> claimed: console-confirmed host command (CFOP-442)
  queued --> claimed: drainer
  claimed --> pr_open: executor opened the PR
  claimed --> resolved: host command plan ran clean
  claimed --> needs_human: executor parked it, no change recorder, or attempt cap
  claimed --> failed: executor raised, or a confirmed command exited non-zero
  claimed --> queued: lease expired or spawn failed (attempts < cap), approval pending
  pr_open --> resolved: PR merged (verify)
  pr_open --> rejected: PR closed unmerged (verify)
  needs_human --> queued: Approve
  needs_human --> filed: no PR, queue_tracker on (item filed)
  filed --> resolved: item done in the tracker
  filed --> rejected: item cancelled or deleted in the tracker
  filed --> queued: Approve
  resolved --> [*]
  rejected --> [*]
  failed --> [*]
  needs_human --> [*]
```

The executor reports straight from `claimed`. `executing` and `verifying` are
in the status set and the open-PR cap counts them, but nothing writes either.
A retry never passes through `failed`: under the attempt cap
`fail_remediation` writes `queued` directly (a reaped lease or a spawn that
failed), and at the cap `needs-human`. A change-record approval that is not in
yet returns the row to `queued` without spending an attempt. `failed` is
terminal and nothing retries it: an executor that raised posts it on the
callback (the Job has `backoffLimit: 0`), and a console-confirmed command ends
there when it exits non-zero, because re-running it would run a command nobody
is watching. Reclassify re-gates a failed row by hand.

A PR the investigation opens itself — the model calls `github_create_pr` and
then recommends merging it — enters as `pr-open` carrying the URL, the state the
executor's completion would have produced: the reconciler resolves the row on
merge and rejects it on close, the drainer never claims it, and Approve is
refused while the PR is open, because the executor regenerates its own diff and
would open a second one (CFOP-116). Rows from before that fix show the PR their
recommendation names, when it is in the row's own repo, as `named_pr_url` — a
link for the operator, not a tracked PR: the reconciler, the stamp path and the
Approve gate read the column only.

## Components

- **RemediationQueue** (`agent/knowledge_base.py`) — postgres table + ops
  (`queue_remediation`, `claim_next_remediation`, `update_remediation_status`,
  `fail_remediation`, `requeue_stale_remediations`, `reclassify_remediation`,
  `list/get/count`). Pure auto-gate: `remediation_is_auto_eligible`.
- **Feeds** → the queue / investigation pipeline:
  - `needs_action` investigations (`_queue_needs_action_remediation`, CFOP-46):
    the class comes from a valid FIX, otherwise from the CFOP-48 classifier;
    a PR the model opened itself enters as `pr-open` (CFOP-116)
  - deep-investigation results carrying `remediation_class` (`_maybe_queue_remediation`)
  - morning-summary recommendations (`_feed_remediations_from_summary`) — prose,
    not FIX objects; the summary path does not emit a FIX,
    with raw sweep-finding fallback; `investigate`-class recs are **dispatched as
    autonomous investigations**, not queued as needs-human. Mutation-shaped sweep
    recs go through the **CFOP-48 classifier + auto-queue gates** (CFOP-53) —
    only genuinely human-shaped recs enqueue directly as `manual`, and classifier
    degrade/failure falls back to that manual path rather than dropping a finding
  - the console chat's `queue_gitops_patch` tool (CFOP-160), which runs only
    on a turn an admin asked for and only queues `gitops-patch`
  - manual operator-authored: `POST /api/remediations`
- **Phase-B proposer** (`agent/remediation.py`, `_maybe_propose_remediation`)
  — the oldest path, and the only one that opens a PR without a queue row. On
  a `needs_action` investigation about an unschedulable pod it either proposes
  a toleration or declines with the reason: `hostNetwork` / `hostPort` with
  "free ports" declines, a pinned pod whose node is full declines, and only a
  non-pinned pod blocked solely by an untolerated taint gets a patch.
  `remediation.enabled` turns it on as a dry run (the candidate or the decline
  rides on the investigation result); `open_prs` opens a real PR on a
  `cfop/remediate-<namespace>-<workload>` branch of `default_repo`;
  `max_open_prs` (3) caps it, counting every open `cfop/remediate-` PR on
  GitHub, the executor's included. When it opens one, the queue feed
  enqueues nothing ("not enqueuing a second driver"), so that PR is tracked
  only by branch dedupe and the cap: the reconciler never sees it, and it does
  not count against the drainer's cap, which is read from queue rows
  (CFOP-551). `deep_open_prs` routes a deep-investigation diff through the
  same gates and stamps the PR URL on that run's queue row when one was
  written, without moving it to `pr-open`. `enabled`, `open_prs` and
  `deep_open_prs` are in `REMEDIATION_FLAGS`, so they need the `remediate`
  scope; unlike the queue flags they are config only, not console toggles.
- **Worker thread** (`_remediation_worker_loop`) — reaper · recovered-node
  close (CFOP-71) · drainer · PR verify · cockpit reaper · tracker ·
  re-verify · daily trace prune (CFOP-324), each on its own interval, off the
  OODA loop so a long sweep can't starve them.
- **Tracker service** (`tracker/`) — stdlib sibling behind the `cfop-tracker`
  Service; one image, `CFOP_TRACKER_BACKEND` = plane | github | jira. The agent's
  `tracker_sync` tick hands parked rows to it and mirrors the outcome back. See
  [Tracker hand-off](#tracker-hand-off-issue-trackers).
- **Dedupe service** (`dedupe/`, Go, CFOP-509) — decides every remediation
  enqueue (CFOP-538): node collapse (CFOP-71), target fold (CFOP-453/494),
  identifier fold (CFOP-78), exact key, in that order, for all five sites
  alike. The agent sends the candidate row, the open rows and the NotReady
  nodes; the service answers `new` (with the key and host the row takes),
  `fold` (onto `row_id`, with the line and alias to record there) or
  `suppress`; the agent applies the answer under `_remediation_lock`, held from
  the snapshot to the insert, so two enqueues cannot both be told "new". It is
  never held across a model call: a row the CFOP-70 judge must see is decided
  before the judge and again after it, and a fold or repeat whose row closed
  during the call is asked again rather than applied to a closed row. The
  contract is the package doc in `dedupe/doc.go`; the agent's half is
  `agent/dedupe_client.py` and `CFOperator._dedupe_decide`.
  When the service cannot answer, the knowledge base's exact-key check decides
  instead and the row says so (`payload.dedupe.source = "fallback"`): an
  outage can let a duplicate through, never lose a row, and nothing waits for
  the service to come back. `cfoperator_dedupe_decisions_total{source}` counts
  who decided; see [METRICS.md](METRICS.md). The chat tool and the console's
  POST give the node tier no host: an operator's ask is a request, not a
  symptom of a dead node. `CFOP_DEDUPE_URL` (or `remediation.dedupe.url`) names
  the service, which compose and the chart run beside the agent, and
  `CFOP_DEDUPE_SHARED_SECRET` is the `X-CFOP-Token`.
  The cases in `dedupe/testdata/` run against the Go tiers and against the
  agent's Python model of them (`agent/dedupe_reference.py`, test-only), and
  through the agent's real enqueue sites (`agent/test_dedupe_parity.py`).
  `tests/test_dedupe_funnel.py` fails if an enqueue escapes the funnel.
  **The model step** (CFOP-545) covers what the tiers cannot: the same fix
  written twice in different words, or with its target named a different way
  (#400–#402 named plane-pgdb three ways for one `ON DELETE CASCADE`). With
  `remediation.model_dedupe` on, an investigation, sweep-fallback or summary
  enqueue that the tiers call new is shown to the `dedupe` LLM seat with the
  open rows, before the lock is taken, and the model names the row it
  duplicates or none, with one sentence why. In shadow mode that answer is
  recorded on the new row (`payload.dedupe.model`) and changes nothing. With
  `model_dedupe_fold` also on, the funnel folds the enqueue onto the named
  row under the lock (`tier="model"`, the model's sentence in the reason), if
  that row is still open. A failed, malformed or out-of-set answer inserts
  the row. Chat and console asks are never shown to it, and neither is a row
  the node tier is opening as a NotReady node's incident row: the tiers skip
  their own folds for that row, and so does the model. The seat is any
  backend the chain knows, set under Admin → LLM; `agent/dedupe_model.py`
  holds the prompt, and `benchmarks/dedupe_model_eval.py` scores a seat
  against the operator's own duplicate notes before it is used.
- **Executor Job** (`executor/`) — portable, stdlib-only, model-swappable
  (`CFOP_EXEC_LLM_BACKEND` = `anthropic` | `openai` | `claude-cli`; `openai`
  is the OpenAI-compatible shape, covering Ollama, vLLM, llm-gateway,
  OpenRouter and OpenAI itself), or a **chain** of such backends tried in
  order (`CFOP_EXEC_LLM_CHAIN`, from `remediation.executor.llm.chain`): a
  rung is skipped on an HTTP error (body
  kept, so an exhausted credit balance reads as one), an unreachable endpoint, a
  timeout or a bad response, and the completion's `result.llm` says which rung
  answered and why the earlier ones did not. Host actions do not inherit the
  chain: `node_action.llm_chain` is a separate, explicit list, otherwise one rung
  at the node-action floor model. **File-aware two-pass**: list repo manifests →
  LLM picks the file → fetch real content → LLM diffs against it →
  `open_pr_from_diff`. Per-item target repo (`payload.repo`). Read-only toward
  the cluster; slim image (~43 MB).
- **Callback** — executor → `POST /v1/remediations/<id>/complete` → drives the row.
- **Console + read APIs** — see [OBSERVABILITY.md](OBSERVABILITY.md).

## Flags

Resolve **DB setting (`kb.set_setting remediation_<flag>`) → config.yaml**, so
they toggle live (no redeploy) from the console pipeline bar.

| flag | effect |
|---|---|
| `queue_feed` | enqueue remediations from findings |
| `queue_drain` | claim queued items + spawn executors (opens PRs) |
| `queue_reap` | recover dead executor leases |
| `queue_verify` | advance `pr-open` rows by PR merge/close |
| `queue_tracker` | file parked rows to the issue tracker (`needs-human` without a PR → `filed`), mirror PR-open rows, close rows the tracker closed |

Auto-execute gate (enqueue → `queued` vs `needs-human`): class in
`remediation.auto.classes` (default `[gitops-patch, node-action]`) **and**
`risk == low` **and** `confidence ≥ remediation.auto.min_confidence` (default
0.8). The list is config, not a code tuple. `node-action` joined the default
in CFOP-131: the executor has a path for it, and its confidence comes from the
investigation classifier, not a FIX stamp (a `host` FIX still stamps `None`).
Auto-eligible there still means a change record a human approves before
anything runs; a site that wants host actions parked for Approve first removes
it. `k8s-action` left the default (CFOP-128); putting it back is the CFOP-61
unknown, not a stamp. Park-only classes (`k8s-imperative`, `data-fix`,
`external-system`, `manual`) cannot be added from config.

A class is auto-eligible only if the executor can run it. `k8s-action` means
"expressible as a manifest edit" — the executor applies it by opening a PR.
`k8s-imperative` (a one-off kubectl verb: create a Job from a CronJob, delete
a pod, cordon a node) is deliberately **not** auto-eligible and has no runner:
it parks `needs-human`, and reaching the executor by human approval fails fast
naming the missing path rather than spending two LLM passes on a diff that
cannot exist. See CFOP-61.

## Imperative lane change records

`node-action` remediations run a gated command plan over SSH. Console approve
still escalates the queue row; the approval that lets a plan run is a change
record, from the **changerecord** microservice (`changerecord/`), which the
agent finds through `CFOP_EXEC_CHANGE_URL` (also under
`remediation.executor.node_action.change_record.url`).

When the URL is **unset**, a `node-action` is **refused**: the row is parked at
`needs-human` naming the setting to configure, and nothing is spawned (CFOP-131).
The record is the only thing between an approved row and shell on a host, and an
unset URL used to be indistinguishable from an approval. Other classes are
unaffected — `gitops-patch` keeps its own human gate, the PR merge, and drains
normally with no recorder configured.

When the URL is **set**:

1. Agent drain generates a concrete command plan (same allowlist the executor
   uses), then opens a record (`POST /open`) stamping that plan + executor
   image + flag snapshot. The plan is what a human merges.
2. Agent polls `GET /approval/{ref}` each tick; spawn is blocked until a named
   identity is returned. Unapproved records never reach `run_ssh_plan`.
3. Executor runs the **approved plan** (skips LLM planning), then `POST /close`
   with per-command results.

### Console-confirmed host writes (CFOP-442)

An admin chatting in the console is not refused a host change. A write-shaped
`ssh_execute` command (the same classifier unattended runs use), and every
`ssh_docker_restart` / `ssh_restart_service`, pauses the turn and shows the
admin the host, the exact command and why it counts as a write. **Run**
executes that command once through this lane; **Decline**, Stop, or five
minutes without an answer runs nothing.

On Run, the agent:

1. records the row already `claimed`, `payload.source: console-chat-confirm`
   (the drainer never sees it, the open-PR cap does not apply);
2. opens the change record **pre-approved** (`/open` with an `approval` naming
   the admin): the GitHub recorder commits it straight to the base branch and
   opens no PR, because a person already approved this exact command;
3. spawns the executor Job, which runs the command verbatim as the write
   identity. No allowlist, deny list or metacharacter rule applies: those bound
   plans nobody read. Exit 0 is `resolved`; anything else is `failed`, never
   retried and never `needs-human` (the admin already has the result);
4. polls the row and hands the result back to the model in the same turn.

What still applies: the node-action kill-switch, and a configured recorder (a
confirmed command is recorded before it runs). `fail_remediation` never
re-queues a confirmed row, so the reaper cannot run it a second time. A
recorder from before this change ignores the approval and opens a PR; the
agent fails the row instead of waiting on that merge.

Who can confirm: a console admin **session**. A `remediate` token is an admin
with nobody at a console, so its host writes are refused with the command that
would have run. Members and verify-only turns never reach the confirm.

The host bound is the write identity's sudoers (homelab-infra
`ansible/files/sudoers-cfop-nodeaction`, blanket since HOMELAB-44).

### Microservice swap model

One ClusterIP **Service** (`cfop-changerecord`); swap the **Deployment image** to
change backends — github today, snow/jira later. Agent and executor only speak
the 3-endpoint HTTP contract; there is no `github|snow|jira` switch in either.

| image | approval meaning |
|---|---|
| `cfoperator-changerecord` (github) | record PR under `change-records/`; merge = approve. A pre-approved `/open` (console-confirmed) commits to base, no PR |
| snow / jira (later) | ticket state from `CFOP_EXEC_CHANGE_APPROVED_STATE` / `_CLOSED_STATE` on the recorder |

Approved/closed state names stay **env on the recorder Deployment**, not in the
agent or executor.

Auth: when `CFOP_CHANGERECORD_SHARED_SECRET` is set on the recorder, `/open`,
`/approval/{ref}`, and `/close` require `X-CFOP-Token` (same idiom as
`CFOP_COMPLETION_SHARED_SECRET`). `/healthz` stays open. Wire the secret into
the agent Deployment and the executor Job (via `cfoperator-secrets`).

**GitHub close note:** after merge, `close()` commits the outcome onto the
**base** branch (the merged record file). That commit fails under branch
protection on `main` — either allow the recorder bot to push to base, or treat
close as best-effort and rely on the PR conversation / agent result for
evidence until a follow-up lands a PR-based close path.

### Tracker hand-off (issue trackers)

The problem this solves (CFOP-170): a `needs-human` row with no PR produced no
outbound signal and sat in the console's active list, where a human opened it
and iterated with the LLM again — tokens spent on work the pipeline had already
given up on. Now the row is **handed off**.

| row | tracker item | row after |
|---|---|---|
| `needs-human`, no PR | created, **priority low**, once the [pre-filing check](#checked-before-it-is-filed-cfop-845) has passed it | `filed` — out of the active list, into the console's *Filed to tracker* section with its key |
| `needs-human` with a PR, or `pr-open` | created, **priority high**, linked to the PR | unchanged; a `pr-open` row stays the PR reconciler's, a `needs-human` one stays parked |
| `filed`, item marked done in the tracker | — | `resolved` (`result.resolved_by = tracker`) |
| `filed`, item cancelled or deleted | — | `rejected` |
| `filed`, Approve in the console | told "handed to the executor" | `queued` (the usual path; a decline re-parks and re-files) |
| `resolved` / `rejected` in the console | transitioned, with the note | unchanged |

Priority follows the PR, not the risk: a PR is something a human can merge
now; everything else is backlog. `filed` is **non-terminal** on purpose — a
recurrence folds into the filed row (dedupe) instead of filing a second item,
and a recovered node closes a filed row like any other paperwork row.

**Shape.** Same as the change recorder: a stdlib sibling service, one
ClusterIP Service (`cfop-tracker`, port 8092), a small HTTP contract, the
tracker's credential only in that pod, `X-CFOP-Token` when
`CFOP_TRACKER_SHARED_SECRET` is set. Unlike the change recorder it is **not a
gate**: nothing in the agent waits on it, an unset `CFOP_TRACKER_URL` makes the
tick a logged no-op, and a failed call leaves the row where it was with the
error on `result.tracker`. A failed row backs off (60 s × 2^failures, about an
hour at most) and is never dropped for good: a create after an outage and a
transition after a console Resolve both happen once the backoff passes.
Transitions change state first and post the note second, so a retry can repeat
a note but never skip a close.

One image, the backend by env — a deliberate deviation from the recorder's
image-per-backend model: three ~100-line REST adapters do not earn three
Dockerfiles and CI jobs, and the contract stays backend-free so an image swap
remains possible.

| route | body | returns |
|---|---|---|
| `POST /items` | `{remediation_id, title, body_markdown, priority, labels[], links{console_url, pr_url}, …}` | `201 {ref, url, key, backend}` |
| `POST /items/{ref}/comment` | `{body_markdown}` | `200` |
| `POST /items/{ref}/transition` | `{state: resolved \| rejected, note}` | `200`; `400` when the backend does not offer that state |
| `GET /items/{ref}` | — | `{state: open \| resolved \| rejected, url, key, updated_at}` |

| backend | env | how states map |
|---|---|---|
| `plane` | `PLANE_BASE_URL`, `PLANE_API_KEY`, `PLANE_WORKSPACE_SLUG`, `PLANE_PROJECT_ID` | by state **group** (`completed` / `cancelled`) unless `CFOP_TRACKER_RESOLVED_STATE` / `_REJECTED_STATE` name a state; never lists issues (Plane CE ignores PQL silently) |
| `github` | `GITHUB_TOKEN`, `CFOP_TRACKER_GITHUB_REPO` | `state_reason` completed / not_planned; priority becomes a `priority:<x>` label. Use a **private** repo — the item body is operator-visible data |
| `jira` | `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY` | transitions looked up by name (`Done` / `Won't Do` by default). **Shape only — not live-tested**; the capability matrix says so until a trial runs it |

`CFOP_TRACKER_LABELS` (comma list) is added to every item. What goes out is
built agent-side (`agent/tracker_item.py`): title, why it parked, the
recommendation, steps, links, a footer with the dedupe key. `rendered_context`
— raw tool output — never does, and everything else passes a credential scrub.

### Re-verifying what was filed (CFOP-185)

`filed` is where a row goes to be forgotten. Nothing in the agent re-reads one,
and the first hand-audit of the homelab fleet (2026-09-10) found that six filed
rows were really **three** that had fixed themselves overnight, **two** that
were false diagnoses from the local reporter, and **one** that needed a person.
Re-checking all six is what surfaced that, and `remediation.queue_reverify` is
that re-check as a tick.

Every ~15 minutes it takes the filed rows that are due, asks one question per
row — *does this recommendation still stand?* — and acts:

| verdict | row | issue |
|---|---|---|
| the condition is gone | `resolved` (`result.resolved_by = reverify`) | transitioned by the tracker tick, note attached |
| the evidence contradicts the diagnosis | `rejected`, plus an `antipattern` learning | transitioned, note attached |
| still holds, or unsettleable read-only | unchanged | a comment saying what was checked |

Three properties carry it, and none of them is prompt wording:

**A different seat.** The pass runs on the judge rung (CFOP-70/121), and
`_judge_is_self_review` refuses a peer that is the reporter's own vendor. The
failure being hunted is a model's confidently wrong call, so that model is the
wrong one to ask. No eligible peer means the row is left filed.

The tick calls `_chat_with_tools` per peer and walks the rung itself, rather
than `_chat_with_tools_with_fallback` — that wrapper's chain is
`chosen → ollama → groq → xai → anthropic → openrouter`, so an unreachable
frontier peer would land the pass on the local primary whose judgement is the
thing under review. Failover
is on unreachability only: a peer that *answered* badly does not advance, and
the note names the peer that actually replied, never the one we meant to ask.

**Read-only, enforced by the registry.** The pass runs under
`ToolPolicy(verify_only=True)`: `get_schemas` withholds mutating tools and
`execute` refuses them anyway. `ssh_execute` stays offered, because the checks
a verification needs *are* ssh one-liners, and each command is classified by
`ssh_mutation_reason` at execute time — `systemctl is-active` runs,
`systemctl restart` is refused. The row's proposed steps are what the pass
checks, never what it runs. Investigations, sweeps and triage run under the
looser `UNATTENDED` policy (CFOP-240): the same classifier, plus `k8s_exec_pod`
command-gated and the writes a person's gate stands behind (`store_learning`,
`github_create_pr`). What is fail-closed is the registry's tool list. What a
command-gated tool runs is judged by a denylist: a script, an interpreter
one-liner or a database client is not recognised and runs. The SSH user's
sudoers on each host is what bounds that.

**Fails open.** The exact inverse of the mutation judge, for the same reason
stated the other way round: there, not parking risks an unreviewed cluster
change; here the row is already parked and the issue already filed, so an
unavailable peer, an unparseable verdict, a close with no note or a raising
tool all leave the row exactly as it was. Closing a row wrongly loses a real
problem; leaving it costs one cycle.

The backend never appears in this path. The tick closes the **row**; the
tracker tick above transitions whatever holds the item, so this works
unchanged across `plane`, `github`, `jira` and whatever lands next. The one
thing it does reach the tracker for is the `open` case, to comment without
closing — which is precisely what an out-of-process script cannot do, since no
console route annotates a row it is not closing.

Toggleable live from the console like the other queue flags (the `re-verify`
chip), so it is wired through `REMEDIATION_FLAGS`, `CFOperator._REMEDIATION_FLAGS`
and `FLAG_LABEL` alike.

#### Checked before it is filed (CFOP-845)

Re-checking after the hand-off means every row becomes an issue first. Over 30
days on the homelab fleet that was 192 issues, and the pass closed **133** of
them on its first look, a median of 1.2 hours after the row was written: 80
diagnoses that were never true and 53 conditions that had cleared. Somebody
still had to read each one.

So while `queue_reverify` is on, the hand-off waits for that same pass:

| step | what happens |
|---|---|
| the tracker tick sees a `needs-human` row with no PR and no item | stamps `result.prefile.held_since` and leaves it parked (`action="hold"`) |
| the row is `min_age_seconds` old | the re-verification tick checks it, ahead of any filed row |
| verdict `resolved` or `rejected` | the row closes with the note (and the learning). **No item is ever created** |
| verdict `open` | the verdict and note land on `result.reverify`; the next tracker tick files the row, and the item opens with a *Checked before filing* section |
| no verdict within `max_hold_seconds` of the stamp | the row is filed unchecked (`action="create_unverified"`), its item says so, and the pass re-checks it later as a filed row |

It fails open for the same reason the pass does: no eligible peer, an
unreachable one or an unparseable answer must never lose a finding. The hold is
timed from its own stamp rather than the row's age, so a row re-parked days
after it was written still gets its check.

What is not held: a row with a PR (filed at once, priority high), a row that
already has an item and parks again, and everything when `queue_reverify` is
off or no tracker is configured.

The rule is in `tracker_sync.decide()`, not in the SQL that lists rows for the
tick. Held rows cost no tracker call, so the tick reads past them instead of
letting them use up `max_tracker_per_tick`. A held row stays `needs-human`; the
console says it is being re-checked rather than adding a status for an hour's
wait.

Measure it with `cfoperator_remediation_reverify_total{stage="prefile"}`: a
`resolved` or `rejected` there is an issue that was never filed.

Config: `remediation.queue_reverify` (off by default, `remediate` scope),
`max_reverify_per_tick` (2), `remediation.reverify.min_age_seconds` (3600, so a
row is not re-read against evidence the investigation just wrote),
`recheck_after_seconds` (86400, so an `open` row rotates daily rather than
every tick), `max_iterations` (10), `max_hold_seconds` (7200, the longest a row
waits for its pre-filing check), and
`ooda.remediation_reverify_interval_seconds` (900). The tick is
`agent/reverify.py`; state lands on `result.reverify`. Counter:
`cfoperator_remediation_reverify_total{outcome, stage}`.

Agent side: `remediation.tracker.url` / `CFOP_TRACKER_URL`,
`remediation.tracker.console_url` / `CFOP_CONSOLE_URL` (the public console
address for links; never guessed, omitted when unset), `max_tracker_per_tick`,
`ooda.remediation_tracker_interval_seconds` (60). The tick is
`agent/tracker_sync.py`; its decision table is `decide()`.

## Safety model

Single-file diffs only (multi-file → `needs-human`), exact-context apply (drift →
decline), secret-path refusal, branch dedupe, per-tick + retry caps, read-only
executor SA, and **human merge is the only mutation path** for GitOps classes.
Node-actions additionally require change-record approval, and are refused
outright when `CFOP_EXEC_CHANGE_URL` is unset (CFOP-131). A console-confirmed
host write's approval is the admin who clicked Run, recorded on the change
record before it runs.

## Deploy

CI (`build-cfoperator-main.yml`) builds `cfoperator`, `cfoperator-worker`,
`cfoperator-executor`, `cfoperator-changerecord` (from `changerecord/`) and
`cfoperator-tracker` (from `tracker/`), the last two on a floating `:main` tag
like the worker/executor. It also builds `cfoperator-dedupe` (from `dedupe/`),
which the deploy bump pins to the agent's own `main-<sha>` rather than letting
it float (CFOP-514): the service decides what the agent enqueues (CFOP-538),
and the request it reads and the answer the agent applies are one contract
(`dedupe/doc.go`), held to the same `dedupe/testdata/` cases on both sides at
each commit, so they must run one commit's code. RBAC + config live in the
private `cfoperator-deploy` repo: `cfoperator-executor` read-only SA, the
`remediation:` config block, and `cfoperator-secrets` (`GITHUB_TOKEN`,
`ANTHROPIC_API_KEY`, `CFOP_COMPLETION_SHARED_SECRET`, and optionally
`CFOP_CHANGERECORD_SHARED_SECRET`). Wire `CFOP_EXEC_CHANGE_URL` and the
changerecord shared secret into the **agent** Deployment (not only Job env)
when using change records. For the tracker: a `cfop-tracker` Deployment +
Service with the backend env above and its own secret, and `CFOP_TRACKER_URL`,
`CFOP_CONSOLE_URL` and `CFOP_TRACKER_SHARED_SECRET` on the agent Deployment —
secret PR first, manifest PR second. After an executor code change, wait for the
`build-executor` job before re-queuing (else the Job pulls the prior `:main`).

## Operate

- Console: `:8083/remediations` (worklist + actions + flag toggles),
  `:8083/investigations` (outcomes + drill).
- APIs: `GET /api/remediations[/<id>]`, `GET /api/investigations[/<id>]`,
  `POST /api/remediations` (create), `.../<id>/{approve,resolve,reject,reclassify}`,
  `GET/POST /api/remediation/flags`, `POST /api/remediation/run-feed`.

## Known gaps

- Executor declines genuinely multi-file fixes (single-file gate) → `needs-human`.
- Orphaned `in_progress` investigations after a pod roll (in-memory queue) — a
  startup reaper for stale rows would mop these up (not yet built).

## History and design decisions

The pipeline began in June 2026 as one narrow proposer (unschedulable pod →
toleration PR) and grew the queue, the executor and the FIX contract around
it. The design doc for that first phase is folded in here; what it got right
still holds, and what it planned and never built is listed so it stops being
rediscovered.

**Decisions that still hold.**

- **A PR, not `kubectl edit`.** The homelab cluster is pure ArgoCD GitOps, so
  git is the source of truth: an imperative change to a resource's spec is
  drift, and ArgoCD reverts it within minutes. A declarative fix therefore
  goes branch → commit → PR → human merge → sync. The PR is not a nicety; it
  is the only mechanism that sticks, and the merge is the safety valve.
- **Decline first, and read before proposing.** The first real case
  (adguardhome, 2026-06-04) looked like a missing toleration and was not: the
  pod was pinned and on `hostNetwork`, and was unschedulable because of a
  host-port conflict. The naive toleration would have pushed a DNS server onto
  a tainted GPU node. That is where the proposer's decline rules come from,
  and later the FIX contract's `observed` field and the observed check.
- **The agent drives remediation off the investigation, not the event
  runtime.** `_TRIAGE_VALID_ACTIONS` (`event_runtime/http_actions.py`) is
  frozen to `log_only`, `notify`, `investigate`, `escalate`; `open_pr` is a
  registered handler (`event_runtime/github_actions.py`) that triage cannot
  select. The investigation result carries the evidence a fix needs, and a
  triage decision does not.
- **A claimed `resolved` is checked (B1).** `_verify_investigation_outcome`
  re-reads the pod an alert pins to and downgrades `resolved` to
  `needs_action` when the pod is not healthy, because the model can call an
  alert resolved having only recommended the fix.
- **The agent's PR token is its own.** The runtime `GITHUB_TOKEN` in
  `cfoperator-secrets` has `repo` scope and is distinct from CI's
  `DEPLOY_PAT`, so turning on `open_prs` needed no new credential.
- **No silent caps.** When the pipeline declines (low confidence, too big,
  secret-adjacent, capped) it says why. That survives as the proposer's decline
  reasons and the executor's `needs-human` detail strings.

**Rejected.**

- **Auto-merge for the lowest-risk classes**, planned for a Phase C. Dropped
  rather than built: the merge is the named human behind a GitOps change, and
  the lowest-risk classes are exactly the ones the auto gate already drains
  with nobody watching, so auto-merging them would remove the last person in
  the loop.
- **Imperative fixes that auto-apply once trusted.** The first design had two
  classes, imperative ("kick it": restart a pod directly) and declarative
  (PR-gated), and expected the first to run unattended eventually. Unattended
  runs observe and do not change (CFOP-240): a pod restart parks as
  `k8s-imperative`, and a host restart is a `node-action` behind a change
  record or a console-confirmed write. The two classes became seven queue
  classes and six FIX kinds.

**Trail.**

- 2026-06-04 — Phase A (`STATUS` + `RECOMMENDATION`, the `needs_action`
  outcome), B1, and the Phase-B proposer, enabled in prod as a dry run.
- 2026-06-05 — `max_open_prs`; the write path smoke-tested against
  homelab-infra (PR #40); `open_prs` on.
- 2026-06-11 — the deep-investigation tier; `deep_open_prs` puts its diffs
  through the same gates.
- 2026-06-18 — the remediation queue and the portable executor (#44), which
  writes its own single-file diff, so a new fix shape stopped needing a
  proposer of its own.
- 2026-08-18 — the whole chain ran live for the first time (investigation →
  classifier → row #42 → Approve → executor → homelab-infra PR #97), after
  CFOP-48 to CFOP-51 fell to that run.
- 2026-08-23 — the FIX contract (CFOP-80) replaces classifying prose on the
  investigation feed.
- 2026-08-31 — a `node-action` with no change recorder is refused (CFOP-131).
- 2026-09-30 — unattended runs observe and do not change (CFOP-240).

**Not built.**

- `open_pr` in the event runtime's triage vocabulary: not needed while the
  agent drives remediation off the investigation result.
- More proposer fix classes (resource limits, image pins): superseded by the
  executor's diff pass, which handles any single-file manifest edit. The
  proposer stays toleration-only.
- Watching the finding clear after a merge. The reconciler resolves the row on
  merge and enqueues a `verify remediation #N` investigation, but nothing reads
  that investigation's outcome back onto the row, so a merge that did not fix
  the condition shows up only as that investigation's own outcome, never as a
  reopened row.
- Queue tracking for the proposer's own PRs (CFOP-551).
