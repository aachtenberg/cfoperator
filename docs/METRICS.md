# CFOperator Metrics Reference

## Overview

CFOperator exposes Prometheus metrics at `http://<cfoperator-host>:8083/metrics` for comprehensive observability.

The portable event runtime also exposes Prometheus metrics at `http://<event-runtime-host>:8080/metrics` when running via `python3 -m event_runtime`.

> **A metric missing from `/metrics` is not necessarily missing from the build.**
> `prometheus_client` emits nothing for a *labelled* metric until some label
> combination has been observed, so a counter that has not fired since the pod
> started is simply absent. Scraping a live endpoint tells you what has
> happened, not what exists — check the declaration before concluding a metric
> was removed.

## Event Runtime Metrics

### Runtime Health
```promql
cfoperator_event_runtime_up
cfoperator_event_runtime_info_info
cfoperator_event_runtime_last_poll_timestamp_seconds
```

`cfoperator_event_runtime_up` is **self-reported**: set on `start()`, cleared only
on a graceful `stop()`. A crash, OOM or lost node never writes 0 — the series just
ends. **Do not alert on its value.** `max_over_time(...) < 1` returns an empty
vector for an absent series, so it cannot fire for the failure it looks like it
covers (HOMELAB-15). Use `up{}` for "is it gone".

`cfoperator_event_runtime_last_poll_timestamp_seconds` answers the question `up{}`
cannot: *is it still working?* It is labelled by `source` and advances only after
that source has been polled without raising, so a runtime that is alive with a
wedged source goes stale instead of looking healthy. Alert on age, never on
presence:

```promql
time() - max by (source) (cfoperator_event_runtime_last_poll_timestamp_seconds) > 300
```

The label is not decoration. An **unlabelled** Gauge is exported from
registration with the value `0.0`, which would make that query `~1.7e9 > 300` —
true — on every scrape between process start and the first successful poll, so
every deploy would flap. Labelled, no child series exists until the first
`.set()`, and the query is an empty vector until there is something real to say.
Keep that property if you add timestamp metrics of your own.

For liveness that survives losing the cluster entirely, the runtime can also push
to an external dead-man's-switch — see `event_runtime.heartbeat` in
[config-reference.md](config-reference.md). That path emits no metric by design:
a signal that depends on this cluster cannot report this cluster being gone.

The doubled suffix is real, not a typo here: the code declares
`Info("cfoperator_event_runtime_info")` and `prometheus_client` appends `_info`
to every Info metric, so the exposed series is `..._info_info`. The agent's
equivalent declares `Info("cfoperator_agent")` and exposes
`cfoperator_agent_info`, which is the intended idiom. Documented as exposed
rather than as intended — a query written from the tidier name returns nothing.

### Alert Throughput
```promql
cfoperator_event_runtime_alerts_received_total{severity="warning",source="manual"}
cfoperator_event_runtime_alert_results_total{status="completed",action="investigate"}
cfoperator_event_runtime_alert_processing_seconds
```

### Queue Performance
```promql
cfoperator_event_runtime_queue_size
cfoperator_event_runtime_queue_capacity
cfoperator_event_runtime_queue_oldest_age_seconds
cfoperator_event_runtime_queue_enqueued_total
cfoperator_event_runtime_queue_rejected_total
cfoperator_event_runtime_queue_wait_seconds
cfoperator_event_runtime_queue_processing_seconds
cfoperator_event_runtime_jobs{status="queued"}
cfoperator_event_runtime_job_results_total{status="completed"}
```

### Replay and Persistence
```promql
cfoperator_event_runtime_replay_attempts_total{sink="postgres",result="success"}
cfoperator_event_runtime_replay_events_total{sink="postgres",result="success"}
cfoperator_event_runtime_replay_batch_size{sink="postgres"}
cfoperator_event_runtime_events_recorded_total{event_type="alert_received"}
```

### Decisions, Notifications and Completion
```promql
cfoperator_event_runtime_decisions_total{action="investigate"}
cfoperator_event_runtime_notifications_sent_total{result="success"}
cfoperator_event_runtime_scheduled_tasks_total{result="success"}
cfoperator_event_runtime_completion_requests_total{outcome="recorded"}

# Triage decisions the deep-investigation tier rewrote to deep_investigate,
# by the action they replaced (CFOP-163; before this the reroute was a log line)
cfoperator_event_runtime_deep_reroutes_total{from_action="escalate"}
```

`completion_requests_total` counts `POST /v1/investigations/{alert_id}/complete`
by outcome — the callback the agent uses to close an investigation out.

### Bare-Metal Host Observability
```promql
cfoperator_event_runtime_host_discovery_runs_total{provider="local-host-stats",result="success"}
cfoperator_event_runtime_host_discovered_targets{provider="prometheus-host-stats"}
cfoperator_event_runtime_host_discovery_timestamp_seconds{provider="prometheus-host-stats"}
cfoperator_event_runtime_host_observation_runs_total{provider="ssh-host-stats",result="error"}
```

### Useful Queries
```promql
# Alerts per minute
sum(rate(cfoperator_event_runtime_alerts_received_total[5m])) * 60

# P95 runtime alert latency
histogram_quantile(0.95,
  sum by (le) (rate(cfoperator_event_runtime_alert_processing_seconds_bucket[5m]))
)

# Queue reject rate
sum(rate(cfoperator_event_runtime_queue_rejected_total[5m]))

# P95 queue wait latency
histogram_quantile(0.95,
  sum by (le) (rate(cfoperator_event_runtime_queue_wait_seconds_bucket[5m]))
)

# Replay activity by sink
sum by (sink, result) (rate(cfoperator_event_runtime_replay_attempts_total[5m]))

# Host observation failures by provider
sum by (provider) (rate(cfoperator_event_runtime_host_observation_runs_total{result="error"}[15m]))

# Time since last successful host discovery
time() - max by (provider) (cfoperator_event_runtime_host_discovery_timestamp_seconds)
```

### Suggested Alert Rules

Import or adapt [observability/event-runtime-alert-rules.yml](../observability/event-runtime-alert-rules.yml) for the portable runtime. Its `cfoperator-event-runtime` group alerts on:

- runtime down (`up{}`, not the self-reported gauge)
- a source that has stopped polling successfully (the age of `last_poll_timestamp_seconds`)
- queue rejection rate
- sustained queue age
- replay failures
- stale host discovery
- host observation failures

A second group, `cfoperator-k3s-cluster`, holds node and pod health rules (node
not ready, memory or disk pressure, crash-looping pods, CPU or memory near
allocatable, pods not ready). Those read kube-state-metrics and cAdvisor
series, not anything cfoperator emits.

## Core Agent Metrics

### Agent Information
```promql
# Agent version and configuration info
cfoperator_agent_info{version="1.0.8", host_id="cfoperator", mode="dual_ooda"}

# Agent uptime in seconds
cfoperator_uptime_seconds
```

### OODA Loop Activity
```promql
# Total OODA cycles executed (observe → orient → decide → act)
cfoperator_ooda_cycles_total

# Sweeps by mode (reactive = alert-driven, proactive = scheduled)
# `reactive` increments per Alertmanager poll cycle that found alerts when
# ooda.reactive_poll: true. With reactive_poll: false (event_runtime drives
# investigations over HTTP), this counter stays flat — see
# cfoperator_investigation_queue_depth / postback metrics below.
cfoperator_sweeps_total{mode="reactive"}
cfoperator_sweeps_total{mode="proactive"}
```

### Infrastructure Monitoring
```promql
# Number of monitored hosts
cfoperator_monitored_hosts

# Running containers across fleet
cfoperator_running_containers

# Number of registered tools
cfoperator_tools_registered
```

### Tool Execution
```promql
# Tool calls by name and result (success/error)
cfoperator_tool_calls_total{tool_name="prometheus_query", result="success"}
cfoperator_tool_calls_total{tool_name="ssh_execute", result="error"}
```

`result` is `success` or `error`. A tool that could not do its job — timeout,
unknown host, backend not configured, a truthy `error` key, `success: false`
without a ran-and-answered `exit_code` — counts as `error`. A valid empty
read (`success: true`, empty pod list, PromQL with no series) counts as
`success`. So does a command that ran and returned non-zero: `ssh_execute`
and every `k8s_*` tool set `success` from the process exit code, and those
payloads carry `exit_code` with no `error`. Cached repeats use the original
result's label, not the stub.

### Investigation Trace
```promql
# Rows the Explain view's recorder tried to write, by kind and result (CFOP-324)
sum by (kind, result) (rate(cfoperator_investigation_trace_events_total[1h]))
```

One row per tool call, one for the prompt, one per provider switch, one per
turn the model wrote text, one for the answer. `result="failed"` means the
knowledge base refused the write: the investigation went on without that step,
and its Explain view has a gap. `result="truncated"` is a loop that reached the
200-row cap. Investigations with no rows at all are older than the recorder or
past `investigations.trace_retention_days`.

### Tool Result Redaction
```promql
# Secret-shaped values replaced in tool results before a model or the transcript saw them (CFOP-272)
sum by (tool_name) (rate(cfoperator_tool_result_redactions_total[1h]))
```

Counted per value, not per call: one `docker inspect` whose env holds four
credentials adds four. Zero is the normal reading. A steady rate from one tool
is an investigation that keeps reading a Secret or an env dump, which is worth
a look at what it is being asked. `chat.redact_tool_results: false` turns the
redaction off and with it this counter.

### Investigation Tracking
```promql
# Investigations by terminal outcome (the values are in the closed-set table below)
cfoperator_investigations_total{outcome="resolved"}
cfoperator_investigations_total{outcome=~"escalated?"}   # both spellings; see the table

# Started, and wall time by terminal outcome (CFOP-163). Before this the
# duration went to Postgres only; p95 investigation time had no PromQL.
cfoperator_investigations_started_total
histogram_quantile(0.95, sum by (le, outcome) (rate(cfoperator_investigation_duration_seconds_bucket[1h])))

# Pending HTTP-driven investigations (POST /v1/investigate, called by event_runtime).
# Gauge; rising values mean the agent's single worker thread is falling behind
# the LLM throughput it can sustain.
cfoperator_investigation_queue_depth

# Cumulative rejections when the in-process queue is full and the endpoint
# returns 503. event_runtime's worker waits a 503 out with a growing delay
# (5s doubling to 60s, for up to CFOP_EVENT_RUNTIME_DEFER_BUDGET_SECONDS);
# each wait is recorded as an alert_job_deferred event.
cfoperator_investigation_queue_rejected_total

# Outcome of posting the completed ActionResult back to event_runtime
# (/v1/investigations/{alert_id}/complete). Status label: 'ok', 'http_<code>',
# or 'transport_error'.
cfoperator_investigation_postback_total{status="ok"}
cfoperator_investigation_postback_total{status="http_401"}
cfoperator_investigation_postback_total{status="transport_error"}

# Sweep findings and "Resolved" notices forwarded to event_runtime POST /alert
# (CFOP-214). kind: finding | resolution. outcome: ok | unauthorized |
# http_error | unreachable. With a runtime configured it is the only
# notification path for sweep output, so anything but ok is output nobody
# sees. unauthorized means the agent lacks the runtime's CFOP_RUNTIME_TOKEN.
cfoperator_sweep_forward_total{kind="finding", outcome="ok"}
sum by (outcome) (increase(cfoperator_sweep_forward_total{outcome!="ok"}[2h])) > 0   # alert
```

### Morning Summary
```promql
# Generations by result, and the last success as a labelled timestamp
cfoperator_morning_summary_runs_total{result="ok"}
cfoperator_morning_summary_runs_total{result="error"}
time() - max(cfoperator_morning_summary_last_success_timestamp_seconds) > 30 * 3600   # alert on AGE
```

The timestamp is labelled (`host_id`) on purpose: an unlabelled Gauge exports
0.0 from registration, and an age query against it fires on every deploy.
`tests/test_metrics_conventions.py` enforces this for every `*_timestamp_seconds`
gauge in the tree.

### Error Tracking
```promql
# Total errors
cfoperator_errors_total

# Log messages by level
log_messages_total{level="ERROR", component="cfoperator"}
log_messages_total{level="WARNING", component="cfoperator"}
```

`level` is Python's level name (`DEBUG`, `INFO`, `WARNING`, `ERROR`,
`CRITICAL`), so `WARN` matches nothing. `component` is the logger's name:
`cfoperator` for the agent's main logger, a module name for the rest.

### Ollama Pool
```promql
cfoperator_pool_instances{instance="ubuntu-llm-01",status="healthy"}
cfoperator_pool_checkouts_total{instance="ubuntu-llm-01",result="success"}
cfoperator_pool_checkins_total{instance="ubuntu-llm-01"}
cfoperator_pool_health_checks_total{instance="ubuntu-llm-01",result="healthy"}
```

### Sweep Timing
```promql
cfoperator_sweep_duration_seconds{mode="sequential"}
cfoperator_sweep_phase_duration_seconds{phase="metrics",instance="ubuntu-llm-01"}
```

## LLM Observability Metrics

### LLM Request Tracking
```promql
# LLM requests by provider, model, and result
cfoperator_llm_requests_total{provider="ollama", model="qwen3:14b", result="success"}
cfoperator_llm_requests_total{provider="groq", model="llama-3.3-70b", result="error"}
```

One request is one `_chat_with_tools` call on one provider: a whole tool loop,
however many rounds it took. Every caller of the loop counts here
(investigations, sweep phases and finding verification, triage, chat turns,
the morning summary, re-verification). The one-shot completions that bypass
the loop — the mutation judge, the node-action planner, correlation analysis
and learnings extraction — are not in any `cfoperator_llm_*` series; their
token counts are on their `chat` spans when tracing is on
([llm-observability.md](llm-observability.md#tracing-opentelemetry-opt-in)).
`provider` is the provider type (`ollama`, `groq`, `anthropic`, ...), not a
host.

### Token Usage
```promql
# Tokens by provider, model, and type (input/output)
cfoperator_llm_tokens_total{provider="ollama", model="qwen3:14b", type="input"}
cfoperator_llm_tokens_total{provider="ollama", model="qwen3:14b", type="output"}
```

```promql
# Output tokens per input token
sum(rate(cfoperator_llm_tokens_total{type="output"}[5m]))
  / sum(rate(cfoperator_llm_tokens_total{type="input"}[5m]))
```

The `type` values are `input` and `output` — what the code emits and what the
live series carry. Earlier revisions of this page (and of
`llm-observability.md`) said `prompt`/`completion`; every query written from
them returned nothing.

`input` is the whole prompt, cached or not. The Anthropic tool loop marks its
requests for prompt caching (CFOP-461), and Anthropic then reports the cached
part outside its own `input_tokens`; the agent adds it back so this series
keeps the meaning it has for Ollama.

```promql
# Of those input tokens, how many the provider's prompt cache served (read)
# or stored (write). Anthropic tool loop only.
cfoperator_llm_cache_tokens_total{provider="anthropic", model="claude-sonnet-5-5", kind="read"}
cfoperator_llm_cache_tokens_total{provider="anthropic", model="claude-sonnet-5-5", kind="write"}

# Prompt-cache hit rate per model
sum by (model) (rate(cfoperator_llm_cache_tokens_total{kind="read"}[1h]))
  / sum by (model) (rate(cfoperator_llm_tokens_total{provider="anthropic", type="input"}[1h]))
```

Read tokens bill at about a tenth of the input price, and writes at 1.25×. A
loop that keeps reading near zero has something volatile ahead of the tail of
its prompt.

### LLM Latency
```promql
# LLM request latency histogram (seconds)
cfoperator_llm_latency_seconds{provider="ollama", model="qwen3:14b"}

# Average latency by provider
sum by (provider) (rate(cfoperator_llm_latency_seconds_sum[5m]))
  / sum by (provider) (rate(cfoperator_llm_latency_seconds_count[5m]))
```

Observed on failures too, so a provider that times out shows its timeout here.
Buckets run from 1s to 600s.

### LLM Errors
```promql
# LLM errors by provider and exception class
cfoperator_llm_errors_total{provider="ollama", error_type="ConnectionError"}
cfoperator_llm_errors_total{provider="groq", error_type="HTTPError"}

# Most common error types
topk(5, sum by (error_type) (rate(cfoperator_llm_errors_total[1h])))
```

`error_type` is the exception's class name. Providers are called over plain
HTTP with `requests`, not a vendor SDK, so a 429, a 5xx and a rejected key all
arrive as `HTTPError`; the others are mostly `ReadTimeout`, `ConnectionError`,
`ValueError` (an API key that is not set, or an error object in a 200 reply)
and `EmptyLLMResponseError`. Which kind of failure it was (`timeout`,
`rate_limit`, `auth`, `bad_request`, ...) is on the failed `chat` span as
`cfop.llm.error_kind`, not on this counter. Every error is also counted as
`cfoperator_llm_requests_total{result="error"}`, so either works as the
numerator of an error rate — summed by `provider` first, because the two
carry different labels and divide to nothing unaggregated.

### Fallback Chain
```promql
# Fallback activations (from_provider → to_provider)
cfoperator_llm_fallbacks_total{from_provider="ollama", to_provider="groq"}

# Most common fallback paths
topk(5, sum by (from_provider, to_provider) (rate(cfoperator_llm_fallbacks_total[1h])))

# Rotations per tool-loop call
sum(rate(cfoperator_llm_fallbacks_total[1h])) / sum(rate(cfoperator_llm_requests_total[1h]))
```

Observed at the provider rotation in `_chat_with_tools_with_fallback` since
CFOP-163. Before that the counter was declared and never incremented, and the
`ExcessiveFallbacks` alert below could not fire; `tests/test_metrics_conventions.py`
now fails on any metric that is declared and never observed.

### Chain Circuit Breaker
```promql
# 0 closed, 1 open (failing fast), 2 half-open (one probe call in flight)
cfoperator_llm_circuit_state
# Times the breaker opened
cfoperator_llm_circuit_opens_total
```

When every provider in the chain fails `llm.circuit_breaker.failure_threshold` times
(default 3) within `window_seconds` (default 1800), LLM calls fail immediately with
`LLM circuit open until <time>` for `cooldown_seconds` (default 300). After that,
the next call is a single probe that closes the breaker on success or re-opens it
on failure (CFOP-321). An exhausted walk where every rung answered 4xx is not
counted, because it is about that request, not the providers. The gauge is
written on each walk, so after a cooldown expires with no traffic it still
reads `1` until the next call probes. An investigation refused by an open circuit
is recorded `failed` with the message in `findings.error`.

### Empty Final Responses
```promql
# Tool-loop turns that ended with a final message the loop could not use, by
# what came back and what the agent did about it
cfoperator_llm_empty_final_responses_total{provider="ollama", model="gemma4:26b", disposition="nudged", kind="empty"}
cfoperator_llm_empty_final_responses_total{provider="ollama", model="gemma4:26b", disposition="exhausted", kind="empty"}
```

`kind` says what came back (CFOP-841):

| Value | What came back |
|---|---|
| `empty` | No tool calls and no text. |
| `tool_call_text` | A tool call written out as the answer, by a model that wanted one more tool on a turn that offered none. It starts with the call's opening tag (`<tool_call>`, `<function=...>`, `<x:function_calls>`, `<x:invoke name=...>`); an answer that only quotes such syntax further down is kept. |

Both take the same path, so the queries below count both unless they filter on
`kind`. `disposition` separates two signals that mean different things:

| Value | What happened | How to read it |
|---|---|---|
| `nudged` | First unusable final of the turn (empty, or a tool call written as text). `EMPTY_RESPONSE_NUDGE` was appended and one bonus round granted. | A formatting quirk the loop absorbs — the benchmark recovered 19/19 this way. Costs one extra round-trip. |
| `exhausted` | Second unusable final. `EmptyLLMResponseError` raised, provider chain rotates. | The model failing the task. Costs a whole extra provider attempt. |

```promql
# What fraction of tool-loop calls needed a second prompt, per model
sum by (model) (rate(cfoperator_llm_empty_final_responses_total{disposition="nudged"}[1h]))
  / sum by (model) (rate(cfoperator_llm_requests_total[1h]))

# How often the nudge FAILED to rescue the turn: the model-quality signal
sum by (model) (rate(cfoperator_llm_empty_final_responses_total{disposition="exhausted"}[1h]))
  / sum by (model) (rate(cfoperator_llm_empty_final_responses_total{disposition="nudged"}[1h]))

# Models that burn provider rotations on empty finals
topk(5, sum by (provider, model) (rate(cfoperator_llm_empty_final_responses_total{disposition="exhausted"}[24h])))

# Models that answer with a tool call written as text
sum by (provider, model) (increase(cfoperator_llm_empty_final_responses_total{kind="tool_call_text"}[7d]))
```

`cfoperator_llm_requests_total` is the denominator because it counts once per
`_chat_with_tools` call, success and error alike. Both are counters reset by
every agent restart, so read them as rates over a window; a raw total says
nothing about a model.

### Tool Loop Stops
```promql
# How each tool loop (sweep phase, investigation, chat turn) ended (CFOP-271)
cfoperator_tool_loop_stops_total{reason="answered"}
cfoperator_tool_loop_stops_total{reason="cap"}

# Share of loops whose answer was forced rather than given
sum(rate(cfoperator_tool_loop_stops_total{reason=~"cap|stagnation"}[1h]))
  / sum(rate(cfoperator_tool_loop_stops_total[1h]))
```

| Value | What happened |
|---|---|
| `answered` | The model stopped calling tools on its own. |
| `cap` | The iteration budget ran out. The final turn withheld tools (or, for OpenAI-compatible providers, nudged), or a summary call followed the loop. |
| `stagnation` | Repeated calls already made in this loop (`chat.stagnation_repeats` in a row, default 3), so the budget was cut short and the answer forced the same way. |
| `error` | A mid-loop refusal or parse failure. The response is the error text. |

An investigation that stops on anything but `answered` with no `STATUS:` line is
stored as `failed` with `findings.stop_reason`, not as `monitoring`, and is not
embedded. Counted once per `_chat_with_tools` call, so a fallback that rotates
providers counts only the provider that returned.

### Triage Decisions
```promql
# Every run_triage return, by what produced it (CFOP-163)
cfoperator_triage_decisions_total{action="notify", served_by="triage_model", model="cfop-triage-ministral3:v5-q4"}

# Share of decisions NOT served by the dedicated model over 30m -- the
# silent-degrade signal: the fine-tune falls into the standard chain on any
# failure or unparseable reply, and nothing else shows it
1 - sum(rate(cfoperator_triage_decisions_total{served_by="triage_model"}[30m]))
  / sum(rate(cfoperator_triage_decisions_total{served_by=~"triage_model|chain"}[30m]))

# Why the dedicated model was skipped
cfoperator_triage_model_fallbacks_total{reason="unparseable"}
cfoperator_triage_model_fallbacks_total{reason="exception"}

# Whole-call wall time, short-circuits included
histogram_quantile(0.95, sum by (le, served_by) (rate(cfoperator_triage_latency_seconds_bucket[15m])))
```

`served_by` is the closed set `triage_model`, `chain`, `short_circuit_resolution`,
`short_circuit_info`, `short_circuit_noise`, `unparseable_default`, `llm_unavailable`. The three
short-circuits never call a model (`model="none"`); the two defaults are the
"never lose an alert" paths and are worth an alert of their own.

### Embedding Operations
```promql
# Embedding generation requests
cfoperator_embedding_requests_total{result="success"}
cfoperator_embedding_requests_total{result="error"}       # retryable: timeout, endpoint down, model missing
cfoperator_embedding_requests_total{result="truncated"}   # embedded, but from a head-truncated input (CFOP-81)
cfoperator_embedding_requests_total{result="unembeddable"} # the input can never fit; not retried

# Embedding cache performance
cfoperator_embedding_cache_hits_total{result="hit"}
cfoperator_embedding_cache_hits_total{result="miss"}

# Cache hit rate
sum(rate(cfoperator_embedding_cache_hits_total{result="hit"}[5m]))
  / sum(rate(cfoperator_embedding_cache_hits_total[5m]))
```

## Remediation Pipeline Metrics

The queue and the gates in front of it. See [REMEDIATION.md](REMEDIATION.md) for
what each stage means.

```promql
# Queue depth by state — the one to graph
cfoperator_remediation_queue{status="needs-human"}

# Enqueue, and whether the auto-gate let it through
cfoperator_remediation_enqueued_total{remediation_class="gitops-patch",eligible="true"}

# The gates, in the order a recommendation meets them
cfoperator_remediation_classifier_total{result="ok"}
cfoperator_remediation_folded_total{reason="repeat"}
cfoperator_remediation_judge_total{verdict="confirm"}

# Node-action commands the allowlist refused at plan time, per refused command
# (CFOP-319). `binary` is the program when the config ceiling or the deny list
# names it, else "other"; the commands themselves are on the row's
# result.blocked_commands and in the drawer
cfoperator_node_action_refused_total{binary="docker",reason="not_allowlisted"}

# Execution and terminal state
cfoperator_remediation_executor_spawned_total{result="ok"}
cfoperator_remediation_reaped_total
cfoperator_remediation_outcome_total{outcome="resolved"}

# The human gate: approve/reject from the console (CFOP-163)
cfoperator_remediation_human_decisions_total{decision="approve"}

# The issue-tracker hand-off (CFOP-170): rows filed, and the tracker closing them
cfoperator_remediation_tracker_total{action="create",outcome="ok"}
cfoperator_remediation_queue{status="filed"}

# Re-verifying what was filed (CFOP-185): filed rows re-checked against live state
cfoperator_remediation_reverify_total{outcome="rejected"}
# The same pass before the hand-off (CFOP-845): issues that never had to be filed
sum(increase(cfoperator_remediation_reverify_total{stage="prefile",outcome=~"resolved|rejected"}[7d]))
# ...and rows filed with no check, because none came back inside the limit
sum(increase(cfoperator_remediation_tracker_total{action="create_unverified"}[7d]))

# The dedupe funnel (CFOP-538): who decided each enqueue, and what
sum by (path, decision, tier) (increase(cfoperator_dedupe_decisions_total[1d]))
# Enqueues the exact key decided because cfop-dedupe could not (outage duplicates)
sum by (path) (increase(cfoperator_dedupe_decisions_total{source="fallback"}[1h]))
# The agent's call to the service, failures included
histogram_quantile(0.95, sum by (le) (rate(cfoperator_dedupe_request_seconds_bucket[1h])))
# The dedupe model step (CFOP-545): what it said, and whether it could act on it
sum by (mode, outcome) (increase(cfoperator_dedupe_model_total[1d]))
# The folds it made, among everyone else's
sum by (path) (increase(cfoperator_dedupe_decisions_total{tier="model"}[1d]))
histogram_quantile(0.95, sum by (le) (rate(cfoperator_dedupe_model_seconds_bucket[1d])))
```

`judge_total` is worth an alert: the CFOP-70 judge fails closed, so a rising
`verdict="unavailable"` or `verdict="unparseable"` means auto-execution has
quietly stopped and everything is parking for a human. `verdict="refused"`
(CFOP-118) is a peer that was reached and rejected the request — a 4xx other
than 408/429: a rejected parameter, a retired model id, a bad key. The walk
moves on to the next peer, so rows still get judged, but a steady rate means a
configured judge is broken behind a healthy one. One row can count a `refused`
and then the verdict of the peer that answered.

`reverify_total` is the mirror image, and reads the opposite way: that tick
fails *open*, so a run of `outcome="skipped"` is not a stopped pipeline, it is
rows being left filed because no eligible peer answered — check that a judge
backend other than the reporter's own vendor still has a key. The one to watch
over time is `outcome="rejected"`: it counts diagnoses that were wrong when
filed, which is both the value this tick returns and a standing measurement of
how much the reporting model is confabulating.

`dedupe_decisions_total` counts each enqueue decision a site acted on: a row
inserted, folded onto an open row, or suppressed as a repeat. A morning-summary
rec that is dispatched as an investigation instead is not counted, because
nothing was enqueued. `source="fallback"` is the one worth an alert: cfop-dedupe
could not answer (down, timed out, refused, unparseable), so the exact key alone
decided and a reworded repeat or a node symptom could have opened its own row.
The enqueue happened regardless; the WARNING log line says why the service
failed, and the row carries `payload.dedupe.source`. `source="unconfigured"`
means no service URL is set at all, which compose and the chart never leave
unset. `dedupe_request_seconds` is timed by the agent, so a timeout or a
refused connection shows there even though the service never saw it. Each
decision is also a `dedupe.decide` span under the enqueuing site's trace, and
the service's log line for it carries that `trace_id`.

`dedupe_model_total` counts the model step's answers (CFOP-545). The step is
asked only when the tiers said new and the `model_dedupe` flag is on, so it is
silent until someone turns the flag on. `mode="shadow"` answers change nothing:
the row is inserted, and `payload.dedupe.model` records the row the model named
and why, which is what to read before turning `model_dedupe_fold` on. In
`mode="fold"`, an `outcome="fold"` becomes a decision with `tier="model"` and
`source="model"`, unless the row it named closed meanwhile. `malformed` and
`error` both mean the row was inserted as new: a model that cannot answer can
let a duplicate through, never lose a row. `dedupe_model_seconds` times the
whole call through the chain, failovers included, on whichever seat the
`dedupe` scope names. With the flag on, an enqueue asks cfop-dedupe twice
(once before the lock, to see whether the model is needed at all; that one is
not counted in `dedupe_decisions_total`), so `dedupe_request_seconds_count`
roughly doubles.

### Label values that are a closed set

Verified against every `.labels()` call site. A query using a value absent from
this table returns nothing — which is how the first version of this section
shipped several examples that could never match.

| metric | label | emitted values |
|---|---|---|
| `cfoperator_pool_instances` | `status` | `healthy`, `unhealthy`, `in_use` |
| `cfoperator_pool_checkouts_total` | `result` | `success`, `unavailable` |
| `cfoperator_pool_health_checks_total` | `result` | `healthy`, `unreachable` |
| `cfoperator_sweep_duration_seconds` | `mode` | `parallel`, `sequential` |
| `cfoperator_sweeps_total` | `mode` | `proactive`, `reactive` |
| `cfoperator_remediation_queue` | `status` | the ten queue states — `queued`, `claimed`, `executing`, `pr-open`, `verifying`, `resolved`, `failed`, `needs-human`, `filed`, `rejected` |
| `cfoperator_remediation_classifier_total` | `result` | `ok`, `nudged`, `escalated`, `degraded` |
| `cfoperator_remediation_folded_total` | `reason` | `target`, `repeat`, `model`, `fork_committed`, `fork_stuck`, `investigate_followup` |
| `cfoperator_node_action_refused_total` | `reason` | `no_commands`, `too_many`, `empty`, `no_allowlist`, `metachar`, `unparseable`, `sudo_form`, `denied_binary`, `not_allowlisted`, `systemctl_verb` |
| `cfoperator_remediation_judge_total` | `verdict` | `confirm`, `downgrade`, `reject`, `unavailable`, `unparseable`, `self-review-skipped`, `refused` |
| `cfoperator_remediation_executor_spawned_total` | `result` | `ok`, `capped`, `failed` |
| `cfoperator_remediation_outcome_total` | `outcome` | `resolved`, `rejected` |
| `cfoperator_remediation_tracker_total` | `action` | `create`, `create_unverified`, `hold`, `repark`, `refile`, `comment`, `transition`, `reconcile` |
| `cfoperator_remediation_tracker_total` | `outcome` | `ok`, `error` |
| `cfoperator_remediation_reverify_total` | `outcome` | `resolved`, `rejected`, `open`, `skipped` |
| `cfoperator_remediation_reverify_total` | `stage` | `prefile` (the row was held, not yet an issue), `filed` |
| `cfoperator_dedupe_decisions_total` | `path` | `investigation`, `sweep-fallback`, `summary`, `chat`, `console` |
| `cfoperator_dedupe_decisions_total` | `decision` | `new`, `fold`, `suppress` |
| `cfoperator_dedupe_decisions_total` | `tier` | `node`, `target`, `identifier`, `key`, `model`, `""` (a new row) |
| `cfoperator_dedupe_decisions_total` | `source` | `service`, `fallback`, `unconfigured`, `model` |
| `cfoperator_dedupe_request_seconds` | `outcome` | `ok`, `error` |
| `cfoperator_dedupe_model_total` | `mode` | `shadow`, `fold` |
| `cfoperator_dedupe_model_total` | `outcome` | `fold`, `none`, `malformed`, `error` |
| `cfoperator_dedupe_model_seconds` | `outcome` | `fold`, `none`, `malformed`, `error` |
| `cfoperator_remediation_enqueued_total` | `eligible` | `true`, `false` (`str(bool).lower()`) |
| `cfoperator_event_runtime_decisions_total` | `action` | `log_only`, `notify`, `investigate`, `escalate`, and `deep_investigate` when the deep tier is on. Counted after the tier's rewrite: a rerouted decision is `deep_investigate` here and its original action is in `deep_reroutes_total`, and a workload alert's `escalate` is counted as the fallback it was aliased to (`notify` by default) |
| `cfoperator_event_runtime_scheduled_tasks_total` | `result` | `success`, `error` |
| `cfoperator_event_runtime_completion_requests_total` | `outcome` | `recorded`, `auth_missing`, `auth_invalid`, `bad_request`, `error` |
| `cfoperator_tool_calls_total` | `result` | `success`, `error` |
| `cfoperator_investigation_trace_events_total` | `kind` | `tool_call`, `prompt`, `assistant`, `fallback`, `answer`, `truncated` |
| `cfoperator_investigation_trace_events_total` | `result` | `recorded`, `failed`, `truncated` |
| `cfoperator_tool_result_redactions_total` | `tool_name` | the tool's registered name, as in `cfoperator_tool_calls_total` |
| `cfoperator_llm_requests_total` | `result` | `success`, `error` |
| `cfoperator_llm_tokens_total` | `type` | `input`, `output` |
| `cfoperator_llm_cache_tokens_total` | `kind` | `read`, `write` |
| `cfoperator_triage_decisions_total` | `served_by` | `triage_model`, `chain`, `short_circuit_resolution`, `short_circuit_info`, `short_circuit_noise`, `unparseable_default`, `llm_unavailable` |
| `cfoperator_triage_model_fallbacks_total` | `reason` | `unparseable`, `exception` |
| `cfoperator_investigations_total` | `outcome` | `resolved`, `needs_action`, `monitoring`, `escalated`, `failed`; an escalation the deep tier ran arrives as `escalate` (the knowledge base stores it as `escalated`), so `outcome=~"escalated?"` counts both. `in_progress` is a stored state, never a label |
| `cfoperator_investigation_duration_seconds` | `outcome` | as `cfoperator_investigations_total` |
| `cfoperator_morning_summary_runs_total` | `result` | `ok`, `error` |
| `cfoperator_remediation_human_decisions_total` | `decision` | `approve`, `reject` |
| `cfoperator_event_runtime_deep_reroutes_total` | `from_action` | `escalate`, `investigate` |
| `cfoperator_llm_empty_final_responses_total` | `disposition` | `nudged`, `exhausted` |
| `cfoperator_llm_empty_final_responses_total` | `kind` | `empty`, `tool_call_text` |
| `cfoperator_tool_loop_stops_total` | `reason` | `answered`, `cap`, `stagnation`, `error` |

`cfoperator_node_action_refused_total`'s `binary` is bounded but install-specific:
the program's name when the config ceiling or the deny list names it, else
`other`.

Labels not listed here carry open-ended values — an instance name, a sink, a
tool name, a scheduler class — and are not enumerable from the source.

## Sweep Finding Verification

Sweep findings pass two stages before they are published: a deterministic
ground-truth filter against cluster state, then an LLM check of each finding
with tool access. Neither has a dedicated Prometheus metric; both log:

```
# Log lines to watch for:
"Ground-truth filter: 8 → 6 (2 suppressed)"    # Stage 1 summary (INFO)
"Finding verification: 6 → 5 (1 filtered)"    # Stage 2 summary (INFO); adds ", N kept at the tool cap" / ", N kept after stagnation"
"Judge filtered: <finding text>"               # Each filtered finding (INFO)
"Finding verification failed, returning unfiltered: ..."  # Graceful degradation (WARNING)
```

Each per-finding check is a tool loop, so it is counted by
`cfoperator_llm_requests_total`, `cfoperator_llm_tokens_total` and
`cfoperator_tool_loop_stops_total`. The counts per sweep (`cfop.verify.kept`,
`capped`, `stagnated`, `suppressed`) are on the `sweep.verify_findings` span
([llm-observability.md](llm-observability.md#what-a-trace-contains)).

## Common Queries

### Agent Health
```promql
# Is agent running?
up{job="cfoperator"}

# Agent uptime
cfoperator_uptime_seconds

# Error rate (errors per second)
rate(cfoperator_errors_total[5m])
```

### OODA Loop Performance
```promql
# OODA cycles per minute
rate(cfoperator_ooda_cycles_total[5m]) * 60

# Proactive sweeps per hour
rate(cfoperator_sweeps_total{mode="proactive"}[1h]) * 3600

# Reactive sweeps (alert handling) per minute
rate(cfoperator_sweeps_total{mode="reactive"}[5m]) * 60
```

### Tool Usage
```promql
# Most used tools
topk(5, sum by (tool_name) (
  rate(cfoperator_tool_calls_total[1h])
))

# Tool success rate
sum(rate(cfoperator_tool_calls_total{result="success"}[5m]))
/ sum(rate(cfoperator_tool_calls_total[5m]))
```

### LLM Performance
```promql
# LLM requests per minute
rate(cfoperator_llm_requests_total[5m]) * 60

# LLM error rate by provider (aggregate first: the two metrics carry different labels)
sum by (provider) (rate(cfoperator_llm_errors_total[5m]))
/ sum by (provider) (rate(cfoperator_llm_requests_total[5m]))

# P95 latency by provider
histogram_quantile(0.95,
  sum by (le, provider) (rate(cfoperator_llm_latency_seconds_bucket[5m]))
)

# Token usage per hour
sum(rate(cfoperator_llm_tokens_total[1h])) * 3600
```

### Infrastructure Health
```promql
# Monitored hosts
cfoperator_monitored_hosts

# Running containers (will vary)
cfoperator_running_containers

# Tools available
cfoperator_tools_registered
```

## Alerting Examples

### High Error Rate
```yaml
- alert: CFOperatorHighErrorRate
  expr: rate(cfoperator_errors_total[5m]) > 1
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "CFOperator error rate above 1/sec"
```

### Agent Down
```yaml
- alert: CFOperatorDown
  expr: up{job="cfoperator"} == 0
  for: 2m
  labels:
    severity: critical
  annotations:
    summary: "CFOperator is down"
```

### Tool Failures
```yaml
- alert: HighToolFailureRate
  expr: |
    sum(rate(cfoperator_tool_calls_total{result="error"}[5m]))
    / sum(rate(cfoperator_tool_calls_total[5m])) > 0.1
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "Tool failure rate above 10%"
```

### LLM Issues
```yaml
- alert: LLMHighErrorRate
  expr: |
    sum by (provider) (rate(cfoperator_llm_errors_total[5m]))
    / sum by (provider) (rate(cfoperator_llm_requests_total[5m])) > 0.2
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "LLM provider {{ $labels.provider }}: error rate above 20%"

- alert: LLMProviderDown
  expr: |
    sum by (provider) (rate(cfoperator_llm_errors_total{error_type="ConnectionError"}[5m])) > 0
    unless
    sum by (provider) (rate(cfoperator_llm_requests_total{result="success"}[5m])) > 0
  for: 2m
  labels:
    severity: critical
  annotations:
    summary: "LLM provider {{ $labels.provider }} unreachable"

- alert: ExcessiveFallbacks
  expr: sum(rate(cfoperator_llm_fallbacks_total[10m])) * 60 > 2
  for: 10m
  labels:
    severity: warning
  annotations:
    summary: "More than two LLM fallback rotations a minute"

- alert: LLMTokenBudgetExceeded
  expr: sum by (provider) (increase(cfoperator_llm_tokens_total{provider="groq"}[1h])) > 50000
  labels:
    severity: warning
  annotations:
    summary: "Token usage for {{ $labels.provider }} exceeds its hourly budget"

- alert: LLMCircuitOpen
  expr: increase(cfoperator_llm_circuit_opens_total[15m]) > 0
  labels:
    severity: critical
  annotations:
    summary: "Every LLM provider failed repeatedly; investigations are failing fast"
```

Ratios here aggregate both sides before dividing. Without the `sum`, PromQL
matches series one-to-one on every label: the tool ratio would divide each
`result="error"` series by itself and read 1.0 on any single error, and the LLM
ratio would match nothing, because `cfoperator_llm_errors_total` carries
`error_type` where `cfoperator_llm_requests_total` carries `model` and
`result`. `ExcessiveFallbacks` counts per minute; the earlier per-second
threshold of 1 asked for 600 rotations in ten minutes.

## Grafana Dashboards

Two boards ship in `grafana/`, byte-identical to the copies the homelab
provisions ([grafana/README.md](../grafana/README.md) has the import steps):

- **`CFOperator Fleet Monitoring`** (`grafana/cfoperator-dashboard.json`):
  uptime, status, monitored hosts, running containers, error rate and tool
  count; OODA loop activity and tool usage; LLM requests by provider, tokens by
  direction, latency p50/p95/p99, errors by provider, fallback activations;
  investigations and the knowledge base; the HTTP investigation pipeline (queue
  depth, rejections, post-backs); CPU and memory by host; sweep findings and
  sweep duration; embedding requests and cache hit rate; log messages by level;
  correlation analysis; notification history; and Loki log panels (live logs,
  errors and warnings, agent and tools, LLM and knowledge base, sweep logs). The
  investigation, knowledge-base, findings, correlation and notification panels
  query PostgreSQL, not Prometheus.
- **`CFOperator Event Runtime`** (`grafana/event-runtime-dashboard.json`):
  alert throughput, outcomes and latency; queue depth, wait, processing time and
  rejections; replay by sink; recorded event types; triage decisions by action;
  the completion endpoint; host observability; k3s cluster health; logs; and an
  audit trail of decisions and outcomes.

The LLM & Triage, Remediation and Traces boards are provisioned from
homelab-infra only; [OBSERVABILITY.md](OBSERVABILITY.md) says what each is for.

## Prometheus Configuration

Add CFOperator as a scrape target:

```yaml
scrape_configs:
  - job_name: 'cfoperator'
    static_configs:
      - targets: ['<cfoperator-host>:8083']
    scrape_interval: 15s
    scrape_timeout: 10s
```

Add the event runtime as a separate scrape target:

```yaml
scrape_configs:
  - job_name: 'cfoperator-event-runtime'
    static_configs:
      - targets: ['<event-runtime-host>:8080']
    scrape_interval: 15s
    scrape_timeout: 10s
```

Repository sample: [observability/prometheus-event-runtime-scrape.yml](../observability/prometheus-event-runtime-scrape.yml)

Load the alert rules from [observability/event-runtime-alert-rules.yml](../observability/event-runtime-alert-rules.yml) into Prometheus or your PrometheusRule flow.

## Verifying Metrics

```bash
# Check metrics endpoint
curl http://localhost:8083/metrics | grep cfoperator

# Check specific metric
curl http://localhost:8083/metrics | grep cfoperator_uptime_seconds

# Check LLM metrics (will appear after first LLM call)
curl http://localhost:8083/metrics | grep cfoperator_llm
```

## Metrics Implementation

Metrics are declared with `prometheus_client` at module level, next to the
code that observes them:

- the agent package, [agent/](../agent/): most of them in `agent/agent.py`;
  the Ollama pool and sweep timing in `agent/ollama_pool.py`; the dedupe
  funnel in `agent/dedupe_client.py`; the tracker hand-off in
  `agent/tracker_sync.py`; re-verification in `agent/reverify.py`. The agent
  serves them from the `/metrics` route in `web_server.py`, on the console port.
- the event runtime, `event_runtime/telemetry.py`, served from its own
  `/metrics` on the runtime port.

`tests/test_docs_metrics_coverage.py` fails when a declared metric is missing
from this page, and `tests/test_metrics_conventions.py` when one is declared
and never observed, or is a timestamp gauge without a label. In `agent/agent.py`:

```python
from prometheus_client import Counter, Gauge, Histogram, Info

# Agent metrics
OODA_CYCLES = Counter('cfoperator_ooda_cycles_total', ...)
AGENT_UPTIME = Gauge('cfoperator_uptime_seconds', ...)

# LLM metrics
LLM_REQUESTS = Counter('cfoperator_llm_requests_total', ..., ['provider', 'model', 'result'])
LLM_LATENCY = Histogram('cfoperator_llm_latency_seconds', ..., ['provider', 'model'])
```

## Next Steps

1. **Import Grafana dashboard** - See [grafana/README.md](../grafana/README.md)
2. **Configure Prometheus scraping** - Add CFOperator to Prometheus targets
3. **Set up alerting rules** - Use examples above
4. **Monitor LLM usage** - Track costs and performance
5. **Tune fallback chain** - Based on provider reliability metrics
