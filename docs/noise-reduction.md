# Noise reduction — signal over a sea of red

**Problem:** every anomaly → investigate → `needs_action` → red notification. Result
is alert fatigue. A healthy pod with one old recovered restart (faster-whisper:
healthy 20h, restartCount 1, exit 255) should never page red.

**Principle:** **red = "broken right now and a human must act."** Almost nothing
clears that bar. Everything else is recorded quietly, batched into a digest, or
downgraded. Severity = urgency-to-act, gated on *current* state, surfaced on a
channel proportional to severity. The real-time gate does not hold critical
alerts to that bar: severity `critical` always pages, even when the
investigation concluded `resolved`, because `_is_realtime_worthy` checks
severity before outcome (Tier 2c below).

The levers mostly already exist (triage, `file-backed-cooldown`, finding-status
API `acknowledged`/`false_positive`, the morning-summary digest) — they're just
not tuned for signal.

## Tiers

### Tier 1 — kill the biggest noise class (deterministic, in the agent)
Both gate on the same precise condition: **the alert is about a recoverable
runtime condition (restart / terminated / exit code / not-ready / crashloop /
oomkill) AND the pod is healthy right now.** A healthy pod that's genuinely
mis-configured (a non-runtime concern) still gets `needs_action`.

- **1a — state-aware downgrade.** Mirror of B1: after classification, downgrade
  `needs_action → monitoring` when the condition has recovered. (B1 already does
  the opposite: `resolved → needs_action` when still broken.)
- **1b — early-exit / don't investigate healthy things.** *Before* the LLM loop,
  if the pod is healthy-now + recovered + (restart class: last restart older
  than 600s *and* lifetime rate ≤ 6/day; probe class: Ready held 600s),
  short-circuit to `monitoring` with a logged reason and a lightweight
  investigation record. Skips the expensive investigation (227s/882s) and never
  generates a `needs_action`. A restart in the last window, or a slow crash
  cycle, still investigates — 1a is the safety net for those.

### Tier 2 — match channel to severity (stops the *red*, not the signal)
- **2c — severity→channel mapping.** Real-time red only for `escalate` /
  broken-now. `monitoring` + recovered findings route to the morning-summary
  digest instead of an instant page.
- **2d — recurrence suppression.** A finding that recurs every sweep (as svclb
  did) notifies once, then stays quiet until its state changes or severity
  escalates. Honor `acknowledged`/`false_positive` finding status so dismissed
  items don't return red.

### Tier 3 — learn the cluster's known noise
Feed `acknowledged`/`false_positive` findings into the KB so the agent learns
this cluster's benign patterns (the exit-255/Unknown-restart class is endemic
here — power-outage aftermath, SD flakiness).

## Status
- **Tier 1 (1a + 1b): implemented, default-on** (`ooda.noise.enabled: true`,
  `recovered_restart_stable_seconds: 600`, `recovered_restart_max_per_day: 6`).
  `_recovered_and_healthy()` + `_early_exit_monitoring()` in `agent/agent.py`;
  tests in `agent/test_noise_filter.py`. faster-whisper-class alerts now
  early-exit to `monitoring`. Restart-class flapping is two signals, both of
  which must say settled: last-restart age (`lastState.terminated.finishedAt`)
  catches a flap inside the 600s window, and lifetime rate (`restartCount /
  pod age` via `status.startTime`) catches a cycle longer than the window
  (periodic OOM, a leak that takes ~20 minutes). CrashLoop backoff caps at 5
  minutes, so it cannot outrun the age window; the rate gate is for the slower
  cycle. Lifetime `restartCount` alone is not the signal (CFOP-150): camera-api
  (count 13, last termination 87 days ago, ~0.15/day) clears both gates; a
  20-minute crash cycle (~72/day) does not.
- **Tier-1 extended to the probe class + sweep-authored prose (CFOP-21).**
  Tier-1 was dead for everything the *sweep* wrote, because two independent
  gates both missed: the trigger vocabulary carried no probe/readiness wording,
  and `_identify_pod` only parses two structured shapes while sweep findings
  are free-form LLM prose. Six investigations (~11 min of model time) ran on a
  `plane-api` readiness probe that never once took the pod out of Ready.
  - `_RECOVERABLE_TRIGGER` now also covers `readiness|liveness|startup probe` —
    the three kubelet probe types named explicitly. Bare `probe` / `unhealthy`
    were deliberately rejected: they reach findings that are not about a kubelet
    probe ("unhealthy upstream", "volume unhealthy", a blackbox probe against an
    external URL), where the named pod being Ready says nothing about whether
    the reported problem is real.
  - `_resolve_pod_from_cluster()` pins the pod by matching a workload name from
    the prose against live cluster state, and gives up unless exactly one
    workload — and one pod of it — matches. It is called *only* from the noise
    filter; `_identify_pod` stays narrow because B1 and the Phase-B remediation
    proposer share it.
  - New guard, because widening into the probe class removes the old one: a
    readiness probe restarts nothing, so last-restart age cannot tell a
    settled pod from a flapping one. The probe class instead requires
    the `Ready` condition to have held for `recovered_ready_stable_seconds`
    (default 600) — a real flap transitions that condition, a probe failing
    below `failureThreshold` never does. Unknown transition time ⇒ don't filter.
- **Tier-1 coverage extended to the sweep + correlation paths** (the gaps
  observation exposed): the noise filter only covered the alert/investigation
  path, so the *sweep* kept re-flagging recovered restarts (faster-whisper) and
  *previously-persisted* false correlations kept generating insights.
  - Sweep findings: ground-truth suppressor drops "last restart aged out +
    pod healthy now" findings (`_restart_finding_is_noise`).
  - Correlations: `service_correlations` is synced to the 30-day failure
    window each sweep (`sync_service_correlations`, CFOP-568), so a pair the
    window no longer supports — ephemeral CronJob services included — is
    deleted, and a pair's count is the co-failures in the window, not the
    number of sweeps that saw it.
- **Correctness fix (feeds every tier): Job/CronJob churn no longer read as
  failure.** Ephemeral CronJob-run pods (`<name>-<timestamp>-<hash>`) come and go
  by schedule; the container-baseline diff was recording their disappearance as
  `container_change` drift, which surfaced as false "stopped" findings and false
  "co-failure" correlations (e.g. freshet-alerter ↔ ingest). Now filtered at the
  baseline (`_update_baselines`) and at correlation read-time
  (`find_service_failure_patterns`) via `is_ephemeral_job_pod()`. A completed
  job is success, not drift.
- **A replaced pod is not a failed one (CFOP-568).** The same baseline diff
  records a rollout as the old pod `removed` and the new one `added`; read as
  failure, every deploy of the four cfoperator Deployments became a "cascade"
  and the correlation pass wrote ~900 learnings about it. `drift_failed_services`
  counts a service only when it went away with nothing in its place, and the
  pass now refuses an insight about a set of services that already has a
  correlation learning, deprecated ones included, however it is worded.
- **Tier 2c (severity→channel): shipped.** Real-time Slack now only for act-now
  classes (critical at any outcome, escalated, needs_action, failed, and plain
  warning findings). Routed to the digest (suppressed real-time, still in
  activity/history + morning summary), when the severity is below critical:
  resolutions, recovered `monitoring`, `resolved`, and `info`. Two surfaces gated:
  - event_runtime completions/findings — `_is_realtime_worthy()`; toggle with
    `CFOP_DIGEST_LOW_SEVERITY=0` (default on).
  - agent correlation insights — stored as learnings, suppressed real-time;
    re-enable with `notifications.realtime_correlation_insights: true`.
  Caveat: the "digest" is the existing morning summary + queryable history; a
  richer real-time-suppressed roll-up can come later.
- **Tier 2d (recurrence suppression): shipped.** `RecurrenceSuppressionPolicy`
  (event_runtime) — a recurring identical finding (same fingerprint) notifies
  once, then stays quiet for a long window (default 6h; critical 30m). Sweeps
  re-emit findings every ~90–150 min; the 5-min cooldown was too short.
  Escalations bypass automatically (severity is part of the fingerprint, so
  warning→critical is a new fingerprint). Toggle via
  `CFOP_EVENT_RUNTIME_RECURRENCE_WINDOW_SECONDS` (default 21600, 0 disables);
  the critical window is `CFOP_EVENT_RUNTIME_RECURRENCE_CRITICAL_SECONDS`
  (default 1800). Dismissed findings (`acknowledged`/`false_positive`) never
  reach this policy: the agent skips them at post time (Tier 3 below).
  "Identical" is literal for a sweep finding. It carries no fingerprint of its
  own, so the fingerprint is a hash that includes the finding's wording, and a
  finding the model words differently on the next sweep is a new one to this
  policy and to the cooldown (CFOP-890 records the measurement).
- **One alert per workload per sweep (CFOP-890): shipped.** Sweep phases
  overlap, and three of them noticing one crash-looping pod used to post three
  alerts and start three investigations. After verification, a finding that
  names exactly one Deployment, StatefulSet, DaemonSet or CronJob (by its name
  or by one of its pods' names, checked against the cluster snapshot) is tagged
  with it, and `_post_findings_to_event_runtime` posts one alert per tagged
  workload: the most severe finding, with the others under
  `details.also_reported`. A finding that names two workloads, or none, is
  posted on its own as before. So is everything when a controller kind cannot
  be listed. It joins findings within one sweep only. The same workload on the
  next sweep is still a new alert.
- **Tier 3 (learn known noise): shipped (deterministic form).** Dismissals
  (`acknowledged`/`false_positive`) now generalize at the *pattern* level via a
  count-insensitive signature (`normalize_finding_signature`: digits→N) — so
  dismissing "restarted 11 times" also suppresses the future "restarted 14
  times" variant, not just the exact string (#17). Applied in
  `_post_findings_to_event_runtime` alongside id/exact-summary matching.
  Deterministic and per-resource (the resource name stays in the signature, so
  it won't over-suppress a different resource). A semantic/embedding-based
  cross-resource version is a possible future step but carries over-suppression
  risk, so it's deliberately not done.

## Notes
- 1b doubles as the long-wanted **early-exit guard** for over-investigation.
- Deterministic on purpose — no new LLM unpredictability in the noise filter.
- Config: `ooda.noise` (thresholds) — default-on, conservative thresholds.
  `enabled` (true), `recovered_restart_stable_seconds` (600, restart class),
  `recovered_restart_max_per_day` (6, restart class),
  `recovered_ready_stable_seconds` (600, probe class). The retired
  `recovered_restart_threshold` (lifetime count) is ignored if still present
  in a live config.
- The filter's bias is asymmetric on purpose: when it cannot pin exactly one
  pod, or cannot tell how long that pod has been Ready, or cannot tell when
  it last restarted / how old the pod is, it does **not** fire. A missed
  filter costs one redundant investigation; a wrong one silences a real
  alert. The restart-class rate gate is the same bias in the other direction
  from age-alone: a cycle slower than 600s but faster than six restarts per
  day of pod life still investigates.

## Known data gap: stored outcomes before 2026-08-09 (CFOP-20)

`needs_action` was missing from `VALID_OUTCOMES` and from the
`investigations.valid_outcome` CHECK constraint, so `normalize_outcome()` fell
through to its default and **every** `needs_action` investigation was persisted
as `monitoring`. Fixed 2026-08-09; rows written before then are not corrected.

What this means when reading history:

- A stored `monitoring` before that date may have been either a real
  `monitoring` or a `needs_action`. The two are not distinguishable from the
  `outcome` column alone — `findings.response` still carries the literal
  `STATUS: needs_action` line if a row ever needs to be re-derived.
- No backfill was done, deliberately: re-deriving from prose would manufacture
  precision the column never had.
- Live behaviour was never wrong. Paging (`_is_realtime_worthy`) and the Phase-B
  remediation gate read the in-process outcome, not the stored row, which is
  exactly why this went unnoticed. The damage was to anything reading rows back:
  the console, `/api/investigations`, and the "similar past investigations"
  context block that feeds the triage precedent rule.
- So treat pre-fix `monitoring` counts as an upper bound, and pre-fix
  "this pattern was previously classified `monitoring`" triage reasoning as
  unreliable.
