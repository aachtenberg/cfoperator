# Slack bridge — talk to CFOperator from Slack

`bridge/` connects to Slack over **Socket Mode** (outbound websocket — the
homelab exposes nothing) and answers mentions/DMs with the CFOperator agent
through a pluggable runtime, `LocalCfopRuntime` by default. Threads keep
conversational history; messages starting with `investigate:` enqueue an
asynchronous investigation instead of a chat. Outbound alert paging stays on
event_runtime webhooks — the bridge owns conversations only.

The websocket uses slack_sdk's aiohttp client on purpose. The default built-in
client can end up reconnecting every 5 seconds for ever after one dropped
connection, with the pod still Ready (CFOP-872).

## Slack app setup (one-time, ~15 min)

1. https://api.slack.com/apps → **Create New App** → From scratch, pick the
   workspace.
2. **Socket Mode** → enable → create an app-level token with
   `connections:write` scope → this is `SLACK_APP_TOKEN` (`xapp-...`).
3. **OAuth & Permissions** → Bot Token Scopes: `app_mentions:read`,
   `chat:write`, `im:history`, `reactions:write` → **Install to Workspace**
   → this is `SLACK_BOT_TOKEN` (`xoxb-...`).
4. **Event Subscriptions** → enable → Subscribe to bot events:
   `app_mention`, `message.im`.
5. Invite the bot to the channels you want (`/invite @cfoperator`), or DM it.

## Configuration

| Env var | Default | Notes |
|---------|---------|-------|
| `SLACK_BOT_TOKEN` | — | required, `xoxb-...` |
| `SLACK_APP_TOKEN` | — | required, `xapp-...` (Socket Mode) |
| `CFOP_AGENT_URL` | `http://127.0.0.1:8083` | agent base URL |
| `CFOP_API_TOKEN` | — | required for the local runtime against an authenticated agent: the bridge's own console API token (`/admin?tab=tokens`, `investigate` scope), sent as `Authorization: Bearer`. Without it every mention answers 401 |
| `CFOP_BRIDGE_RUNTIME` | `local` | `local` (agent chat API) or `anthropic` (Claude over MCP tools) |
| `CFOP_BRIDGE_CHAT_TIMEOUT` | `300` | per-turn agent deadline (s, local runtime) |
| `CFOP_BRIDGE_MAX_HISTORY_TURNS` | `10` | thread history cap |
| `CFOP_BRIDGE_ESCALATION_MODEL` | `claude-opus-5` | model for the `claude:` per-message prefix (local runtime) |
| `CFOP_BRIDGE_LOG_LEVEL` | `INFO` | logs go to stderr |
| `CFOP_BRIDGE_HEALTH_PORT` | `8094` | port for `/readyz`, see [Readiness](#readiness) |

### anthropic runtime (phase 3)

Claude answers Slack turns by driving cfoperator-mcp's tools directly — an
agentic tool loop entirely inside the bridge pod, with only the Anthropic API
call leaving the cluster. Same Slack app, one env flip.

| Env var | Default | Notes |
|---------|---------|-------|
| `ANTHROPIC_API_KEY` | — | required (already in `cfoperator-secrets`) |
| `CFOP_MCP_TOKEN` | — | required; bearer for cfoperator-mcp (from the `cfoperator-mcp` Secret) |
| `CFOP_MCP_URL` | `http://cfoperator-mcp.apps.svc.cluster.local:8090/mcp` | |
| `CFOP_BRIDGE_ANTHROPIC_MODEL` | `claude-opus-5` | adaptive thinking on; refusal fallbacks enabled on opus-5/fable |
| `CFOP_BRIDGE_MAX_TOOL_ITERATIONS` | `15` | cap on the tool loop per turn |

Trade-off vs `local`: Claude-quality reasoning and tool orchestration with
per-token API cost; `local` stays free on the in-cluster model. `investigate:`
prefix is a `local`-runtime feature — under `anthropic`, Claude decides itself
when to call `start_investigation`.

Run locally: `SLACK_BOT_TOKEN=... SLACK_APP_TOKEN=... CFOP_AGENT_URL=... CFOP_API_TOKEN=... python -m bridge`

## Deployment (live since 2026-07-29)

Deployed as `cfoperator-bridge` in `apps` (cfoperator-deploy repo): same
image as the agent, `Recreate` strategy (two connected bridges would
double-answer every mention), amd64-pinned, no Service (Socket Mode is
outbound-only). The local runtime's `CFOP_API_TOKEN` is the bridge's own
console token, so revoking it silences the bridge alone. The anthropic-runtime
creds (`ANTHROPIC_API_KEY`, `CFOP_MCP_TOKEN`) are already wired from existing
Secrets, so switching runtimes is a one-line change of `CFOP_BRIDGE_RUNTIME`
in the manifest.
Reference shape:

```bash
kubectl -n apps create secret generic cfoperator-bridge \
  --from-literal=bot_token="xoxb-..." \
  --from-literal=app_token="xapp-..."
```

```yaml
containers:
  - name: cfoperator-bridge
    image: <agent image>          # needs the amd64 nodeSelector like -mcp
    command: ["python", "-m", "bridge"]
    env:
      - name: CFOP_AGENT_URL
        value: http://cfoperator.apps.svc.cluster.local:8083
      - name: CFOP_API_TOKEN
        valueFrom: { secretKeyRef: { name: cfoperator-secrets, key: CFOP_API_TOKEN_BRIDGE } }
      - name: SLACK_BOT_TOKEN
        valueFrom: { secretKeyRef: { name: cfoperator-bridge, key: bot_token } }
      - name: SLACK_APP_TOKEN
        valueFrom: { secretKeyRef: { name: cfoperator-bridge, key: app_token } }
```

No Service needed — Socket Mode is outbound-only.

### Readiness

`GET /readyz` answers 200 when the same Slack session has been up for at least
27 seconds and still answers pings. Otherwise it answers 503 with the reason.
It asks for a session that lasts because a bridge that connects and drops every
few seconds is connected at any given moment and still hears nothing (CFOP-872).

```yaml
readinessProbe:
  httpGet: { path: /readyz, port: 8094 }
  periodSeconds: 30
  timeoutSeconds: 5
  failureThreshold: 6   # about 3 minutes; an ordinary reconnect costs one check
```

**A pod that is Running but not Ready has lost Slack.** Nothing routes to the
bridge, so that changes nothing by itself; it is there for the alert. To see
why: `kubectl -n apps describe pod <pod>` shows the last reason, and the log
shows what the Slack client is doing.

Do not make it a liveness probe. The bridge needs Slack to start, so restarting
it whenever the internet is down would put it in a crash loop.

## Usage

**Where it listens:**

- DM the bot directly, or `@cfoperator <message>` in any channel it's been
  invited to (`/invite @cfoperator`).
- Reply **in the thread** to follow up — conversation history lives per
  thread (capped at `CFOP_BRIDGE_MAX_HISTORY_TURNS`). A fresh top-level
  message starts a fresh context.
- The 👀 reaction means it's working. Local-model answers take ~30–60s;
  `claude:` turns and hard tool-heavy questions can take a couple of
  minutes.

**Message syntax** (prefixes are case-insensitive; everything else is plain
English — there is no other command syntax):

| You type | What happens |
|---|---|
| `@cfoperator how is raspberrypi5?` | Normal chat — local model (free), full agent tool loop over metrics/logs/k8s/SSH |
| `@cfoperator claude: is that cm5 diagnosis real?` | This ONE turn runs on Anthropic (`CFOP_BRIDGE_ESCALATION_MODEL`, default `claude-opus-5`) with thread history carried over — the in-Slack second opinion for suspect local-model conclusions. `opus:` is an alias. Reply tagged 🧠 + model name. Costs API tokens per use. |
| `@cfoperator investigate: promtail crashlooping on pi3` | Enqueues a full asynchronous investigation (idempotent per thread+text — retries won't double-enqueue); results land in the investigations console |

Example session for a suspect diagnosis:

```
@cfoperator what did investigation 2006 conclude about cm5?
   ↳ (in thread) claude: does that conclusion hold up given the known NIC-hang bug?
```

The same per-call model selection is exposed to every MCP host via
`ask_sre`'s optional `backend` (`auto|ollama|groq|anthropic|xai|gemini|deepseek|openrouter`) and
`model` params — see [mcp-server.md](mcp-server.md).

## Design notes

- Runtimes are pluggable behind `AgentRuntime` (`bridge/runtimes/base.py`):
  the Anthropic runtime arrived in phase 3 without touching `slack_app.py`. A
  Cursor runtime was deferred; the reasons are under "Not built" in
  [mcp-server.md](mcp-server.md#not-built).
- Events are acked immediately and processed on worker threads; Slack
  event_id redeliveries are deduped (LRU).
- Replies are chunked under Slack's 4k message limit on line boundaries.
