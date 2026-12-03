# Configuration Reference

`config.yaml.example` is the getting-started file: about a dozen settings, no
host inventory, everything else defaulted. This document is the other end of the
scale — every option that exists, in the long form, with the reasoning attached.

For *what infrastructure CFOperator can talk to* and how to write a new backend,
see [infrastructure-config.md](infrastructure-config.md). That file owns the
shipped / planned / not-planned matrix and is the source of truth for backend
names. This file owns config mechanics.

## How the file is read

Your config is **merged over a complete default schema** (`cfshared/config.py`),
not used in place of it. Three rules:

| | |
|---|---|
| **Dicts merge, recursively** | Setting `observability.metrics.url` leaves `observability.metrics.backend` at its default. |
| **Lists and scalars replace** | Writing `observability.notifications` replaces the whole list. Lists here are always an ordered choice you made — the sink chain, the LLM fallback chain, the container backends — so merging them element-wise would make "delete the default" impossible to express. |
| **Defaults never guess an endpoint** | Optional backends default to `url: ""`, and an empty URL is the *disabled* state. So omitting `loki:` disables log queries; it does not point a Loki client at a host that does not exist. |

`${VAR}` is expanded when a value is *entirely* a placeholder, so a password
containing a literal `$` is safe. An unset variable becomes `""`, which every
consumer reads as "not configured". A `.env` file sitting next to `config.yaml`
is loaded first, and the real environment always wins over it.

Both the agent and the event runtime go through this one loader. They used to
have separate ones with different ideas about defaults, which is how they drifted.

### Consequences worth knowing

* A `config.yaml` that exists but does not parse, or is not a mapping, stops
  the process with a `ConfigError` instead of starting on defaults. A mounted
  file is a stated intent: a pod quietly running on defaults would report
  healthy with empty Prometheus and Loki URLs and every remediation flag off,
  and a pod that refuses to start is the louder, cheaper failure. A missing
  file is a supported way to run (defaults, `profile: investigate`), and an
  empty file means no overrides.
* Sections you omit are still present in the resolved config, with default
  values. Code reading `config.get('x', {}).get('y')` gets the default, not
  `None`.
* Because a merged key always exists, a call site's own `.get(key, fallback)`
  no longer reaches its fallback. Defaults in `cfshared/config.py` are therefore
  chosen to match the call-site literal exactly, and keys with no site-neutral
  value (`remediation.default_repo`) are deliberately left out of the schema.

## Profiles

```yaml
profile: investigate    # investigate | remediate
```

A profile is a ceiling on the existing `read ⊂ investigate ⊂ remediate` scope
ladder (the same ladder `auth/models.py` uses for console tokens), not a
separate concept.

| `profile` | Effect |
|---|---|
| `investigate` | Observe, triage, investigate, notify. Every `remediation.*` flag is forced off — including a flag toggled live from the operator console, which would otherwise be a way around the profile. Investigations, sweeps and triage are read-only under every profile, so this profile turns off only the queue's lanes (CFOP-240). |
| `remediate` | The `remediation.*` flags below take effect as written. |
| *(key absent)* | Unprofiled: flags exactly as written. This is what configs written before profiles existed expect, and it is why the key does not default to `investigate` — doing so would silently disarm an existing remediation deployment on its next routine deploy. |

An unrecognised value falls back to `investigate`, so a typo cannot arm
remediation. A config file that is missing entirely resolves to `investigate`.

The deep-investigation tier is **not** clamped by `investigate`: it is read-only
by design, and anything it proposes goes through the remediation PR gates that
*are* clamped.

## Discovery, and the optional host inventory

No host inventory is required. Workloads come from the Kubernetes API and from
Prometheus targets at runtime. When `observability.containers` is unset and the
process can see it is running inside a cluster (`KUBERNETES_SERVICE_HOST`), the
Kubernetes backend is assumed; otherwise no container backend is configured.
That autodetection cannot override a choice you made — it only fires when the
config says nothing about containers at all.

A static `infrastructure.hosts` block is an **optional overlay** that enables the
hybrid-fleet tier (SSH tools, host discovery tools, baseline drift against
expected services). Its absence is a first-class state: those tools log that they
are disabled and everything else runs. See
[infrastructure-config.md](infrastructure-config.md#infrastructure-hosts) for the
shape and the SSH prerequisites.

## Extras

These are the features that used to make the example config long. All are
optional, none is required for a healthy deployment, and each stays at the config
path it has always used — renaming them under an `extras:` key would have been a
breaking change to existing configs for cosmetic gain.

| Feature | Config path | Docs |
|---|---|---|
| SSH host inventory / hybrid fleet | `infrastructure.hosts`, `event_runtime.host_observability.providers` | [infrastructure-config.md](infrastructure-config.md) |
| Deep-investigation tier | `event_runtime.deep_investigation` | [deep-investigation.md](deep-investigation.md) |
| Remediation queue, executor, PRs | `remediation` | [REMEDIATION.md](REMEDIATION.md) |
| Incident cockpit (`attach --spawn`) | `cockpit` | [cockpit.md](cockpit.md) |
| Git / GitHub repo mapping | `git` | [REMEDIATION.md](REMEDIATION.md) |
| Event-runtime persistence & scheduling | `event_runtime.persistence`, `event_runtime.scheduler` | [event-runtime-quickstart.md](event-runtime-quickstart.md) |
| MCP server | env-driven | [mcp-server.md](mcp-server.md) |
| Slack Socket Mode bridge | env-driven | [slack-bridge.md](slack-bridge.md) |

The TimescaleDB telemetry tool (`timescale_query`) is env-driven too. It is
registered only when `TIMESCALE_PASSWORD` is set, and reads `TIMESCALE_HOST`
(default `timescaledb.data.svc.cluster.local`), `TIMESCALE_PORT` (5432),
`TIMESCALE_DB` (`sensors`) and `TIMESCALE_USER` (`cfoperator_ro`). Those
defaults name this project's own database, so anywhere else set them all.

## The full config

Everything below is optional. This is the long form of the same file — the
annotated kitchen sink that `config.yaml.example` used to be.

```yaml
# Observability Backends
#
# Every backend named here is one that ships: the names the agent accepts in
# _init_observability_backends (agent/agent.py). This deliberately lists no
# aspirational alternatives. A backend not named below does not exist yet, and
# a config naming one is not rejected: the agent logs "Unsupported ... backend"
# at startup and runs with that backend off. See docs/infrastructure-config.md
# for the shipped / planned / not-planned matrix and for what can be extended.
observability:
  # Metrics backend. Shipped: prometheus. An empty or absent url is the off
  # state. The query timeout is fixed in code (30s): a `timeout:` key here is
  # not read.
  metrics:
    backend: prometheus
    url: http://prometheus:9090

  # Logs backend. Shipped: loki. Optional: without a url there are no log
  # queries and nothing else changes. Same fixed 30s query timeout.
  logs:
    backend: loki
    url: http://loki:3100

  # Container runtimes - one or many (like notifications).
  # Shipped: kubernetes, docker, prometheus (bare-metal discovery)
  containers:
    - backend: kubernetes
      # Optional on this entry: kubeconfig and context. Unset here, the
      # top-level `kubernetes:` block below is used; unset there too, kubectl's
      # own default applies (the pod's service account, or KUBECONFIG).
      # kubeconfig: ~/.kube/config
      # context: homelab
    - backend: prometheus    # bare-metal Docker via Prometheus discovery + SSH
      ssh_user: sre          # the default when omitted
    # - backend: docker      # direct Docker API
    #   hosts:
    #     local: unix:///var/run/docker.sock
    #     worker-1: tcp://worker-1:2375

  # Alerts backend. Shipped: alertmanager
  alerts:
    backend: alertmanager
    url: http://alertmanager:9093

  # Notifications backend - choose one or many. Both processes read this one
  # list. The agent sends to slack, discord and alertmanager; the event
  # runtime sends to slack, discord and ntfy. Each skips an entry it has no
  # sink for, so ntfy reaches you only through the event runtime.
  notifications:
    - backend: slack
      webhook_url: ${SLACK_WEBHOOK_URL}
    - backend: discord
      webhook_url: ${DISCORD_WEBHOOK_URL}
    # ntfy: delivers the triage 'notify' action to a phone/desktop. url + topic
    # are required and env-driven so the (access-controlling) topic stays out of
    # the repo — set NTFY_URL/NTFY_TOPIC (+ optional NTFY_TOKEN) in the deploy.
    # Empty url or topic => sink skipped. All other fields are optional and fall
    # back to the sink's built-in defaults; override here to customize:
    #   priority_map:  {info: "3", warning: "4", critical: "5"}   # ntfy 1..5
    #   tags_map:      {info: information_source, warning: warning, critical: rotating_light}
    #   title: "CFOperator Event Runtime"
    #   timeout: 10
    #   default_priority: "3"    # for a severity priority_map does not name
    - backend: ntfy
      url: ${NTFY_URL}
      topic: ${NTFY_TOPIC}
      token: ${NTFY_TOKEN}
    # - backend: alertmanager    # agent only: posts its notifications as
    #   url: http://alertmanager:9093  # alerts; defaults to observability.alerts.url

  # OpenTelemetry tracing for investigations, triage and LLM calls. Off by
  # default; off means the SDK is never imported and nothing is exported.
  # endpoint / service_name are optional and fall back to the standard
  # OTEL_EXPORTER_OTLP_ENDPOINT / OTEL_SERVICE_NAME env vars. Spans carry
  # names, counts and timings, never prompt, completion or tool text.
  # The event runtime reads this same block (CFOP-317) and names itself
  # cfoperator-event-runtime unless service_name or the env var says.
  # See docs/llm-observability.md#tracing-opentelemetry-opt-in.
  tracing:
    enabled: false
    # endpoint: http://tempo:4318
    # service_name: cfoperator

# kubectl settings for the Kubernetes tools and the kubernetes container
# backend. Both keys are optional; unset, kubectl's own default applies (in a
# pod, its service account).
# kubernetes:
#   kubeconfig: ~/.kube/config
#   context: homelab

# LLM Configuration
llm:
  # Primary LLM (Ollama local)
  primary:
    provider: ollama
    url: http://localhost:11434
    model: qwen3:14b/no_think  # /no_think disables deliberative mode
    timeout: 180  # seconds; generous default for cold model loads
    # Context window to request on every Ollama chat call (options.num_ctx).
    # Optional, and absent by default ON PURPOSE. Ollama reloads a model
    # whenever a request's num_ctx differs from the loaded runner's, and the
    # runner's window is whatever the last client asked for — so a value
    # here that the host's other clients (cfassist, ad-hoc curl) do not send
    # reloads the model on every hand-over. Set it together with
    # OLLAMA_CONTEXT_LENGTH=<same number> on the Ollama host, host first.
    # Floor 2048, no ceiling. Independent of this key, the agent already
    # keeps the tool-loop history it re-sends each iteration under 75% of
    # the window: this value when set; else the window the runner actually
    # loaded (Ollama /api/ps); else 16384. The oldest tool results are
    # collapsed first. That bound is what stops a long investigation from
    # filling the window and being clipped by the runner. See chat.history
    # for its tunables. (CFOP-168, CFOP-390)
    # num_ctx: 16384

  # Fallback chain (on error/timeout). The api_key lines name the env vars
  # the deploy fills; a key can also be set live in Admin → LLM (CFOP-111),
  # where it is stored encrypted under CFOP_SESSION_SECRET, wins over the
  # env, and is never shown back. Executor Jobs still read the cluster Secret.
  fallback:
    - provider: groq
      model: llama-3.3-70b-versatile
      api_key: ${GROQ_API_KEY}
    - provider: xai          # xAI Grok — OpenAI-compatible API
      model: grok-3
      api_key: ${XAI_API_KEY}
    - provider: gemini       # NOT in the automatic escalation chain — see note
      model: gemini-3.6-flash
      api_key: ${GEMINI_API_KEY}
    - provider: deepseek     # NOT in the automatic escalation chain — see note
      model: deepseek-v4-pro # also the registry default when this entry is absent
      api_key: ${DEEPSEEK_API_KEY}
    - provider: anthropic
      model: claude-opus-4-8   # the id the code pins elsewhere (executor, judge)
      api_key: ${ANTHROPIC_API_KEY}
    - provider: openrouter   # LAST rung of the escalation chain — see note
      model: deepseek/deepseek-v4-pro  # also the registry default
      api_key: ${OPENROUTER_API_KEY}

  # Escalation order is fixed in code (ollama → groq → xai → anthropic →
  # openrouter, LLM_FALLBACK_ORDER in agent/agent.py); a fallback entry
  # supplies the model and key for its provider, not a position. Admin → LLM
  # draws this chain as it stands, head first, with a model picker on every
  # rung and a skipped rung marked "no key" or "no model" (CFOP-737). OpenRouter is last, so it only answers when
  # every rung above it has failed; its registry row pins OpenRouter's host
  # routing to the cheapest host that does not declare below fp8 (CFOP-259). Gemini and
  # DeepSeek are deliberately excluded from that chain so a paid escalation
  # that used to reach Anthropic cannot land on them — an entry here is the
  # model the selected backend (Admin → LLM selected_backend, or
  # ask_sre(backend=...)) resolves to when no model is chosen in the console.
  # DeepSeek and OpenRouter have registry defaults (deepseek-v4-pro,
  # deepseek/deepseek-v4-pro), so their entries are optional; the key is
  # enough. Groq, xAI, Gemini and Anthropic have none: with no entry here and
  # no model picked in Admin → LLM, that rung is skipped even with a key, so
  # the entry's model is the one that runs. The mutation judge
  # (remediation.judge below) does NOT read this list: it pins its own floor
  # model per provider in code, and OpenRouter is not a judge peer. (CFOP-104)

  # Optional dedicated triage classifier (an ollama model tag, served from
  # the triage host — llm.triage_url below, which defaults to llm.primary.url).
  # When set, alert triage tries this model first and falls
  # back to the normal chain on any failure or unparseable response; when
  # unset, triage uses the primary chain unchanged. Investigations are
  # unaffected. The console Admin -> LLM tab can override this live (DB over
  # config; 'off' there disables despite this key). (CFOP-57/58)
  # The shipped value below is a local fine-tune; see docs/triage-fine-tune.md
  # for what it is, how it was trained, and how to rebuild it. The v6 GGUFs
  # are on Hugging Face as aachtenberg/cfop-triage-ministral3-14b-v6
  # (CFOP-274/277; hf/README.md is the card), so a chart user can
  #   ollama pull hf.co/aachtenberg/cfop-triage-ministral3-14b-v6:Q4_K_M
  # instead of training one.
  # NOTE (raw-manifest deploys only): a config-only commit syncs the ConfigMap
  # but restarts nothing, so changing this key needs a manual rollout restart.
  # The Helm chart annotates both Deployments with checksum/config and rolls
  # them on `helm upgrade` by itself — chart users need no manual restart.
  # This installation runs v5-q4; v1-q4 stays registered as the rollback.
  # triage_model: cfop-triage-ministral3:v5-q4

  # Models per scope (CFOP-122). Each unattended path can run on its own
  # (backend, model) instead of riding the chat default: `sweep` (the
  # scheduled sweep phases), `summary` (the morning summary), `classifier`
  # (the one-shot remediation classifier). Two more are where a console
  # chat SESSION starts (CFOP-417): `chat` for a plain session, `handoff`
  # for an Ask-console session opened from a remediation or investigation
  # row — point `handoff` at a frontier model and every handed row gets it,
  # while plain chat stays on the cheap default. The seat is resolved when
  # the session is created and stored on it; the console chip then changes
  # that one session only. Either key may be omitted —
  # backend alone means that backend's selected model, model alone means
  # the chain picks the backend. Absent entirely = 'auto', what the chain
  # resolves. Admin → LLM overrides any of these live from the step's own
  # picker (DB keys `<scope>_backend` / `<scope>_model`); choosing Default
  # there hands the step back to this file. The Judge pickers drive
  # remediation.judge.models, Triage keeps llm.triage_model, and the executor
  # chain / deep tier are env-only, so they are shown locked.
  # scopes:
  #   sweep:
  #     backend: ollama
  #     model: gemma4:26b
  #   classifier:
  #     backend: groq
  #   dedupe:                   # CFOP-545, with remediation.model_dedupe on
  #     backend: openrouter
  #     model: anthropic/claude-haiku-5.5
  #   handoff:
  #     backend: anthropic
  #     model: claude-opus-5-5

  # Ollama host for triage, when it should NOT be llm.primary.url. Optional;
  # absent means "use the primary host". Lets the triage model run on a
  # different ollama box than investigations — e.g. a spare 16GB GPU — so the
  # two models do not evict each other on one shared card (CFOP-175). The
  # named host must actually serve llm.triage_model. The DB key `triage_url`
  # overrides this if written, but the console does NOT expose a field for it
  # yet (unlike triage_model) — cutover is YAML-only for now. Same CFOP-154
  # posture as "absence means primary". Investigations and embeddings are
  # unaffected; each already carries its own url.
  #
  # Footgun until the console field ships: Admin -> LLM's triage-model picker
  # lists /api/models/ollama, which is the PRIMARY host's tags. Once triage_url
  # points elsewhere, changing the triage MODEL from Admin offers the wrong
  # host's models — set the model in YAML alongside triage_url, or pull the
  # same tags on both hosts.
  # triage_url: http://10.0.0.16:11434

  # Whole-chain circuit breaker (CFOP-321). After failure_threshold walks of
  # the provider chain in which every rung failed, within window_seconds, LLM
  # calls fail at once ("LLM circuit open until ...") for cooldown_seconds;
  # then one probe call decides whether it closes. Investigations refused
  # meanwhile are recorded failed, not left holding the investigation lock
  # through a walk known to fail. A walk where every rung answered 4xx is
  # not counted (that is the request, not the providers). The window is long
  # because a walk that ends in timeouts takes rungs x llm.primary.timeout.
  # Optional; these are the defaults. failure_threshold: 0 disables it.
  # circuit_breaker:
  #   failure_threshold: 3
  #   window_seconds: 1800
  #   cooldown_seconds: 300

  # Embeddings (for semantic search)
  embeddings:
    provider: ollama
    url: http://localhost:11434
    model: nomic-embed-text

# Database
database:
  host: postgres
  port: 5432
  database: cfoperator
  user: cfoperator
  password: ${POSTGRES_PASSWORD}

# OODA Loop Configuration
ooda:
  # Reactive mode: check for alerts every N seconds
  alert_check_interval: 10

  # Poll observability.alerts.url every alert_check_interval and investigate
  # what fires. Default true. Set false where the event runtime is the alert
  # intake and drives investigations over POST /v1/investigate.
  # reactive_poll: true
  #
  # The POST /v1/investigate queue. Past this many waiting, a request gets a
  # 503, which event_runtime waits out and resends. Default 32.
  # investigation_queue_size: 32
  # A retry carrying the same idempotency_key (or alert_id) inside this window
  # is absorbed instead of queued twice. In memory, so a restart clears it.
  # Default 3600.
  # investigation_dedup_ttl_seconds: 3600
  #
  # How often the loop logs its "OODA heartbeat:" line, so a quiet agent still
  # shows it is alive. Default 300; a heartbeat_interval console setting
  # (30-3600) wins.
  # heartbeat_interval_seconds: 300

  # Tier-1 noise reduction (see docs/noise-reduction.md). When an alert is about
  # a recoverable runtime condition (restart/terminated/exit-code/not-ready/
  # crashloop/oom, or a readiness/liveness/startup probe failure) and the pod is
  # healthy right now:
  #   - skip the deep investigation entirely (early-exit to 'monitoring'), and
  #   - downgrade any needs_action that recovered during investigation.
  # Flapping and still-broken pods still investigate. Each class has its own
  # flapping guard: restarts leave lastState.terminated.finishedAt *and*
  # startTime (age of last restart, plus lifetime rate = restartCount / pod
  # age), while a probe restarts nothing, so the probe class asks how long
  # the pod has held Ready. Lifetime restartCount alone is not the
  # restart-class signal — it only goes up, so a pod that crashed months ago
  # would never clear a count gate.
  noise:
    enabled: true
    recovered_restart_stable_seconds: 600  # restart class: last restart must be this old
    recovered_restart_max_per_day: 6       # restart class: lifetime restarts / pod age
    recovered_ready_stable_seconds: 600    # probe class: Ready must have held this long

  # Proactive mode: deep sweep every N seconds (1800 = 30 minutes)
  sweep_interval: 1800

  # How often the filed-row re-verification tick runs (CFOP-185), when
  # remediation.queue_reverify is on. Two orders of magnitude slower than the
  # tracker hand-off because each pass is a tool-using frontier call, not an
  # HTTP round trip, and a filed row's world changes in hours. Floor 60,
  # ceiling 86400; a `remediation_reverify_interval` DB setting wins over this.
  remediation_reverify_interval_seconds: 900

  # The other remediation ticks, in seconds. Each has a console setting of the
  # same name without `_seconds` that wins over it, clamped to the range shown.
  # remediation_drain_interval_seconds: 60     # start executor Jobs (10-3600)
  # remediation_reap_interval_seconds: 300     # requeue dead leases (60-3600)
  # remediation_verify_interval_seconds: 300   # reconcile open PRs (30-3600)
  # remediation_tracker_interval_seconds: 60   # tracker hand-off (30-3600)

  # On SIGTERM (a deploy), how long the agent waits for in-flight traced work
  # (a sweep, an investigation, a chat turn) to finish before ending what is
  # still open as Interrupted, exporting it and exiting. An idle agent exits
  # at once. New POST /v1/investigate requests get a 503 meanwhile, which
  # event_runtime waits out and resends to the next pod (CFOP-395). The final export takes up to 5s more, so keep this
  # plus 5 below the pod's terminationGracePeriodSeconds (default 30), or
  # the kubelet's SIGKILL lands first. 0 to 600; default 20 (CFOP-394).
  # shutdown_grace_seconds: 20

  # What to sweep
  sweep:
    metrics: true
    logs: true
    containers: true
    baseline_drift: true
    learning_consolidation: true
    # Tool-call iterations allowed per sweep phase. Sweeps are bounded
    # data-gathering, not open-ended chat — keep this small. Default 12.
    max_iterations: 12

  # Morning summary (TPS report style)
  morning_summary:
    enabled: true
    hour_start: 7   # Start checking at 7 AM
    hour_end: 9     # Stop checking at 9 AM
    # Sent once per day: the date is stored in agent settings
    # (morning_summary_sent_on) after the digest is stored, so a pod
    # restart inside the window does not re-run it. If the database is
    # unreachable the window is skipped rather than run unguarded — a
    # missed summary beats a duplicate one, which re-feeds the
    # remediation queue.

# Parallel sweeps (optional). With two or more enabled instances listed here,
# the sweep phases fan out across them instead of running one after another
# on the primary; below two available, the sweep runs sequentially. The
# console can switch an instance off live (kept in the ollama_pool_disabled
# setting).
# ollama_pool:
#   instances:
#     - name: gpu-a
#       url: http://10.0.0.14:11434
#       model: gemma4:26b

# Chat Interface
chat:
  enabled: true
  port: 8083
  # Tool-call rounds a console chat turn may take before the forced final
  # answer, and the cap for any tool loop that does not set its own. Default
  # 10; a max_tool_iterations console setting (1-50) wins over it. Sweep
  # phases have their own cap, ooda.sweep.max_iterations.
  # max_tool_iterations: 10
  # Max chars of a single tool result appended to the LLM context. Oversized
  # output (kubectl dumps, Loki log floods) is clipped to the head plus a
  # marker, so one fat result can't inflate every later turn. Default 6000.
  max_tool_result_chars: 6000
  # End a tool loop early once this many calls in a row repeat a (tool, args)
  # call already made in it: the next turn is the forced final answer, as at
  # the iteration cap. "Already made" means anywhere earlier in the loop, not
  # just the call before, so A,B,A,B,A counts as three repeats. Applies to
  # sweeps, investigations and chat alike. 0 turns it off. Default 3
  # (CFOP-271).
  # stagnation_repeats: 3
  # How the Ollama tool loop keeps its re-sent history inside the model's
  # window (CFOP-168, CFOP-390). The budget is budget_fraction of the window
  # the runner actually has: llm.primary.num_ctx when set, else the loaded
  # model's own context_length (Ollama /api/ps, re-read every
  # runner_window_ttl_seconds), else fallback_window. Over budget, the oldest
  # tool results are collapsed to a stub, never the turn just requested nor
  # the keep_recent results before it, down to low_water_fraction of the
  # budget in one batch. Collapsing well under, rather than just under,
  # matters on sliding-window models such as gemma4: any change to an earlier
  # message re-processes the whole prompt, so a bound that trims a little on
  # every turn costs a full re-process every turn. Every key is optional; the
  # values below are the defaults.
  # history:
  #   budget_fraction: 0.75
  #   low_water_fraction: 0.6
  #   keep_recent: 4
  #   fallback_window: 16384
  #   runner_window_ttl_seconds: 300
  # Replace secret-shaped values in tool results — env dumps, kubectl Secrets,
  # key files, tokens, connection-string passwords, webhook URLs — with ***
  # before the result reaches any model or the console transcript. The key is
  # kept, so the model still sees that POSTGRES_PASSWORD is set. Applies to
  # every provider, local Ollama included, because the transcript is readable
  # by any member whatever the model was. Default true; false only for an
  # all-local setup whose operator wants raw values (CFOP-272).
  redact_tool_results: true

# Web search (optional). With a SearXNG base URL set, the agent registers a
# `web_search` tool; without one the tool does not exist.
# search:
#   url: http://searxng:8080

# Investigations
investigations:
  # Every step of an investigation's tool loop is recorded for the console's
  # Explain view (CFOP-324): what the model was told, what it said between
  # calls, each tool call with its arguments and the redacted result it was
  # handed, provider switches and the final answer. Rows past this many days
  # are pruned once a day. Cockpit sessions and the investigation's findings
  # are never pruned. 0 keeps traces forever. Default 30.
  trace_retention_days: 30

# Event Runtime
event_runtime:
  # Outbound liveness ping to a dead-man's-switch endpoint (CFOP-152).
  #
  # The runtime already exports `cfoperator_event_runtime_last_poll_timestamp_seconds`,
  # which is the better in-cluster signal: alert on `time() - metric > N` and a
  # poll loop that is alive but failing every cycle reads as stale. But that
  # metric is scraped by a Prometheus in the same cluster and routed by an
  # Alertmanager in the same cluster, so the failures that take out the cluster
  # take out the evidence too.
  #
  # This block covers that last case, and ONLY that case. It pushes to a URL you
  # own; the endpoint alerts when the pings stop. healthchecks.io, an Uptime Kuma
  # push monitor, a cron-ping on a VPS -- nothing here is vendor-specific.
  #
  # Off unless `url` is set. There is deliberately no default: the absence of a
  # URL is what disables the feature, so a value here would enable it for every
  # installation and aim it at nothing.
  #
  # Treat the URL as a credential. On most of these services the ping path IS
  # the authentication, so put it in a secret, not in a repo. Nothing logs it.
  # heartbeat:
  #   url: ${CFOP_HEARTBEAT_URL}
  #   method: GET            # GET or POST; anything else falls back to GET
  #   timeout_seconds: 5     # a slow endpoint must not stall the poll loop
  #   min_interval_seconds: 0  # 0 = ping after every clean poll cycle
  scheduler:
    backend: json-file  # or apscheduler
    # jobstore_url: postgresql://user:password@host:5432/dbname  # optional; defaults to event runtime Postgres DSN, else local SQLite
    # spool_path: /var/lib/cfoperator/event-runtime/apscheduler-fired.jsonl
    misfire_grace_time_seconds: 300
  persistence:
    postgres:
      enabled: true
      table_name: event_runtime_events
      # dsn: ${CFOP_EVENT_RUNTIME_PG_DSN}  # optional override; defaults to top-level database config
  host_observability:
    # On unless CFOP_EVENT_RUNTIME_HOST_OBSERVABILITY_ENABLED is 0/false/no/off;
    # an `enabled:` key here is not read. CFOP_EVENT_RUNTIME_HOST_OBSERVABILITY_JSON,
    # or a JSON file named by CFOP_EVENT_RUNTIME_HOST_OBSERVABILITY_CONFIG_PATH,
    # replaces this whole block.
    refresh_interval_seconds: 300
    default_to_local: true
    include_discovered_targets: true
    providers:
      - type: local
      # - type: ssh
      #   hosts:
      #     edge-01:
      #       address: 10.0.0.10
      #       ssh:
      #         user: sre
      #         key_path: ${HOME}/.ssh/id_ed25519
      #   connect_timeout: 5             # seconds; defaults shown
      #   command_timeout: 15
      #   strict_host_key_checking: false
      # - type: prometheus
      #   url: http://prometheus:9090
      #   discover: true
      #   job_pattern: node-exporter|node_exporter
      # - type: k3s
      #   url: http://prometheus:9090
      #   discover: true        # auto-discover nodes via kube_node_info
      #   timeout: 10           # Prometheus query timeout in seconds
  # Deep-investigation tier: host-shaped escalate / low-confidence verdicts
  # launch an ephemeral k8s Job running headless Claude Code that SSHes into
  # the affected host (journalctl, dmesg, disk health) and posts its report
  # back through the normal completion path. Read-only by design; proposed
  # fixes flow through the existing remediation PR gates.
  #
  # Every key below has the CFOP_DEEP_* override named beside it, and a set
  # env var wins over the YAML. The values shown are the defaults.
  deep_investigation:
    enabled: false                      # CFOP_DEEP_INVESTIGATION_ENABLED
    image: ghcr.io/aachtenberg/cfoperator-worker:main   # CFOP_DEEP_WORKER_IMAGE
    namespace: apps                     # CFOP_DEEP_JOB_NAMESPACE
    service_account: cfoperator-worker  # CFOP_DEEP_SERVICE_ACCOUNT; read-only SA the Job runs as
    secrets_name: cfoperator-secrets    # CFOP_DEEP_SECRETS_NAME; holds ANTHROPIC_API_KEY + completion secret
    image_pull_secret: ghcr-pull-secret # CFOP_DEEP_IMAGE_PULL_SECRET
    ssh_secret_name: cfop-forensics-ssh # CFOP_DEEP_SSH_SECRET_NAME; dedicated forensics SSH keypair
    ssh_user: ""                        # CFOP_DEEP_SSH_USER; REQUIRED — no default; the tier refuses without it
    # Where the Job posts its report back (event runtime service URL).
    # Required — the tier stays off without it. CFOP_DEEP_COMPLETION_BASE_URL
    completion_base_url: ""
    # agent_url: ""                     # CFOP_DEEP_AGENT_URL, else CFOP_AGENT_URL (KB ingest)
    max_concurrent: 2                   # CFOP_DEEP_MAX_CONCURRENT
    daily_budget: 10                    # CFOP_DEEP_DAILY_BUDGET (launches/day)
    # Where the daily_budget count is kept. Empty means
    # $CFOP_EVENT_RUNTIME_DIR/deep-investigation/budget.json, and that
    # directory defaults to ~/.cfoperator/event-runtime.
    # budget_state_path: ""             # CFOP_DEEP_BUDGET_STATE_PATH
    active_deadline_seconds: 900        # CFOP_DEEP_ACTIVE_DEADLINE_SECONDS; hard Job kill
    claude_timeout_seconds: 600         # CFOP_DEEP_CLAUDE_TIMEOUT; claude -p timeout (margin for post-back)
    ttl_seconds_after_finished: 21600   # CFOP_DEEP_TTL_SECONDS; finished Jobs visible for 6h
    default_template: host-forensics    # CFOP_DEEP_TEMPLATE; worker prompt template
    default_model: claude-opus-4-8      # CFOP_DEEP_MODEL (haiku/sonnet = cost knob)
    routing:
      confidence_threshold: 0.4         # CFOP_DEEP_CONFIDENCE_THRESHOLD
      route_escalate: true              # CFOP_DEEP_ROUTE_ESCALATE; host-shaped escalate -> deep_investigate
      route_low_confidence_investigate: true   # CFOP_DEEP_ROUTE_LOW_CONFIDENCE
      escalate_fallback_action: notify  # CFOP_DEEP_ESCALATE_FALLBACK; non-host escalate verdicts
      # Unclean-reboot alerts (details.boot_forensics, posted by the on-host
      # oneshot) skip triage and go straight to the worker with the
      # boot-forensics template. CFOP_DEEP_ROUTE_BOOT_FORENSICS
      route_boot_forensics: true
    # Read-only tool ceiling the worker already bakes in. Omit to keep the
    # full list (ssh, kubectl get/describe/top, Read). Listing a subset
    # narrows; extras such as `kubectl delete` are dropped, never added.
    # CFOP_DEEP_ALLOWED_TOOLS (comma-separated) wins over this key: present
    # even empty refuses every tool; omit the env var to honour YAML / the
    # baked-in ceiling.
    # allowed_tools:
    #   - "Bash(ssh *)"
    #   - Read

# Git & GitHub Integration
# Maps repositories to infrastructure targets so the agent can correlate
# code changes with alerts and investigate recent deployments.
#
# The console manages this list too: Admin -> Repos adds, edits and removes
# linked repos live (no restart, and in k8s no ConfigMap edit). A list saved
# there is stored in the database and REPLACES this block for the running
# system — the tab says which source is live, names any entry here that it is
# shadowing, and offers a revert. Precedence:
#   CFOP_GIT_REPOS_JSON (event runtime only) > the console list > this file.
# The agent applies a console change immediately; the event runtime resolves
# the list at startup, so its commit enrichment picks one up on its next
# restart.
git:
  github:
    token: ${GITHUB_TOKEN}
    # api_url: https://api.github.com  # override for GitHub Enterprise
  repos:
    - name: my-manifests
      github: my-org/my-manifests
      branch: main
      # path: ~/repos/my-manifests  # optional: local clone for git blame/diff; GitHub API is the default
      # ssh:                    # optional: for remote git access when using path on another host
      #   user: sre
      #   address: 10.0.0.5
      #   key_path: ${HOME}/.ssh/id_ed25519
      #   known_hosts_path: ${HOME}/.ssh/known_hosts  # enables StrictHostKeyChecking=yes
      hosts:
        - worker-1
      services:
        - apps
        - monitoring

# Remediation (Phase B) — turn a verified needs_action investigation into a
# concrete fix proposal. See docs/REMEDIATION.md#components.
#
# Defaults OFF, and `profile: investigate` forces every flag here off regardless
# of what is written.
#
# With `enabled: true` alone the agent DRY-RUNS: it attaches a patch candidate
# or a precise decline reason to the investigation result and stops there.
#
# With `open_prs: true` it opens a real pull request against the manifest repo
# below. It still never touches the running cluster — the merge button is the
# only thing that deploys, and that stays a human's. Bounded by
# `max_open_prs` so a bad night cannot flood the repo.
remediation:
  enabled: false
  open_prs: false          # open a PR on the manifest repo (human merges it)
  deep_open_prs: false     # deep-investigation diffs -> PRs (same gates + shared cap)
  default_repo: my-manifests    # which `git.repos[].name` owns manifests to patch
                                # (absent, the proposer falls back to
                                # homelab-infra, this project's own repo)
  max_open_prs: 3
  max_drain_per_tick: 3         # executor Jobs the drainer may start per tick
  # How a change reaches YOUR cluster (CFOP-148). This is the one thing an
  # investigating model cannot work out for itself and must not guess: a fleet
  # deployed through GitOps and a box you `kubectl apply` to want opposite
  # advice, and getting it wrong is silent — the model picks a FIX target kind
  # that no part of this system can act on, and the row parks at needs-human
  # having never been attempted.
  #
  # Omit the block, or leave `mode: none`, and the investigator is told nothing
  # about delivery at all. That is the default on purpose: an installation that
  # has not said how it deploys gets no guess about its own cluster.
  #
  # Omitting and `none` are the same to the PROMPT and different to the LOG.
  # Nothing is added to the prompt either way. But omitting it is not free and
  # the silence is easy to miss -- this installation ran the feature for twelve
  # hours with the block absent and only found out from a parked remediation
  # row (CFOP-154) -- so when `queue_feed` is on and no mode is set, the agent
  # logs one warning at startup naming this key. Writing `mode: none` is how
  # you say you meant it, and it silences that warning.
  #
  # This is also why `mode` has no value in the default schema: a default gets
  # merged into your config before anything downstream can tell it apart from
  # something you wrote, which is precisely the distinction the warning needs.
  delivery:
    # gitops   manifests live in a git repo; the executor opens a PR and a
    #          syncer reconciles it. `gitops-manifest` becomes the preferred
    #          target kind and direct-to-cluster steps are ruled out.
    # direct   no manifest repo; changes are applied to the cluster. Prefers
    #          `k8s-object` / `k8s-imperative` and rules out `gitops-manifest`.
    # none     say nothing (default).
    mode: none
    # gitops only. A `git.repos[].name` or an owner/name slug; falls back to
    # `default_repo` above, and resolved against the registry before it is
    # shown to the model. If neither resolves, the guidance is suppressed
    # ENTIRELY and a warning is logged: a gitops-manifest target with an
    # unresolvable repo is refused downstream, so steering the model there
    # would only produce a fix that cannot be queued. `mode: gitops` with no
    # resolvable repo therefore behaves like `none` until you register one.
    # repo: my-manifests
    # gitops only, optional. Whatever actually syncs the repo — named in the
    # prompt purely so the model's wording matches your stack. Free text: this
    # is not an integration, and nothing here is ArgoCD-specific.
    # tool: ArgoCD
    # Optional free text appended verbatim to whichever mode is selected, for
    # a site rule the two modes above do not cover.
    # notes: ""
  # Queue / executor flags. Also toggleable live from the operator console,
  # which stores them in the database — the database wins over this file, and
  # `profile: investigate` wins over both.
  queue_feed: false
  queue_drain: false
  queue_reap: false
  queue_verify: false
  # CFOP-170: hand needs-human rows to an issue tracker (Plane / GitHub Issues /
  # Jira) through the cfop-tracker service. A parked row with no PR is filed and
  # moves to `filed` — out of the active list, groomed or discarded in the
  # tracker, and the row follows (done → resolved, cancelled → rejected). Rows
  # with a PR get an issue too, at high priority, and keep their status.
  queue_tracker: false
  max_tracker_per_tick: 10      # creates / comments / polls per tick
  tracker:
    url: ""                     # http://cfop-tracker.<ns>.svc.cluster.local:8092 (or CFOP_TRACKER_URL)
    console_url: ""             # public console address for links in items (or CFOP_CONSOLE_URL); never guessed
  # CFOP-185: re-check filed rows against live state. Nothing else re-reads a
  # filed row, and most stop being true on their own — of six on this fleet,
  # three had fixed themselves overnight and two were false diagnoses. The pass
  # runs on the judge rung (never the vendor that filed the row) under a
  # verify-only tool policy, and closes the row; the tracker tick above then
  # transitions the item on whichever backend holds it. A rejection also writes
  # an `antipattern` learning, so the reporting model retrieves the correction
  # next time. Fails OPEN: anything short of a clear verdict leaves the row.
  # While it is on, the same pass also runs BEFORE the hand-off (CFOP-845): a
  # parked row with no PR is held back from the tracker until the pass has
  # looked once. Closed, it is never filed; left open, it is filed with the
  # verifier's note. A row with no verdict after `max_hold_seconds` is filed
  # unchecked, as it would have been.
  queue_reverify: false
  max_reverify_per_tick: 2      # frontier tool-calls, so deliberately small
  reverify:
    min_age_seconds: 3600       # leave a just-written row alone; its evidence is fresh
    recheck_after_seconds: 86400  # an `open` row rotates daily, not every tick
    max_iterations: 10          # tool rounds per row
    max_hold_seconds: 7200      # longest a row waits for its check before it is filed anyway
  # CFOP-545: the dedupe model step. When the cfop-dedupe tiers say an enqueue
  # is new and open rows exist, ask a model whether it is the same fix as one
  # of them, reworded (the class no exact tier can match). Asked outside the
  # enqueue lock, for the investigation, sweep-fallback and summary paths only;
  # chat and console asks are the operator's and are never folded by a model.
  # model_dedupe alone is shadow: the answer lands on the row as
  # payload.dedupe.model and nothing folds. model_dedupe_fold lets an answer
  # fold the row onto the one it named, if that row is still open. The model is
  # the `dedupe` scope under llm.scopes (or Admin → LLM), any backend. Score a
  # seat first with benchmarks/dedupe_model_eval.py.
  model_dedupe: false
  model_dedupe_fold: false
  # CFOP-133 / CFOP-128 / CFOP-131. Which classes may auto-execute, and the
  # numbers around that gate. Omitting the block keeps gitops-patch and
  # node-action at 0.8. An empty `classes` list disables auto-execution.
  # Names the code does not know, and classes that exist to park
  # (k8s-imperative, data-fix, external-system, manual), are dropped with a
  # warning — config cannot give the executor a Job it has no runner for.
  # `k8s-action` is allowed here so CFOP-61 can opt it back in without a
  # park-only veto; it is not in the default. node-action is classifier-fed
  # (FIX kind `host` still stamps no confidence); summary hunches stay
  # capped at 0.5 and cannot auto-SSH.
  auto:
    classes: [gitops-patch, node-action]
    min_confidence: 0.8
  summary_confidence_cap: 0.5   # morning-summary hunches; investigation-fed rows are not clamped
  lease_timeout_s: 1800         # reaper: in-flight executor Jobs older than this are presumed dead
  max_attempts: 3
  # cfop-dedupe (CFOP-538): decides whether an enqueue is new or belongs on a
  # row already open. CFOP_DEDUPE_URL wins over this key, and compose and the
  # Helm chart set it for you (with CFOP_DEDUPE_SHARED_SECRET). Unset, nothing
  # is asked and the agent's exact-key check alone decides.
  # dedupe:
  #   url: http://cfop-dedupe:8093
  # Where and how the drain runs executor Jobs, one per queue row. Every key
  # is optional. The defaults shown are this project's own deployment, so an
  # install elsewhere sets namespace, secrets_name, git_repo and
  # completion_base_url; the Helm chart's ConfigMap fills those in for you.
  # The LLM chain and node-action are described in docs/REMEDIATION.md#components.
  # executor:
  #   namespace: apps             # or CFOP_EXECUTOR_NAMESPACE
  #   image: ghcr.io/aachtenberg/cfoperator-executor:main  # or CFOP_EXECUTOR_IMAGE
  #   service_account: cfoperator-executor
  #   secrets_name: cfoperator-secrets  # GITHUB_TOKEN, ANTHROPIC_API_KEY,
  #                               # CFOP_COMPLETION_SHARED_SECRET
  #   image_pull_secret: ghcr-pull-secret
  #   completion_base_url: http://cfoperator.apps.svc.cluster.local:8083/v1/remediations
  #                               # or CFOP_EXECUTOR_COMPLETION_BASE_URL
  #   git_repo: aachtenberg/homelab-infra  # or CFOP_GIT_REPO; a row's own
  #                               # repo wins over both
  #   git_base: main
  #   ttl_seconds_after_finished: 3600
  #   active_deadline_seconds: 900
  #   llm:                        # passed to the Job as CFOP_EXEC_LLM_*
  #     backend: anthropic
  #     model: ""
  #     base_url: ""
  #     chain: []                 # ordered rungs (CFOP_EXEC_LLM_CHAIN)
  #   node_action:                # gated host fixes over SSH
  #     enabled: false            # the console kill-switch overrides it live
  #     allow_binaries: []        # the ceiling; none declared refuses every
  #     allow_systemctl_verbs: [] # node-action, and the console only narrows
  #     max_commands: 4
  #     ssh_secret: cfop-forensics-ssh
  #     ssh_user: ""
  #     model: claude-opus-4-8    # its own floor, never the executor's model
  #     llm_chain: []             # a host action falls back only if this says so
  #     change_record:
  #       url: ""                 # or CFOP_EXEC_CHANGE_URL. Unset, every
  #                               # node-action parks at needs-human
  #   image_pull_policy: Always   # default. Never/IfNotPresent runs a locally
  #                               # loaded image (the kind e2e builds its own)
  #   github_api_url: ""          # unset = api.github.com; set for GitHub
  #                               # Enterprise, or a stub (passed as GITHUB_API_URL)
  #   github_api_allow_http: false  # true lets an http:// github_api_url carry
  #                               # GITHUB_TOKEN in cleartext; local stubs only
  #   tolerations: []             # verbatim onto the Job's pod spec. Needed
  #                               # when every node carries a NoSchedule taint,
  #                               # or the Job sits Pending until its deadline
  # The mutation judge (CFOP-70). Before a remediation that would auto-execute
  # is enqueued, a FRONTIER model is asked whether the change should be made
  # unattended at all — a different question from the one the classifier
  # answers, and the one nothing was asking when the pipeline proposed
  # un-pinning a deployment from the node it deliberately runs on.
  #
  # These are peers, tried in order. A backend with no API key present is
  # skipped, so listing all four costs nothing and means one vendor outage
  # does not park every remediation — on 2026-08-28 three of them failed at
  # once (400 / 403 / 404) and every auto-eligible row parked.
  #
  # Omit the block entirely to get all four in this order. Anything not in
  # {deepseek, anthropic, xai, gemini} is dropped with a warning, never
  # treated as a new frontier tier.
  #
  # `models` re-points a backend (CFOP-121). Each backend defaults to the
  # model pinned in code (_JUDGE_MODEL_FLOOR); this key overrides that, and a
  # knowledge-base setting `judge_model_<backend>` overrides BOTH so the
  # console can repoint a judge live — the precedence llm.triage_model uses.
  #
  # One thing the knob cannot do is point the veto at a vendor's cheap tier:
  # a model whose name carries a known fast-tier marker (flash / mini / nano /
  # micro / tiny / fast / haiku / lite / turbo / instant / small) is refused
  # at read time, logged, and the pinned default is used instead. The gate
  # exists because a cheap model's confident wrong answers opened three bad
  # PRs (CFOP-70).
  #
  # Be clear on what that guard is worth: it is a DENYLIST of the names
  # vendors use for their cheap tier, not a frontier allowlist. A mid-tier or
  # superseded id carrying none of those markers is accepted and you are
  # trusted for it. An allowlist was rejected on purpose — enumerating each
  # vendor's current top model is exactly the failure CFOP-107 hit twice,
  # where a pinned id the vendor had retired 404'd in production.
  #
  # The judge also skips any peer from the VENDOR that wrote the
  # recommendation, and parks the row if that leaves nobody. Vendor, not the
  # exact id: otherwise re-pointing a backend with `models` above would switch
  # that guard off as a side effect. Consequence worth knowing: leading with
  # deepseek buys availability for every row EXCEPT the ones deepseek itself
  # reported -- those still park when the other peers are down.
  judge:
    providers: [deepseek, anthropic, xai, gemini]
    models:
      deepseek: deepseek-v4-pro

# Incident cockpit — the session `cfassist attach <id> --spawn` launches, in a
# pod or on a host outside the cluster (docs/cockpit.md). Every key is
# optional; the defaults below are what the spawner uses when this block is
# absent. The corresponding CFOP_COCKPIT_* env vars win over the file, because
# they are set by the same manifest that sets the image tag.
cockpit:
  # --- tier 1: the ephemeral pod ------------------------------------------
  namespace: apps
  image: ghcr.io/aachtenberg/cfoperator-cockpit:main
  service_account: cfoperator-cockpit   # read-only; needs the chart's cockpit.enabled
  image_pull_secret: ghcr-pull-secret
  agent_url: http://cfoperator.apps.svc.cluster.local:8083   # what the POD calls
  ttl_seconds: 14400          # activeDeadlineSeconds — the session, and its token
  ttl_after_finished_seconds: 3600
  # Per-runtime, not fleet-wide: two cockpits in the cluster, and two on each
  # host. The host half is what bounds how many session tokens can be sitting
  # on a machine that has no cluster-side ceiling above it.
  max_concurrent: 2
  # The model the in-pod session talks to. Defaults to the agent's own
  # llm.primary.url / llm.primary.model (where the loader puts the flat llm.url
  # and llm.model keys), so the cockpit and the investigation share a model.
  # It has to be an address the FLEET can reach — a loopback URL means "the
  # machine the session runs on", which is not this one.
  # llm_url: http://ollama:11434
  # llm_model: gemma4:26b

  # --- tiers 2/3: hosts outside the cluster (CFOP-36) ----------------------
  # Reached by ssh from the agent, so unlike tier 1 these need a credential in
  # the agent pod. Hosts themselves come from infrastructure.hosts (above) —
  # the same inventory the SSH tools and the host sweep use.
  #
  # The agent URL the SESSION calls, which is not agent_url: that one is
  # cluster DNS by design and a Pi cannot resolve it. Unset here means
  # agent_url is used, and a spawn onto a host is REFUSED (with this key
  # named) rather than producing a session that cannot fetch its briefing.
  # host_agent_url: http://10.0.0.14:8083
  #
  # Where the chart mounts the ssh secret, and the login to use for hosts
  # whose infrastructure.hosts entry does not set one. The directory is a
  # staging point, not ~/.ssh: a secret volume is root-owned and
  # group-readable, which ssh refuses for a private key, so the agent copies
  # it to ~/.ssh at 0600 on first use. A cockpit session (CFOP-146) gets a
  # *copy* of that key in its own credential (the Job Secret, or the host
  # session directory) so `ssh raspberrypi5` works and the copy dies with the
  # TTL; the standing secret is not mounted on the cockpit.
  # ssh_secret_dir: /cockpit-ssh
  # ssh_user: sre
  # ssh_key_path: ''          # explicit -i, when the staged default is wrong
  # ssh_connect_timeout: 5
  # ssh_command_timeout: 30
  #
  # How long a capability probe is trusted. Successes only: a probe FAILURE is
  # cached for about a connect timeout, so fixing the key or the route works on
  # the next attempt rather than fifteen minutes later.
  # probe_cache_seconds: 900
  #
  # The janitor sweep — removes cockpit containers and /tmp sessions whose
  # recorded expiry has passed. The `cockpit_reap_interval` console setting
  # (seconds) wins over this, so it can be changed without a redeploy.
  # janitor_interval_seconds: 900
  #
  # Let tier 3 create its self-destruct timer through `sudo -n systemd-run` on
  # a host with no user systemd manager. Off by default: without it such a host
  # degrades to the ssh tier and the janitor carries the cleanup alone.
  # allow_sudo: false
  #
  # The cfassist release tiers 3/3b deliver to the host. Pinned so a session is
  # reproducible; it must be a tag that exists, and a spawn says so loudly if
  # it does not. Defaults to cfassist-go's own Version.
  # cfassist_version: 0.13.8
  # release_base: https://github.com/aachtenberg/cfoperator/releases/download
  #
  # ---- the browser bridge (CFOP-75) ----------------------------------------
  #
  # Lets the console open a terminal on a host-tier cockpit. Its own listener
  # rather than a path on :8083, because the console runs under Waitress, which
  # cannot upgrade a connection. Off by default: this is the sharpest port the
  # agent can open, and it should exist only where someone asked for it.
  # bridge_enabled: false
  # bridge_port: 8084
  # bridge_bind: 0.0.0.0
  # bridge_max_sessions: 2    # terminals carried at once; one more is refused as busy
  #
  # Which pages may open a terminal. There is NO default and no wildcard: with
  # this unset the bridge refuses to listen at all rather than starting up and
  # rejecting every connection. Set it to the console's own origin, exactly as
  # it appears in the address bar — scheme, host and port; a trailing slash and
  # letter case are both forgiven.
  # bridge_origins: http://10.0.0.14:8083
  #
  # A connection needs an `investigate`-scoped token, the same one
  # `cfassist attach` mints for an interactive session, and the cockpit it asks
  # for has to already exist — the bridge attaches, it never spawns.
  #
  # Tier 1 (`pod`) is refused by name unless BOTH of these are set (CFOP-59
  # Phase B): this runtime flag, and the chart's `cockpit.bridgePodAttach`,
  # which grants the agent `create` on pods/attach. They are separate on
  # purpose — the flag without the grant fails the attach with a readable
  # "forbidden", the grant without the flag keeps the bridge refusing — so
  # opening a browser terminal into a cluster pod is never a side effect of one
  # edit. The host tiers (ssh/systemd/container) need neither.
  # bridge_pod_tier: false
  #
  # Where the BROWSER drawer lands when the affected machine cannot have a
  # session — no host resolved from the investigation, a name with no
  # infrastructure.hosts entry, or a probe that failed — and tier pod is not
  # served. An infrastructure.hosts name; a control node is the useful one,
  # because a host cockpit is a login shell and a control node's login has a
  # working kubeconfig. Unset means those investigations are refused with the
  # attach line, as before: a cockpit puts a shell on a real machine, so this
  # has no default and is never derived from `role:`. An explicit `--tier` or
  # `--host`, and the terminal `cfassist attach --spawn` path, are unaffected.
  # fallback_host: raspberrypi
  #
  # The console gets its token from `POST /api/cockpit/<id>/open` (admin):
  # that spawns the session if there is none, and mints a *ticket* — an
  # `investigate` token labelled `cockpit-bridge-<id>` that lives 120 seconds
  # and is revoked the moment the bridge verifies it. One handshake per
  # ticket; a reconnect is another open. The session's own token
  # (`cockpit-inv-<id>`) never leaves the host. `POST /api/cockpit/<id>/close`
  # removes the session now and revokes both. Neither endpoint is reachable
  # unless `bridge_enabled` is on and this console's origin is listed above —
  # they refuse first, with the attach line to fall back to.
  #
  # :8083 is guarded at the host level rather than by a NetworkPolicy (the pod
  # is hostNetwork, so netpol is unenforceable). This port needs the same
  # treatment — see DEPLOYMENT.md.

# Skills are not configured here. Every subdirectory of ./skills (relative
# to the working directory, /app in the image) that holds a SKILL.md is loaded
# at startup, and no key selects, disables or relocates them.
```
