#!/usr/bin/env python3
"""
Web Server for CFOperator
==========================

Serves the chat UI and provides HTTP APIs for:
- Chat with agent (infrastructure Q&A)
- Pending questions (bidirectional Q&A during investigations)
- System status

Runs in separate thread alongside OODA loop.
"""

import json
import logging
import os
import queue
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional
from flask import Flask, request, jsonify, redirect, send_from_directory
import time
import requests

from cfshared import repos as shared_repos
from cfshared import tracing
from cfshared.version import build_version
from web_auth import (
    ROLE_ADMIN, current_token, install_auth, require_console_admin, require_role,
    require_token_scope)
from auth.bootstrap import auth_db_enabled, init_auth_store, retry_auth_store
from auth.models import (
    EVENT_COCKPIT_BRIDGE, EVENT_COCKPIT_SESSION, EVENT_LLM_KEY, EVENT_LLM_SCOPE, EVENT_MCP_CONNECTOR,
    EVENT_REMEDIATION_ALLOWLIST, EVENT_TOKEN_CREATED, EVENT_TOKEN_REVOKED, ROLE_MEMBER)
# The cockpit spawn mints a session token server-side, and it must resolve the
# caller exactly as POST /api/auth/tokens does — same role ceiling, same audit
# actor. Importing those helpers is deliberate: a second copy of "who is
# calling" is how the two answers start disagreeing.
from auth.routes import _actor, _caller_user_id, _effective_role, build_auth_blueprint
from auth.store import AuthError
from cockpit.spawn import (
    TIER_POD, CockpitSpawnError, CockpitSpawner, build_cockpit_config, clamp_ttl)
# Tiers 2/3 of the same ladder: most of this fleet is not in the cluster, and
# the cockpit contract has to hold on a bare Pi exactly as it does in a pod.
from cockpit.ladder import (
    TIER_AUTO, HostCockpitSpawner, build_ladder_config, choose_tier, resolve_target_host)
# The handoff line the console drawer offers for copying (CFOP-73). Imported
# rather than restated: notifications.py is the one definition of that command,
# and test_cockpit_attach_contract.py already pins it against the verb the Go
# binary registers. A template literal in investigations.html would be a third
# copy of it that nothing checks — and the failure mode of drift is an operator
# pasting a command that no longer exists, mid-incident.
from event_runtime.notifications import ATTACH_COMMAND
from event_runtime.client import EventRuntimeClient, UNAUTHORIZED as RUNTIME_UNAUTHORIZED, UNREACHABLE as RUNTIME_UNREACHABLE

logger = logging.getLogger("cfoperator.web")


def _positive_int(value: Any) -> int:
    """Coerce a client-supplied count. Junk and negatives read as 0 rather than
    raising: a session record is worth keeping even when one of its numbers is
    nonsense, and the summary is the part that matters."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


#: How long a browser has to present its bridge ticket (CFOP-59). The ticket is
#: minted by ``/api/cockpit/<id>/open``, sent once in the bridge's auth frame,
#: and revoked the moment it verifies — so this is the lifetime of a handshake,
#: not of a session. Generous enough for a slow LAN, short enough that a
#: credential which leaked from a page is dead before anyone could use it.
BRIDGE_TICKET_TTL_SECONDS = 120

#: Token labels the cockpit mints. The session token lives on the host and dies
#: with the session; the ticket exists to get a browser through one handshake.
COCKPIT_SESSION_TOKEN_LABEL = "cockpit-inv-{investigation_id}"
COCKPIT_BRIDGE_TICKET_LABEL = "cockpit-bridge-{investigation_id}"
#: A ticket label is exactly this and nothing else. Matched strictly so a
#: token an admin happened to label "cockpit-bridge-note" is not silently
#: spent on its first bridge use, and so the prefix cannot be widened by a
#: later label sharing it.
_BRIDGE_TICKET_LABEL_RE = re.compile(r"cockpit-bridge-\d+\Z")


def json_object() -> Dict[str, Any]:
    """Request body as a dict, for the operator-console POSTs.

    ``request.get_json`` happily decodes a bare list/string/number, so the
    ``(get_json(silent=True) or {}).get(...)`` idiom raised AttributeError
    (a 500) on ``POST [1,2]``. Anything that isn't a JSON object reads as an
    empty body, so the endpoint's own field validation decides the status.
    The ``/v1/*`` machine endpoints stay stricter — they 400 on a non-object.
    """
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _openai_compat_providers() -> dict:
    """The agent's OpenAI-compatible provider registry (groq, xai, gemini, …).

    Imported lazily: agent/agent.py imports this module, so a top-level import
    would be circular. At request time the agent package is already loaded
    (the process is ``python -m agent``), so this is a sys.modules hit, not a
    second execution of the module. The switcher's model listing and backend
    allowlist are driven from this registry rather than a hand-copied tuple
    because the tuple is how gemini fell out — registered on the agent, named
    in Helm, compose and .env.example, and unreachable from Admin → LLM
    (CFOP-104).
    """
    from agent import OPENAI_COMPAT_PROVIDERS
    return OPENAI_COMPAT_PROVIDERS


def _llm_keys():
    """The agent's key lookup (agent/llm_keys.py, CFOP-111) — lazy, same reason
    as above. The console asks it, with the operator's knowledge base, whether
    a provider has a key, so a key set here is the key the agent chats with."""
    from agent import llm_keys
    return llm_keys


def _normalize_model_id(backend: str, model: str) -> str:
    """The agent's normalize_model_id — lazy import, same reason as above.

    Google lists ``models/gemini-*``; the switcher used to persist that
    verbatim and the chip then showed a different id than the judge floor
    and the docs (CFOP-112). Applied on list, on persist and on read, so a
    selection stored before this keeps resolving.
    """
    from agent import normalize_model_id
    return normalize_model_id(backend, model)


# Console-only blurbs for /api/providers; a registry entry without one is
# described by its label.
_PROVIDER_DESCRIPTIONS = {
    'groq': 'Fast cloud inference',
    'xai': 'Grok models',
    'gemini': 'Gemini models',
    'deepseek': 'DeepSeek models',
    'openrouter': 'Many vendors behind one key',
}

# A tool result stored in the transcript. The live event is already cut at
# 500 characters by the agent; this is the ceiling for anything longer.
_CHAT_RESULT_LIMIT = 2000
# Argument values stored with a tool_call. Long enough that a SQL statement
# survives whole; short of letting one call fill the JSONB row.
_CHAT_ARG_LIMIT = 8000
# How long a finished turn's events stay readable after its worker has
# finished. Long enough for every page showing the turn to collect its last
# events; the transcript is the record after that.
_CHAT_TURN_KEEP_S = 300


def chat_session_id(raw: Any) -> Optional[int]:
    """The persisted chat session a turn should be written into, or None.

    Missing, blank, and non-numeric values mean "do not persist" — the chat
    still runs. Bool is rejected because ``int(True)`` is 1.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        session_id = int(raw)
    except (TypeError, ValueError):
        return None
    return session_id if session_id > 0 else None


#: The counts a finished turn may put on its stored message (CFOP-718).
_CHAT_USAGE_KEYS = ('input_tokens', 'output_tokens', 'last_prompt_tokens', 'context_window')


def chat_turn_stats(data: Any) -> Dict[str, Any]:
    """What a ``done`` event says the turn cost, as it is stored with the reply.

    The live view draws its stats line from the event; a reloaded session has
    only the stored message, so the same numbers ride on it. Whole
    non-negative numbers in a sane range and nothing else: this is copied out
    of a payload into a JSONB row, and a turn that reported no usage stores
    no usage rather than zeros.
    """
    if not isinstance(data, dict):
        return {}

    def whole(value: Any, ceiling: int) -> Optional[int]:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value if 0 <= value <= ceiling else None

    out: Dict[str, Any] = {}
    usage = data.get('usage')
    if isinstance(usage, dict):
        clean = {}
        for key in _CHAT_USAGE_KEYS:
            value = whole(usage.get(key), 10 ** 9)
            if value:
                clean[key] = value
        if clean:
            out['usage'] = clean
    duration = data.get('duration_s')
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and 0 <= duration <= 86400:
        out['duration_s'] = round(float(duration), 1)
    tools = whole(data.get('tool_calls'), 10 ** 5)
    if tools is not None:
        out['tool_calls'] = tools
    return out


def persist_chat_event(kb, session_id: Optional[int], evt: Dict[str, Any],
                       chat_id: Optional[str] = None) -> None:
    """Write one streamed chat event into the session transcript (CFOP-125).

    Called from the ``/api/chat`` worker as the event arrives, so a closed
    tab — or a pod that is replaced after this write — still has the row.
    The browser used to be the only writer, and it only wrote the assistant
    text, and only if it was still on the page when ``done`` arrived.

    ``chat_id`` is the turn that produced the event, and every row written
    here carries it (CFOP-889). A page that opens while the turn is still
    running draws the turn from its events, so it has to be able to tell
    this turn's rows from the rest of the transcript and leave them out.

    A missing session, or a failed write, leaves the live turn alone.
    """
    if not session_id or kb is None:
        return
    kind = (evt or {}).get('event')
    data = (evt or {}).get('data') or {}
    if not isinstance(data, dict):
        data = {}

    def row(**fields: Any) -> Dict[str, Any]:
        if chat_id:
            fields['chat_id'] = chat_id
        return fields

    try:
        if kind == 'tool_call':
            tool = str(data.get('tool') or '')
            args = data.get('args')
            if not isinstance(args, (dict, list, str)):
                args = {} if args is None else str(args)
            # Same redaction as the INFO line. A length clip alone would
            # store a token the log replaced with ***.
            from cfshared.tool_args import redact_tool_args
            args = redact_tool_args(args, limit=_CHAT_ARG_LIMIT)
            try:
                rendered = json.dumps(args, default=str, ensure_ascii=False)
            except Exception:
                rendered = str(args)
            text = f"{tool} {rendered}" if rendered and rendered not in ('{}', '') else tool
            kb.append_chat_message(session_id, 'tool_call', text,
                                    extra=row(tool=tool, args=args))
        elif kind == 'tool_result':
            tool = str(data.get('tool') or '')
            result = data.get('result')
            text = result if isinstance(result, str) else json.dumps(result, default=str, ensure_ascii=False)
            text = text[:_CHAT_RESULT_LIMIT]
            kb.append_chat_message(session_id, 'tool_result', text,
                                    extra=row(tool=tool, result=text))
        elif kind == 'done':
            if data.get('stopped'):
                # Not an assistant turn. Reload must not hand "Stopped."
                # back to the model as something it said.
                kb.append_chat_message(session_id, 'assistant', 'Stopped.',
                                        extra=row(stopped=True))
                return
            response = data.get('response') or ''
            if not isinstance(response, str):
                response = str(response)
            if response:
                kb.append_chat_message(
                    session_id, 'assistant', response,
                    backend=str(data.get('backend') or ''),
                    model=str(data.get('model') or ''),
                    extra=row(**chat_turn_stats(data)) or None,
                )
        elif kind == 'error':
            err = data.get('error') or ''
            if not isinstance(err, str):
                err = str(err)
            if err:
                kb.append_chat_message(session_id, 'error', err, extra=row() or None)
        elif kind == 'confirm':
            # CFOP-442: the question an admin was asked, as a tool row, so a
            # reloaded transcript shows what was put in front of them.
            args = {'host': str(data.get('host') or ''), 'command': str(data.get('command') or ''),
                    'reason': str(data.get('reason') or '')}
            kb.append_chat_message(session_id, 'tool_call',
                                   f"confirm {json.dumps(args, ensure_ascii=False)}",
                                   extra=row(tool='confirm', args=args))
        elif kind == 'confirm_result':
            decision = str(data.get('decision') or '')
            by = str(data.get('by') or '')
            text = f"{decision} by {by}" if by else decision
            kb.append_chat_message(session_id, 'tool_result', text,
                                   extra=row(tool='confirm', result=text))
    except Exception as e:
        logger.warning("Could not persist chat %s event: %s", kind, e)


def _trace_step(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One ``investigation_events`` row as a step of the Explain timeline
    (CFOP-324); None for a row the trace did not write (a cockpit session)."""
    etype = event.get('event_type')
    at = event.get('event_at')
    if etype == 'tool_call':
        out = event.get('tool_output') if isinstance(event.get('tool_output'), dict) else {}
        status = out.get('status') or ('success' if event.get('success', True) else 'error')
        return {
            'kind': 'tool', 'at': at,
            'tool': event.get('tool_name') or '',
            'args': event.get('tool_input'),
            'result': event.get('reasoning_text') or '',
            'length': out.get('length'),
            'cached': bool(out.get('cached')),
            'status': status,
            'duration_ms': event.get('duration_ms'),
        }
    if etype == 'reasoning':
        return {
            'kind': event.get('action_type') or 'note', 'at': at,
            'text': event.get('reasoning_text') or '',
            'model': event.get('action_target'),
        }
    return None


def _trace_absence(started_at: Optional[str], retention_days: int) -> str:
    """Why an investigation has no trace: ``pruned`` when it started before
    the retention window, else ``not_recorded``."""
    if retention_days and retention_days > 0 and started_at:
        try:
            started = datetime.fromisoformat(str(started_at).replace('Z', '+00:00'))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - started > timedelta(days=retention_days):
                return 'pruned'
        except ValueError:
            pass
    return 'not_recorded'


class WebServer:
    """
    Web server for CFOperator UI and APIs.

    Provides:
    - Static file serving (UI)
    - HTTP APIs for chat and Q&A (the page polls; Waitress is WSGI and
      cannot upgrade a connection, so there is no socket)
    """

    def __init__(self, operator, host: str = "0.0.0.0", port: int = 8083):
        self.operator = operator
        self.host = host
        self.port = port

        # Flask app
        self.app = Flask(__name__, static_folder='ui', static_url_path='')

        # Chat sessions for polling-based streaming
        # {chat_id: {'events': [...], 'done': bool, 'created': time}}
        self._chat_sessions = {}
        self._sessions_lock = threading.Lock()

        # Setup routes
        self._setup_routes()

        # Console auth. Installed AFTER _setup_routes so the before_request gate
        # covers every route registered above — :8083 is bound to the node's LAN
        # interface (hostNetwork), and /api/remediations/<id>/approve hands work
        # straight to the executor, so none of it can be left open. Browsers get
        # a session cookie, services send Authorization: Bearer <token>.
        # See web_auth.py for the exempt list and the fail-closed behaviour.
        #
        # The store backs logins and API tokens with the database. It is None
        # when no auth database is reachable, which drops the console back to
        # the legacy single-user environment credentials rather than taking it
        # offline — see auth/bootstrap.py.
        #
        # None is not final (CFOP-881). The agent starts without its database,
        # so a console that came up first keeps trying and takes the store when
        # the database answers; the one attempt this used to make left the
        # console answering 503 until the pod was restarted by hand.
        self.auth_store = init_auth_store()
        store_pending = self.auth_store is None and auth_db_enabled()
        if self.auth_store is not None or store_pending:
            # Registered before install_auth so the gate covers these routes
            # too — user and token management must sit behind the same
            # authentication as everything else, not in front of it.
            #
            # Registered now even with no store yet, because Flask takes no
            # blueprint after the first request; the routes read the store per
            # request and answer 503 until there is one.
            self.app.register_blueprint(build_auth_blueprint(lambda: self.auth_store))
        self.auth = install_auth(self.app, ui_dir='ui', store=self.auth_store,
                                 store_pending=store_pending)
        if store_pending:
            # Last, so everything _attach_auth_store touches already exists:
            # the database can answer on the first retry.
            retry_auth_store(self._attach_auth_store)

        logger.info(f"Web server initialized on {host}:{port}")

    def _setup_routes(self):
        """Setup Flask routes.

        Role policy
        -----------
        install_auth() establishes *that* a caller is known; @require_role(
        ROLE_ADMIN) below establishes *what* they may do. Admin is required for
        anything that changes how the system behaves or what it will act on:
        the remediation lifecycle (approve/reject/resolve/reclassify, manual
        enqueue, the flags, run-feed), the settings and model/provider
        selection, the linked repo registry (which repos the tools may read
        and the executor may target), config reload, the on-demand deep
        sweep, and pool instance toggles. Members keep everything a person needs to understand the
        system — every GET, chat, Q&A, feedback and KB search — because the
        point of the member role is to let people read the console without
        being able to point the executor at production.

        The /v1/* endpoints are deliberately NOT decorated. They are machine
        callbacks (executor Jobs, the deep-investigation worker, event_runtime)
        that authenticate with the X-CFOP-Token completion secret via their own
        verify_completion_auth() call — that secret belongs to no user and
        carries no role, so a role check here would 403 every callback and
        strand remediations mid-flight. Keep in sync with
        _COMPLETION_TOKEN_PATHS in web_auth.py.
        """

        # Static UI
        #
        # The console opens on Inbox (CFOP-710): what is waiting on a person
        # is the first thing to see, and the chat is one click away on every
        # page. "/" used to BE the chat, and /?investigation=<id> and
        # /?remediation=<id> are how a drawer handed its row to it — links
        # that are in old messages and bookmarks. So "/" redirects: a
        # hand-off goes to the chat with the row it named, anything else to
        # Inbox. Only the two keys the chat reads are carried, digits only,
        # so nothing a caller put in the query string reaches the Location
        # header as written. Login's default `next` is "/", so signing in
        # lands on Inbox with no change there.
        @self.app.route('/')
        def index():
            handoff = [(k, request.args.get(k, '')) for k in ('investigation', 'remediation')]
            handoff = [(k, v) for k, v in handoff if v.isascii() and v.isdigit()]
            if handoff:
                return redirect('/console?' + '&'.join(f'{k}={v}' for k, v in handoff), code=302)
            return redirect('/inbox', code=302)

        # The chat. Its own path since CFOP-710; the page is still
        # ui/index.html.
        @self.app.route('/console')
        def console_page():
            return send_from_directory('ui', 'index.html')

        # The shared console header (nav, active-page state, identity, logout).
        # Authenticated like the pages that load it — an anonymous browser is
        # redirected to /login and never asks for this. login.html does not
        # use it, so there is no bootstrap ordering problem.
        @self.app.route('/nav.js')
        def nav_js():
            return send_from_directory('ui', 'nav.js', mimetype='application/javascript')

        # The shared page helpers — esc/badge/toast/trapFocus (CFOP-95). The
        # static folder would serve it anyway; the explicit route is so it
        # is served, authenticated and typed, exactly like nav.js, and so
        # test_console_common.py can pin that.
        @self.app.route('/common.js')
        def common_js():
            return send_from_directory('ui', 'common.js', mimetype='application/javascript')

        # The console's one stylesheet (CFOP-696): tokens, the rail, the
        # shared kit. Same posture as the two scripts above — served by an
        # explicit route, typed, and behind the login like the pages that
        # link it. login.html does not use it.
        @self.app.route('/console.css')
        def console_css():
            return send_from_directory('ui', 'console.css', mimetype='text/css')

        # Inbox (CFOP-696): everything waiting on a human, on one page. It
        # reads the same APIs the list pages do and has none of its own. It is
        # where "/" lands (CFOP-710, above) and keeps its own path.
        @self.app.route('/inbox')
        def inbox_page():
            return send_from_directory('ui', 'inbox.html')

        # Health check. `version` is the baked build version (CFOP-92) — the
        # image tag for a CI build, "dev" from source — and it is what the
        # console status bar and cfassist's banner show, so it is the answer
        # to "what is actually running", not a number someone remembered to
        # bump.
        @self.app.route('/api/health')
        def health():
            return jsonify({
                'status': 'ok',
                'version': build_version(),
                'current_investigation': self.operator.current_investigation is not None,
                'uptime_seconds': time.time() - self.operator.start_time if hasattr(self.operator, 'start_time') else 0
            })

        # Config reload (hot-reload hosts without restart)
        @self.app.route('/api/config/reload', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def reload_config():
            result = self.operator.reload_config()
            return jsonify({'status': 'ok', **result})

        # Trigger a deep system sweep on demand
        @self.app.route('/api/sweep', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def trigger_sweep():
            """Trigger an immediate deep system sweep (async in background thread)."""
            def _run_sweep():
                try:
                    logger.info("API-triggered deep system sweep starting")
                    self.operator._deep_system_sweep()
                    self.operator.last_sweep = time.time()
                    logger.info("API-triggered deep system sweep completed")
                except Exception as e:
                    logger.error(f"API-triggered sweep failed: {e}", exc_info=True)

            sweep_thread = threading.Thread(target=_run_sweep, daemon=True, name="api-sweep")
            sweep_thread.start()
            return jsonify({
                'status': 'ok',
                'message': 'Deep system sweep triggered',
            })

        # Async investigation entry point — called by event_runtime's HTTP
        # investigate handler (see issue #15 + alert pipeline unification).
        # Accepts an event_runtime Alert dict (severity, summary, details,
        # alert_id), enqueues for the in-process worker, returns 202.
        @self.app.route('/v1/investigate', methods=['POST'])
        def http_investigate():
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({'error': 'JSON object body required'}), 400
            if not payload.get('summary'):
                return jsonify({'error': 'Field summary is required'}), 400
            # The runtime's trace rides the queued alert to the worker, where
            # the investigation root opens (CFOP-317); run_investigation pops it.
            carrier = tracing.carrier_from(request.headers)
            if carrier:
                payload[tracing.TRACE_CARRIER_KEY] = carrier
            try:
                enqueued = self.operator.enqueue_investigation(payload)
            except queue.Full:
                return jsonify({'error': 'investigation queue full'}), 503
            return jsonify({
                'status': 'accepted',
                'alert_id': enqueued.get('alert_id'),
                'queue_depth': enqueued.get('queue_depth'),
            }), 202

        # Deep-investigation report ingest — called (best-effort) by the
        # ephemeral worker Job *before* it posts its completion to the event
        # runtime. Stores the report in the KB with embeddings so future
        # triage retrieves it, and optionally routes a proposed diff through
        # the remediation PR gates. Auth: same X-CFOP-Token shared secret as
        # the completion endpoint.
        #
        # The row is created here, synchronously, and its id returned: the
        # worker stamps it onto the completion, which is the only way the
        # Events page and the Slack attach line learn it (CFOP-216). The rest
        # (embedding, possible GitHub round-trips) runs in a background thread
        # so the answer fits the worker's short ingest timeout.
        #
        # Rows whose storage thread is running in *this* process. The agent is
        # a single replica, so a row that is in_progress but not in this set
        # was abandoned by a restart between its INSERT and its report; a
        # retry claims it and resumes storage instead of returning a row that
        # would stay empty forever (review of #303).
        deep_storing: set = set()
        deep_storing_lock = threading.Lock()
        # Outcomes of a row that holds no stored report.
        _DEEP_RESUMABLE = ('in_progress', 'failed')

        def _positive(value) -> bool:
            # Offline, ResilientKB hands back a negative placeholder that
            # matches no row. Publishing it would print an attach line and an
            # Events link to an investigation that does not exist.
            return isinstance(value, int) and not isinstance(value, bool) and value > 0

        @self.app.route('/v1/deep-investigations', methods=['POST'])
        def deep_investigations():
            from event_runtime.http_actions import COMPLETION_AUTH_HEADER, verify_completion_auth
            auth_error = verify_completion_auth(request.headers.get(COMPLETION_AUTH_HEADER))
            if auth_error:
                return jsonify({'error': auth_error}), 401
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({'error': 'JSON object body required'}), 400
            alert = payload.get('alert')
            result = payload.get('result')
            if not isinstance(alert, dict) or not isinstance(result, dict):
                return jsonify({'error': "Body must contain 'alert' and 'result' objects"}), 400

            # A retry of an attempt that landed but answered too slowly gets
            # that row back:
            #   stored (any report outcome)   -> duplicate, nothing to do
            #   storing here                  -> duplicate, its thread finishes
            #   in_progress, storing nowhere  -> abandoned by a restart; resume
            #   failed, storing nowhere       -> its storage failed; retry it
            # 'failed' on a deep row only ever comes from store_deep_
            # investigation's own marker (a report never lands as failed), so
            # the row holds no report and there is nothing to protect.
            # Lookup, decision and INSERT run under one lock. Every ingest
            # reaches this one process, so that makes find-or-create atomic
            # without a database constraint (deep ingests are a few a day).
            # A hung database holds the lock, but callers stay bounded: the
            # worker gives up after its 10s ingest timeout and posts the
            # completion without an id.
            # The trade-off: a genuinely second report for the same alert
            # within the lookup window is answered with the first row. One
            # deep Job runs per alert (fingerprint dedupe), so that is rare.
            status = 'accepted'
            with deep_storing_lock:
                try:
                    existing = self.operator.existing_deep_investigation(alert)
                except Exception as e:
                    logger.warning(f"Deep-investigation duplicate check failed; treating as new: {e}")
                    existing = None
                ex_id, ex_outcome = existing if isinstance(existing, tuple) and len(existing) == 2 else (None, None)
                if _positive(ex_id):
                    if ex_outcome not in _DEEP_RESUMABLE or ex_id in deep_storing:
                        # Diagnosable if a genuine second report for the alert
                        # is ever folded into the first (see the trade-off above).
                        logger.info(f"Deep ingest for alert {alert.get('alert_id')} answered as a "
                                    f"duplicate of #{ex_id} ({ex_outcome}); not storing it again")
                        return jsonify({'status': 'duplicate', 'investigation_id': ex_id}), 202
                    logger.warning(f"Deep investigation #{ex_id} is {ex_outcome} with no storage "
                                   f"running; resuming it")
                    inv_id, status = ex_id, 'resumed'
                else:
                    try:
                        inv_id = self.operator.begin_deep_investigation(alert)
                    except Exception as e:
                        # Not fatal: storage still gets its chance below, and the
                        # worker posts the completion without an id, as before.
                        logger.warning(f"Deep-investigation row not created up front: {e}")
                        inv_id = None
                if _positive(inv_id):
                    deep_storing.add(inv_id)

            def _store():
                own = inv_id
                try:
                    if own is None:
                        # The up-front INSERT failed. Retry it here, claimed
                        # under the lock like the route's own, so a retried
                        # ingest sees this storage as running rather than
                        # adopting the row as abandoned (review of #303).
                        with deep_storing_lock:
                            own = self.operator.begin_deep_investigation(alert)
                            if _positive(own):
                                deep_storing.add(own)
                    self.operator.store_deep_investigation(alert, result, inv_id=own)
                except Exception as e:
                    logger.error(f"Deep-investigation ingest failed: {e}", exc_info=True)
                finally:
                    # Only after store returns: by then the row has an outcome,
                    # so a later lookup no longer finds it in_progress.
                    with deep_storing_lock:
                        deep_storing.discard(own)

            threading.Thread(target=_store, daemon=True, name="deep-ingest").start()
            body = {'status': status}
            if _positive(inv_id):
                body['investigation_id'] = inv_id
            return jsonify(body), 202

        # Remediation executor completion. The executor Job posts here to drive
        # its RemediationQueue row's state machine (pr-open / needs-human /
        # failed). Same shared-secret auth as the deep-investigation callback.
        @self.app.route('/v1/remediations/<int:remediation_id>/complete', methods=['POST'])
        def remediation_complete(remediation_id):
            from event_runtime.http_actions import COMPLETION_AUTH_HEADER, verify_completion_auth
            auth_error = verify_completion_auth(request.headers.get(COMPLETION_AUTH_HEADER))
            if auth_error:
                return jsonify({'error': auth_error}), 401
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({'error': 'JSON object body required'}), 400
            status = payload.get('status')
            if not isinstance(status, str) or not status:
                return jsonify({'error': "'status' is required"}), 400
            try:
                ok = self.operator.kb.update_remediation_status(
                    remediation_id=remediation_id,
                    status=status,
                    pr_url=payload.get('pr_url'),
                    result=payload.get('result'),
                    last_error=payload.get('detail'),
                )
            except Exception as e:
                logger.error(f"Remediation completion failed: {e}", exc_info=True)
                return jsonify({'error': str(e)}), 500
            if not ok:
                return jsonify({'error': 'remediation not found'}), 404
            return jsonify({'status': 'recorded', 'id': remediation_id}), 200

        # On-demand: enqueue remediations from recent sweep findings (the data
        # behind the morning summary). Same shared-secret auth. Lets an operator
        # backfill the queue without waiting for the 7-9am summary run.
        @self.app.route('/v1/remediations/feed-sweeps', methods=['POST'])
        def feed_sweeps():
            from event_runtime.http_actions import COMPLETION_AUTH_HEADER, verify_completion_auth
            auth_error = verify_completion_auth(request.headers.get(COMPLETION_AUTH_HEADER))
            if auth_error:
                return jsonify({'error': auth_error}), 401
            try:
                n = self.operator.feed_remediations_from_recent_sweeps()
            except Exception as e:
                logger.error(f"feed-sweeps failed: {e}", exc_info=True)
                return jsonify({'error': str(e)}), 500
            return jsonify({'status': 'ok', 'enqueued': n}), 200

        # On-demand: regenerate the morning summary (LLM + live checks), which
        # feeds the queue from its structured recommendations. Async — the
        # summary is slow — and does NOT send a notification (that path is only
        # the scheduled 7-9am run). Lets an operator surface today's recs now.
        @self.app.route('/v1/remediations/feed-summary', methods=['POST'])
        def feed_summary():
            from event_runtime.http_actions import COMPLETION_AUTH_HEADER, verify_completion_auth
            auth_error = verify_completion_auth(request.headers.get(COMPLETION_AUTH_HEADER))
            if auth_error:
                return jsonify({'error': auth_error}), 401

            def _run():
                try:
                    self.operator._generate_morning_summary()
                except Exception as e:
                    logger.error(f"feed-summary run failed: {e}", exc_info=True)

            threading.Thread(target=_run, daemon=True, name="feed-summary").start()
            return jsonify({'status': 'accepted'}), 202

        # Synchronous triage classifier. Called by event_runtime's
        # HTTPTriageDecisionEngine before it decides whether to route an
        # alert to /v1/investigate. Returns {action, reason, confidence}
        # in <2s (fallback chain handles slow primary providers). On any
        # internal failure run_triage() returns action="investigate" so
        # callers never need to handle a non-200 path differently.
        @self.app.route('/v1/triage', methods=['POST'])
        def http_triage():
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({'error': 'JSON object body required'}), 400
            if not payload.get('summary'):
                return jsonify({'error': 'Field summary is required'}), 400
            carrier = tracing.carrier_from(request.headers)
            if carrier:
                payload[tracing.TRACE_CARRIER_KEY] = carrier
            decision = self.operator.run_triage(payload)
            return jsonify(decision), 200

        # Prometheus metrics endpoint
        @self.app.route('/metrics')
        def metrics():
            """Expose Prometheus metrics for Grafana dashboard."""
            from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
            return generate_latest(), 200, {'Content-Type': CONTENT_TYPE_LATEST}

        # Available providers endpoint
        @self.app.route('/api/providers')
        def list_providers():
            """List available LLM providers based on configuration."""
            providers = [
                {'id': 'auto', 'name': 'Auto', 'description': 'Automatic fallback', 'available': True}
            ]

            # Check Ollama
            ollama_url = self.operator.config.get('llm', {}).get('primary', {}).get('url', '')
            providers.append({
                'id': 'ollama',
                'name': 'Ollama',
                'description': 'Local inference',
                'available': bool(ollama_url)
            })

            # OpenAI-compat providers (groq, xai, gemini, …) come from the
            # agent's registry — label and key from the same entry the agent
            # chats through, so availability cannot drift off the env var
            # the agent actually reads.
            keys = _llm_keys()
            for backend, cfg in _openai_compat_providers().items():
                providers.append({
                    'id': backend,
                    'name': cfg['label'],
                    'description': _PROVIDER_DESCRIPTIONS.get(backend, f"{cfg['label']} models"),
                    # Console-set or env, the same answer the agent gets (CFOP-111).
                    'available': bool(keys.api_key(self.operator.kb, backend))
                })

            # Check Anthropic
            providers.append({
                'id': 'anthropic',
                'name': 'Anthropic',
                'description': 'Claude models',
                'available': bool(keys.api_key(self.operator.kb, 'anthropic'))
            })

            return jsonify({'providers': providers})

        @self.app.route('/api/models/<backend>')
        def list_models(backend):
            """List available models for a given backend."""
            try:
                if backend == 'ollama':
                    # Use OLLAMA_DIRECT_URL for model listing if set, otherwise fall back to primary URL
                    # This allows llm-gateway for inference but direct Ollama for model listing
                    ollama_url = os.getenv('OLLAMA_DIRECT_URL', '')
                    if not ollama_url:
                        ollama_url = self.operator.config.get('llm', {}).get('primary', {}).get('url', '')
                    if not ollama_url:
                        return jsonify({'error': 'No Ollama URL configured', 'models': []}), 500
                    resp = requests.get(f"{ollama_url.rstrip('/')}/api/tags", timeout=5)
                    resp.raise_for_status()
                    data = resp.json()
                    models = [m['name'] for m in data.get('models', [])]
                    selected = self.operator.kb.get_setting('ollama_selected_model', '')
                    return jsonify({'models': models, 'selected': selected})

                elif backend in _openai_compat_providers():
                    # groq, xai, gemini, …: one branch for every OpenAI-compat
                    # provider the agent registers, listing from the same
                    # base_url the agent chats through. Groq marks retired
                    # models active=false; the others omit the field. A
                    # models_require_tools row lists only ids that can run
                    # the tool loop (OpenRouter: ~70 of ~470 cannot).
                    cfg = _openai_compat_providers()[backend]
                    api_key = _llm_keys().api_key(self.operator.kb, backend)
                    if not api_key:
                        return jsonify({'error': f"{cfg['key_env']} not set (env, or Admin → LLM)", 'models': []}), 500
                    resp = requests.get(
                        f"{cfg['base_url'].rstrip('/')}/models",
                        headers={'Authorization': f'Bearer {api_key}'},
                        timeout=5
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    need_tools = cfg.get('models_require_tools', False)
                    models = sorted({_normalize_model_id(backend, m['id'])
                                     for m in data.get('data', []) if m.get('active', True)
                                     and (not need_tools
                                          or 'tools' in (m.get('supported_parameters') or []))})
                    selected = _normalize_model_id(
                        backend, self.operator.kb.get_setting(f'{backend}_selected_model', ''))
                    return jsonify({'models': models, 'selected': selected})

                elif backend == 'anthropic':
                    api_key = _llm_keys().api_key(self.operator.kb, 'anthropic')
                    if not api_key:
                        return jsonify({'error': 'ANTHROPIC_API_KEY not set (env, or Admin → LLM)', 'models': []}), 500
                    resp = requests.get(
                        'https://api.anthropic.com/v1/models',
                        headers={
                            'x-api-key': api_key,
                            'anthropic-version': '2023-06-01'
                        },
                        timeout=5
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    models = [m['id'] for m in data.get('data', [])]
                    selected = self.operator.kb.get_setting('anthropic_selected_model', '')
                    return jsonify({'models': models, 'selected': selected})

                else:
                    return jsonify({'error': f'Unknown backend: {backend}', 'models': []}), 400

            except Exception as e:
                logger.error(f"Error fetching {backend} models: {e}")
                return jsonify({'error': str(e), 'models': []}), 500

        @self.app.route('/api/models/<backend>/select', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def select_model(backend):
            """Persist the user's model selection for a backend AND set as default provider."""
            data = request.json or {}
            model_name = _normalize_model_id(backend, data.get('model', ''))
            setting_key = f'{backend}_selected_model'
            # "default": false saves the model this backend answers with and
            # leaves the selection where it is (CFOP-737). Admin -> LLM draws
            # the whole chain with a picker on every rung, and without this
            # choosing rung 2's model would make rung 2 the head. Omitted, it
            # is the old behaviour: the backend becomes the selection.
            make_default = data.get('default', True) is not False
            try:
                # Save model selection for this backend
                self.operator.kb.set_setting(setting_key, model_name)
                if make_default:
                    # Also set this backend as the system-wide default provider
                    self.operator.kb.set_setting('selected_backend', backend)
                    logger.info(f"Set default provider to {backend}/{model_name}")
                else:
                    logger.info(f"Set {backend}'s model to {model_name}; the selection is unchanged")
            except Exception as e:
                # Never a 200 for a write that did not happen (CFOP-122).
                logger.warning(f"Could not persist {backend} model selection (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            return jsonify({'success': True, 'backend': backend, 'model': model_name,
                            'default': make_default})

        @self.app.route('/api/settings/provider')
        def get_selected_provider():
            """Get the currently selected LLM provider."""
            backend = self.operator.kb.get_setting('selected_backend', 'auto')
            model = ''
            if backend and backend != 'auto':
                model = _normalize_model_id(
                    backend, self.operator.kb.get_setting(f'{backend}_selected_model', ''))
            return jsonify({'backend': backend, 'model': model})

        @self.app.route('/api/settings/provider', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def set_selected_provider():
            """Set the default LLM provider (without changing model)."""
            data = request.json
            backend = data.get('backend', 'auto')
            if backend not in ('auto', 'ollama', 'anthropic', *_openai_compat_providers()):
                return jsonify({'error': f'Invalid backend: {backend}'}), 400
            try:
                self.operator.kb.set_setting('selected_backend', backend if backend != 'auto' else '')
                logger.info(f"Set default provider to: {backend}")
            except Exception as e:
                logger.warning(f"Could not persist provider selection: {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            return jsonify({'success': True, 'backend': backend})

        # Settings API
        @self.app.route('/api/settings/max_tool_iterations')
        def get_max_tool_iterations():
            """Get current max tool iterations setting."""
            val = self.operator._get_max_tool_iterations()
            return jsonify({'max_tool_iterations': val})

        @self.app.route('/api/settings/max_tool_iterations', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def set_max_tool_iterations():
            """Persist max tool iterations setting."""
            data = request.json
            val = max(1, min(50, int(data.get('max_tool_iterations', 10))))
            try:
                self.operator.kb.set_setting('max_tool_iterations', str(val))
            except Exception as e:
                logger.warning(f"Could not persist max_tool_iterations (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            return jsonify({'success': True, 'max_tool_iterations': val})

        # Dedicated triage model (CFOP-58). DB setting overrides the
        # llm.triage_model config key so the model can be switched or
        # disabled live — a config-only change needs a deploy commit AND a
        # manual rollout restart. Resolution semantics live in
        # CFOperator._triage_model: empty DB value = unset (use config),
        # the literal 'off' disables despite config.
        @self.app.route('/api/settings/triage_model')
        def get_triage_model():
            db_val = ''
            try:
                db_val = self.operator.kb.get_setting('triage_model', '') or ''
            except Exception as e:
                logger.warning(f"Could not read triage_model setting: {e}")
            cfg = self.operator.config.get('llm', {}) if isinstance(self.operator.config, dict) else {}
            return jsonify({
                'effective': self.operator._triage_model(),
                'db': db_val,
                'config': str(cfg.get('triage_model') or ''),
            })

        @self.app.route('/api/settings/triage_model', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def set_triage_model():
            data = request.json or {}
            model = str(data.get('model') or '').strip()
            if len(model) > 200:
                return jsonify({'error': 'model tag too long'}), 400
            try:
                self.operator.kb.set_setting('triage_model', model)
            except Exception as e:
                logger.warning(f"Could not persist triage_model (DB down?): {e}")
                return jsonify({'error': str(e)}), 500
            return jsonify({
                'success': True,
                'effective': self.operator._triage_model(),
                'db': model,
            })

        # Hosted-provider API keys from the console (CFOP-111). Stored
        # encrypted in the knowledge base and winning over the env, through
        # the same lookup the agent chats with. GET never carries a value:
        # a configured flag, the source and the last four characters.
        def _llm_key_audit(backend: str, action: str) -> None:
            store = getattr(self, 'auth_store', None)
            if store is None:
                return
            store.record(EVENT_LLM_KEY, actor=_actor(), target=backend,
                         source_ip=request.remote_addr, action=action)

        @self.app.route('/api/settings/llm_keys')
        def get_llm_keys():
            """Readable by members like the neighbouring settings GETs and
            /api/providers (configured / source is what "available" already
            says); the last-four hint is for admins, who are the ones
            rotating keys and need to tell a rotation from a no-op."""
            keys = _llm_keys()
            try:
                return jsonify({'providers': keys.status(self.operator.kb, with_hint=_is_admin()),
                                'storage': 'available' if keys.storage_available() else 'unavailable'})
            except Exception as e:
                logger.error(f"get llm keys failed: {e}")
                return jsonify({'error': 'could not read provider keys'}), 500

        def _is_admin() -> bool:
            try:
                return _effective_role() == ROLE_ADMIN
            except Exception:
                return False

        def _llm_key_row(keys, backend):
            return next((r for r in keys.status(self.operator.kb) if r['id'] == backend), None)

        @self.app.route('/api/settings/llm_keys/<backend>', methods=['PUT'])
        @require_role(ROLE_ADMIN)
        def set_llm_key(backend):
            keys = _llm_keys()
            if backend not in keys.hosted_backends():
                return jsonify({'error': f'unknown provider: {backend}'}), 404
            data = request.get_json(silent=True) or {}
            value = str(data.get('key') or '').strip()
            if not value:
                return jsonify({'error': 'blank means unchanged; DELETE clears the key'}), 400
            try:
                keys.set_key(self.operator.kb, backend, value)
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except keys.KeysUnavailable as e:
                return jsonify({'error': str(e)}), 503
            except Exception as e:
                # Never a 200 for a write that did not happen. The detail
                # stays in the log: a driver message can name the DB host.
                logger.warning(f"Could not persist the {backend} key (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            _llm_key_audit(backend, 'set')
            logger.info(f"Hosted-provider key for {backend} set from the console")
            return jsonify({'success': True, 'provider': _llm_key_row(keys, backend)})

        @self.app.route('/api/settings/llm_keys/<backend>', methods=['DELETE'])
        @require_role(ROLE_ADMIN)
        def clear_llm_key(backend):
            keys = _llm_keys()
            if backend not in keys.hosted_backends():
                return jsonify({'error': f'unknown provider: {backend}'}), 404
            try:
                keys.clear_key(self.operator.kb, backend)
            except Exception as e:
                logger.warning(f"Could not clear the {backend} key (DB down?): {e}")
                return jsonify({'error': 'not cleared: the database is unavailable'}), 503
            _llm_key_audit(backend, 'cleared')
            logger.info(f"Hosted-provider key for {backend} cleared from the console; env applies")
            return jsonify({'success': True, 'provider': _llm_key_row(keys, backend)})

        # ── MCP connectors (CFOP-443) ──
        # External MCP servers whose tools the console chat may use. Stored
        # as one agent_settings list with the headers sealed; GET never
        # carries a header value. A save lists the server's tools at once,
        # so the reply says whether the connector works.
        def _connectors_module():
            from tools import mcp_connectors
            return mcp_connectors

        def _connectors_stored():
            """Strict: a read that fell back to "no connectors" during an
            outage would make the next save drop every other connector."""
            mc = _connectors_module()
            return mc.loads(self.operator.kb.get_setting(mc.SETTING_KEY, '', strict=True))

        def _connectors_payload(connectors, db_error=None):
            mc = _connectors_module()
            registry = getattr(self.operator, 'tools', None)
            status = dict(getattr(registry, 'mcp_status', None) or {})
            return {
                'connectors': [mc.public_view(c, status.get(c['name'])) for c in connectors],
                'storage': 'available' if mc.sealed.available(mc.HKDF_INFO) else 'unavailable',
                'db_error': db_error,
            }

        def _connector_audit(name, action, entry=None):
            store = getattr(self, 'auth_store', None)
            if store is None:
                return
            detail = {'action': action}
            if entry:
                detail.update(url=entry.get('url'), enabled=bool(entry.get('enabled')),
                              tools=list(entry.get('tools') or []),
                              header_names=list(entry.get('header_names') or []))
            store.record(EVENT_MCP_CONNECTOR, actor=_actor(), target=name,
                         source_ip=request.remote_addr, **detail)

        def _apply_connectors(connectors):
            """Make the saved list live and return its status. A save that
            cannot be applied is still saved; the next refresh retries."""
            registry = getattr(self.operator, 'tools', None)
            if registry is None:
                return
            try:
                registry.refresh_mcp_connectors(connectors)
            except Exception as e:
                logger.warning(f"MCP connectors saved but not applied live: {e}")

        @self.app.route('/api/settings/mcp_connectors')
        def get_mcp_connectors():
            """Readable by members, like the repo list: names, urls, header
            names and status. Never a header value."""
            try:
                connectors = _connectors_stored()
                db_error = None
            except Exception as e:
                logger.warning(f"Could not read the MCP connectors (DB down?): {e}")
                connectors, db_error = [], 'the database is unavailable'
            return jsonify(_connectors_payload(connectors, db_error))

        @self.app.route('/api/settings/mcp_connectors/<name>', methods=['PUT'])
        @require_role(ROLE_ADMIN)
        def put_mcp_connector(name):
            mc = _connectors_module()
            try:
                current = _connectors_stored()
            except Exception as e:
                # strict: a read that fell back to "no connectors" would make
                # this save drop every other connector.
                logger.warning(f"Could not read the MCP connectors (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            existing = next((c for c in current if c['name'] == name), None)
            try:
                entry = mc.parse_input(name, json_object(), existing)
                updated = mc.upsert(current, entry)
            except mc.ConnectorError as e:
                return jsonify({'error': str(e)}), 400
            except mc.sealed.SealUnavailable as e:
                return jsonify({'error': f'headers not stored: {e}'}), 503
            try:
                self.operator.kb.set_setting(mc.SETTING_KEY, mc.dumps(updated))
            except Exception as e:
                logger.warning(f"Could not persist the MCP connectors (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            _connector_audit(name, 'updated' if existing else 'created', entry)
            logger.info(f"MCP connector {name} saved from the console")
            _apply_connectors(updated)
            return jsonify({'success': True, **_connectors_payload(updated)})

        @self.app.route('/api/settings/mcp_connectors/<name>', methods=['DELETE'])
        @require_role(ROLE_ADMIN)
        def delete_mcp_connector(name):
            mc = _connectors_module()
            try:
                current = _connectors_stored()
            except Exception as e:
                logger.warning(f"Could not read the MCP connectors (DB down?): {e}")
                return jsonify({'error': 'not removed: the database is unavailable'}), 503
            updated, found = mc.remove(current, name)
            if not found:
                return jsonify({'error': f'No connector named {name}'}), 404
            try:
                self.operator.kb.set_setting(mc.SETTING_KEY, mc.dumps(updated))
            except Exception as e:
                logger.warning(f"Could not persist the MCP connectors (DB down?): {e}")
                return jsonify({'error': 'not removed: the database is unavailable'}), 503
            _connector_audit(name, 'removed')
            logger.info(f"MCP connector {name} removed from the console")
            _apply_connectors(updated)
            return jsonify({'success': True, **_connectors_payload(updated)})

        @self.app.route('/api/settings/mcp_connectors/refresh', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def refresh_mcp_connectors():
            """List every enabled connector's tools again, now."""
            try:
                current = _connectors_stored()
            except Exception as e:
                logger.warning(f"Could not read the MCP connectors (DB down?): {e}")
                return jsonify({'error': 'the database is unavailable'}), 503
            _apply_connectors(current)
            return jsonify({'success': True, **_connectors_payload(current)})

        # ── Models per scope (CFOP-122) ──
        # One table of every LLM seat the agent fills unattended, each with
        # its effective value and where it came from (console / config /
        # default or floor), and a PUT per editable row. The sweep, summary
        # and classifier resolve through CFOperator._scope_llm; the judge
        # rows drive CFOP-121's judge_model_<backend> keys (floor enforced
        # at write time, as _judge_model enforces it at read time); triage
        # is listed for completeness and edited by its own select; the
        # executor chain and the deep tier are read-only here because they
        # live in Job env / the runtime's env, not in this process.

        def _scope_registry():
            from agent import LLM_SCOPES
            from agent.agent import _JUDGE_MODEL_FLOOR, _is_fast_tier_model
            return LLM_SCOPES, _JUDGE_MODEL_FLOOR, _is_fast_tier_model

        def _scope_backends():
            return ['auto', 'ollama', 'anthropic', *_openai_compat_providers()]

        def _scope_setting(key):
            try:
                return str(self.operator.kb.get_setting(key, '') or '').strip()
            except Exception as e:
                logger.warning(f"Could not read {key}: {e}")
                return ''

        def _executor_chain_summary():
            ec = self.operator._executor_config() if hasattr(self.operator, '_executor_config') else {}
            llm = ec.get('llm') if isinstance(ec.get('llm'), dict) else {}
            rungs = llm.get('chain') if isinstance(llm.get('chain'), list) else []
            if rungs:
                return ' → '.join(f"{r.get('backend', '?')}/{r.get('model', '?')}" for r in rungs
                                  if isinstance(r, dict))
            backend = str(llm.get('backend') or 'anthropic')
            model = str(llm.get('model') or '')
            return f"{backend}/{model}" if model else backend

        def _scope_rows():
            scopes, floors, _ = _scope_registry()
            rows = []
            for scope, meta in scopes.items():
                eff = self.operator._scope_llm(scope)
                cfg = self.operator._scope_llm_config(scope)
                rows.append({
                    'scope': scope, 'label': meta['label'], 'hint': meta['hint'],
                    'kind': 'backend_model', 'editable': True,
                    'effective': {'backend': eff['backend'], 'model': eff['model'] or ''},
                    'source': eff['source'],
                    'db': {'backend': _scope_setting(f'{scope}_backend'),
                           'model': _scope_setting(f'{scope}_model')},
                    'config': cfg,
                })
            # Not a seat anyone can move: an investigation always walks the
            # default chain. Listed so the page that draws the flow is not
            # the one place that knows this step exists (CFOP-737).
            rows.append({
                'scope': 'investigate', 'label': 'Investigation', 'kind': 'default', 'editable': False,
                'hint': 'the tool loop behind an alert; always the default chain',
                'effective': {'backend': 'auto', 'model': ''}, 'source': 'default',
            })
            tcfg = self.operator.config.get('llm', {}) if isinstance(self.operator.config, dict) else {}
            triage_db = _scope_setting('triage_model')
            rows.append({
                'scope': 'triage', 'label': 'Triage', 'kind': 'model', 'editable': False,
                'hint': 'alert triage classifier; set with the Triage model select above',
                'effective': {'model': self.operator._triage_model() or ''},
                'source': 'console' if triage_db else ('config' if tcfg.get('triage_model') else 'default'),
                'db': {'model': triage_db}, 'config': {'model': str(tcfg.get('triage_model') or '')},
            })
            for backend, floor in floors.items():
                db = self.operator._judge_model_setting(backend)
                cfg_model = self.operator._judge_model_config(backend)
                eff = self.operator._judge_model(backend)
                source = 'floor'
                if db and eff == db:
                    source = 'console'
                elif cfg_model and eff == cfg_model:
                    source = 'config'
                rows.append({
                    'scope': f'judge:{backend}', 'label': f'Mutation judge · {backend}',
                    'hint': f'frontier veto on mutation-shaped remediations; floor {floor}',
                    'kind': 'model', 'editable': True, 'backend': backend, 'floor': floor,
                    'effective': {'model': eff}, 'source': source,
                    'db': {'model': db}, 'config': {'model': cfg_model},
                })
            rows.append({
                'scope': 'executor', 'label': 'Remediation executor', 'kind': 'chain', 'editable': False,
                'hint': 'the Job env (remediation.executor.llm.chain); node actions keep their floor',
                'effective': {'chain': _executor_chain_summary()}, 'source': 'config',
            })
            # The runtime's env is not visible from this process: a value
            # here is only what this pod was given, and absence says nothing.
            deep_env = os.getenv('CFOP_DEEP_MODEL', '').strip()
            rows.append({
                'scope': 'deep', 'label': 'Deep investigation', 'kind': 'model', 'editable': False,
                'hint': "event_runtime's CFOP_DEEP_MODEL; the runtime's env, not this process",
                'effective': {'model': deep_env or '(not visible from the console)'},
                'source': 'env' if deep_env else 'unknown',
            })
            return rows

        def _scope_audit(scope, **detail):
            store = getattr(self, 'auth_store', None)
            if store is None:
                return
            store.record(EVENT_LLM_SCOPE, actor=_actor(), target=scope,
                         source_ip=request.remote_addr, **detail)

        # The default chain, drawn (CFOP-737): every rung in the order the
        # agent walks, the model each would call, and why a rung would be
        # skipped. Built by the agent from the constant its own walk uses,
        # so the page cannot show an order the agent does not follow.
        @self.app.route('/api/settings/llm_chain')
        def get_llm_chain():
            try:
                view = self.operator._default_chain_view()
            except Exception as e:
                logger.error(f"get llm chain failed: {e}")
                return jsonify({'error': 'could not read the default chain'}), 500
            labels = {'ollama': 'Ollama', 'anthropic': 'Anthropic',
                      **{b: cfg['label'] for b, cfg in _openai_compat_providers().items()}}

            def labelled(rungs):
                return [{**r, 'label': labels.get(r['backend'], r['backend'])} for r in rungs]
            return jsonify({'selected': view['selected'], 'fallback': view['fallback'],
                            'rungs': labelled(view['rungs']), 'manual': labelled(view['manual'])})

        @self.app.route('/api/settings/llm_scopes')
        def get_llm_scopes():
            try:
                return jsonify({'scopes': _scope_rows(), 'backends': _scope_backends()})
            except Exception as e:
                logger.error(f"get llm scopes failed: {e}")
                return jsonify({'error': 'could not read per-scope models'}), 500

        def _scope_row(scope):
            """The row after a write, or None: the write already happened,
            so a row build that fails must not turn into a failed save."""
            try:
                return next((r for r in _scope_rows() if r['scope'] == scope), None)
            except Exception as e:
                logger.warning(f"Could not rebuild the {scope} row after the write: {e}")
                return None

        @self.app.route('/api/settings/llm_scopes/<scope>', methods=['PUT'])
        @require_role(ROLE_ADMIN)
        def set_llm_scope(scope):
            scopes, floors, is_fast_tier = _scope_registry()
            data = request.get_json(silent=True) or {}
            model = str(data.get('model') or '').strip()
            if len(model) > 200:
                return jsonify({'error': 'model id too long'}), 400
            writes = {}
            if scope in scopes:
                backend = str(data.get('backend') or '').strip().lower()
                if backend == 'auto':
                    backend = ''
                if backend and backend not in _scope_backends():
                    return jsonify({'error': f'unknown backend: {backend}'}), 400
                if not backend and not model:
                    return jsonify({'error': 'nothing to set; DELETE resets the scope to config'}), 400
                writes = {f'{scope}_backend': backend, f'{scope}_model': model}
            elif scope.startswith('judge:') and scope[6:] in floors:
                backend = scope[6:]
                if not model:
                    return jsonify({'error': 'nothing to set; DELETE resets the judge to config/floor'}), 400
                if is_fast_tier(model):
                    return jsonify({'error': f'{model} is a fast-tier model; the mutation veto stays at '
                                             f'or above {floors[backend]}'}), 400
                writes = {f'judge_model_{backend}': model}
            else:
                return jsonify({'error': f'unknown or read-only scope: {scope}'}), 404
            try:
                for key, value in writes.items():
                    self.operator.kb.set_setting(key, value)
            except Exception as e:
                logger.warning(f"Could not persist {scope} model (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            _scope_audit(scope, action='set', **writes)
            logger.info(f"LLM scope {scope} set from the console: {writes}")
            return jsonify({'success': True, 'row': _scope_row(scope)})

        @self.app.route('/api/settings/llm_scopes/<scope>', methods=['DELETE'])
        @require_role(ROLE_ADMIN)
        def reset_llm_scope(scope):
            scopes, floors, _ = _scope_registry()
            if scope in scopes:
                keys = (f'{scope}_backend', f'{scope}_model')
            elif scope.startswith('judge:') and scope[6:] in floors:
                keys = (f'judge_model_{scope[6:]}',)
            else:
                return jsonify({'error': f'unknown or read-only scope: {scope}'}), 404
            try:
                for key in keys:
                    self.operator.kb.set_setting(key, '')
            except Exception as e:
                logger.warning(f"Could not reset {scope} model (DB down?): {e}")
                return jsonify({'error': 'not reset: the database is unavailable'}), 503
            _scope_audit(scope, action='reset')
            logger.info(f"LLM scope {scope} reset from the console; config applies")
            return jsonify({'success': True, 'row': _scope_row(scope)})

        # OODA interval settings
        @self.app.route('/api/settings/ooda')
        def get_ooda_settings():
            """Get current OODA loop intervals."""
            return jsonify({
                'alert_check_interval': self.operator._get_alert_check_interval(),
                'sweep_interval': self.operator._get_sweep_interval(),
            })

        @self.app.route('/api/settings/ooda', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def set_ooda_settings():
            """Persist OODA loop interval settings."""
            data = request.json
            result = {}
            errors = []
            if 'alert_check_interval' in data:
                val = max(5, min(300, int(data['alert_check_interval'])))
                try:
                    self.operator.kb.set_setting('alert_check_interval', str(val))
                    result['alert_check_interval'] = val
                except Exception as e:
                    logger.warning(f"Could not persist alert_check_interval: {e}")
                    errors.append('alert_check_interval')
            if 'sweep_interval' in data:
                val = max(60, min(86400, int(data['sweep_interval'])))
                try:
                    self.operator.kb.set_setting('sweep_interval', str(val))
                    result['sweep_interval'] = val
                except Exception as e:
                    logger.warning(f"Could not persist sweep_interval: {e}")
                    errors.append('sweep_interval')
            if errors:
                return jsonify({'success': False, 'error': f"Database unavailable, could not save: {', '.join(errors)}", **result}), 503
            return jsonify({'success': True, **result})

        @self.app.route('/api/settings/fallback')
        def get_fallback_settings():
            """Get current fallback/paid escalation setting."""
            val = self.operator.kb.get_setting('allow_paid_escalation', 'false')
            enabled = val == 'true' or val is True
            return jsonify({'allow_paid_escalation': enabled})

        @self.app.route('/api/settings/fallback', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def set_fallback_settings():
            """Toggle LLM fallback: off, the provider walk is its head alone."""
            data = request.json or {}
            enabled = bool(data.get('allow_paid_escalation', False))
            try:
                self.operator.kb.set_setting('allow_paid_escalation', 'true' if enabled else 'false')
            except Exception as e:
                # Never a 200 for a write that did not happen (CFOP-122). This
                # one said success; the switch then snapped back on the next
                # read with nothing to say why.
                logger.warning(f"Could not persist fallback setting (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            return jsonify({'success': True, 'allow_paid_escalation': enabled})

        # ── Linked repo registry (CFOP-77) ──
        # One list feeds the github_*/git_* tools (repo names ride in their
        # schema descriptions, so it is prompt-visible), the remediation
        # proposer's PR target, and the event runtime's commit enrichment. It
        # lives in the DB and resolves over config.yaml's git.repos, because
        # in k8s that file is a read-only ConfigMap — linking a repo used to
        # cost a deploy commit plus a rollout restart, and on the Helm path
        # was not expressible at all.

        def _repo_registry():
            """(payload, effective list). Reads the DB, not the process copy,
            so the console reports what is actually persisted."""
            file_repos = self.operator.file_git_repos()
            raw, db_error = '', None
            try:
                raw = self.operator.kb.get_setting(shared_repos.SETTING_KEY, '') or ''
            except Exception as e:
                db_error = str(e)
                logger.warning(f"Could not read the repo registry setting: {e}")
            repos, source = shared_repos.resolve(file_repos, raw)
            linked = {str(r.get('name') or '') for r in repos}
            git_cfg = (self.operator.config.get('git') or {}) if isinstance(self.operator.config, dict) else {}
            token = str((git_cfg.get('github') or {}).get('token') or '').strip() \
                or os.getenv('GITHUB_TOKEN', '').strip()
            payload = {
                'repos': shared_repos.public_list(repos),
                'source': source,
                'config_repos': shared_repos.public_list(file_repos),
                # Named, not just counted: an operator who edits config.yaml
                # while the console list is active deserves to be told which
                # of their entries the running system is ignoring.
                'shadowed': sorted(
                    name for name in (str(r.get('name') or '') for r in file_repos)
                    if name and name not in linked),
                'github_token_configured': bool(token),
                'db_error': db_error,
            }
            return payload, repos

        def _persist_repos(updated, message):
            """Save, then make it live in this process. A save that cannot be
            applied is still reported as saved — it survives a restart."""
            try:
                self.operator.kb.set_setting(shared_repos.SETTING_KEY, shared_repos.dumps(updated))
            except Exception as e:
                logger.warning(f"Could not persist the repo registry (DB down?): {e}")
                return jsonify({'error': f'Database unavailable, could not save: {e}'}), 503
            try:
                self.operator.apply_git_repos(updated)
            except Exception as e:
                logger.warning(f"Repo registry saved but not applied live: {e}")
            logger.info(message)
            payload, _ = _repo_registry()
            return jsonify({'success': True, **payload})

        @self.app.route('/api/git/repos')
        def get_git_repos():
            payload, _ = _repo_registry()
            return jsonify(payload)

        @self.app.route('/api/git/repos', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def upsert_git_repo():
            """Add or edit one repo. Fields the body omits keep their stored
            value, so a form that cannot render an entry's ssh block cannot
            drop it either.

            Note ``path``: it becomes a working tree GitTools runs git in on
            the agent host. That is the same power config.yaml always had, but
            it is easier to reach from here — which is why the write is admin
            only, like every other behaviour-changing console route.
            """
            try:
                name, fields = shared_repos.parse_repo_input(json_object())
            except shared_repos.RepoError as e:
                return jsonify({'error': str(e)}), 400
            _, current = _repo_registry()
            try:
                updated = shared_repos.upsert(current, name, fields)
            except shared_repos.RepoError as e:
                return jsonify({'error': str(e)}), 400
            return _persist_repos(updated, f"Linked repo saved: {name}")

        @self.app.route('/api/git/repos/import', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def import_git_repos():
            """Copy config.yaml's entries into the console list, whole.

            The console cannot do this by posting back what GET showed it:
            that view reduces an ``ssh`` block to a boolean, and an import
            creates *new* entries, so there is no stored row for the upsert
            to merge the missing keys from. A file-declared repo would come
            back GitHub-API-only, having quietly lost its SSH access. The
            copy is made here, from the file's own entries.

            Body: ``{"names": [...]}`` to pick, or nothing for every config
            entry the console list does not already have.
            """
            body = json_object()
            names = body.get('names')
            file_repos = shared_repos.sanitize(self.operator.file_git_repos())
            available = {str(r.get('name') or ''): r for r in file_repos}
            _, current = _repo_registry()
            linked = {str(r.get('name') or '') for r in current}

            if names is None:
                wanted = [n for n in available if n not in linked]
            else:
                if not isinstance(names, list):
                    return jsonify({'error': 'names must be a list'}), 400
                wanted = [str(n) for n in names]
                unknown = [n for n in wanted if n not in available]
                if unknown:
                    return jsonify({'error': f"config.yaml declares no repo named {', '.join(unknown)}"}), 400
                wanted = [n for n in wanted if n not in linked]

            if not wanted:
                payload, _ = _repo_registry()
                return jsonify({'success': True, 'imported': [], **payload})
            updated = list(current) + [available[n] for n in wanted]
            resp = _persist_repos(updated, f"Linked repos imported from config.yaml: {', '.join(wanted)}")
            if isinstance(resp, tuple):
                return resp
            merged = resp.get_json()
            merged['imported'] = wanted
            return jsonify(merged)

        # <path:...> because a config entry with no name of its own falls back
        # to its owner/repo slug, and the default converter stops at the slash
        # — leaving such a row impossible to unlink from the console.
        @self.app.route('/api/git/repos/<path:name>', methods=['DELETE'])
        @require_role(ROLE_ADMIN)
        def delete_git_repo(name):
            _, current = _repo_registry()
            updated, found = shared_repos.remove(current, name)
            if not found:
                return jsonify({'error': f'No linked repo named {name}'}), 404
            return _persist_repos(updated, f"Linked repo removed: {name}")

        @self.app.route('/api/git/repos/revert', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def revert_git_repos():
            """Drop the console list and go back to config.yaml's git.repos.

            An empty setting reads as unset (the flags convention) — the
            settings store has no delete, and 'saved as empty' would mean
            'no repos at all', which is a different and much worse thing."""
            try:
                self.operator.kb.set_setting(shared_repos.SETTING_KEY, '')
            except Exception as e:
                logger.warning(f"Could not clear the repo registry (DB down?): {e}")
                return jsonify({'error': f'Database unavailable, could not save: {e}'}), 503
            try:
                self.operator.apply_git_repos(None)
            except Exception as e:
                logger.warning(f"Repo registry cleared but not applied live: {e}")
            logger.info("Linked repos reverted to config.yaml")
            payload, _ = _repo_registry()
            return jsonify({'success': True, **payload})

        # The commands the chat path recognises — loaded skills plus shortcut
        # expansions — for the console to draw its sidebar and slash menu
        # from. The page keeps no list of its own (CFOP-93): it used to keep
        # two, and neither matched what the agent would actually run.
        @self.app.route('/api/skills')
        def list_skills():
            return jsonify({'skills': self.operator.list_slash_commands()})

        # Chat API — starts chat in background, returns chat_id for polling
        @self.app.route('/api/chat', methods=['POST'])
        def api_chat():
            """
            Start a chat in the background and return a chat_id.
            Poll /api/chat/events/<chat_id> for tool_call/tool_result/done events.
            """
            data = request.json
            message = data.get('message', '')
            history = data.get('history', [])
            backend = str(data.get('backend') or 'auto').strip().lower() or 'auto'
            model = (str(data.get('model') or '').strip()) or None
            # The persisted transcript this turn belongs to. Absent for a
            # caller that has no session; the chat still runs, it just is
            # not written down (CFOP-125).
            session_id = chat_session_id(data.get('session_id'))

            if not message:
                return jsonify({'error': 'No message provided'}), 400

            # The seat this turn runs on (CFOP-417). A payload that names a
            # backend or model wins — the MCP server and other sessionless
            # callers choose per call and are unchanged. Otherwise the
            # session row's seat: the chat / handoff scope it was created
            # on, or the chip's override for this one session. Otherwise
            # 'auto', the global selection — which is also what a row from
            # before the column existed resolves to. Best-effort: a row
            # read that fails leaves the turn on the payload, not refused.
            if backend == 'auto' and not model and session_id is not None:
                try:
                    row_llm = self.operator.kb.get_chat_session_llm(session_id) or {}
                except Exception as e:
                    logger.warning(f"Could not read the seat of chat session {session_id}: {e}")
                    row_llm = {}
                backend = str(row_llm.get('backend') or 'auto').strip().lower() or 'auto'
                model = (str(row_llm.get('model') or '').strip()) or None

            # CFOP-124: who is asking, resolved HERE while request context
            # still exists — the chat runs in a thread where current_role()
            # is gone, which is why no check ever reached the tool call. A
            # member, or a token without the remediate scope, gets a registry
            # without mutating tools. An unknown identity is treated as a
            # member, not as nobody: None would mean "internal caller" and
            # lift every restriction. mode=verify is the drawer / sweep-banner
            # hand-off — read-only for one turn whatever the role.
            try:
                actor_role = _effective_role() or ROLE_MEMBER
            except Exception as e:
                logger.warning(f"Chat role lookup failed; treating caller as member: {e}")
                actor_role = ROLE_MEMBER
            verify_only = data.get('mode') == 'verify'
            # CFOP-442: only a browser session can answer a host-write
            # confirm, so only a browser session's turn gets a confirmer. A
            # remediate token is an admin with nobody at a console; its host
            # writes are refused with what would have run.
            can_confirm = current_token() is None and actor_role == ROLE_ADMIN
            # Named on a question the worker declines by itself (a Stop that
            # raced the question): the request context is gone by then.
            chat_actor = _actor()

            chat_id = str(uuid.uuid4())[:8]
            with self._sessions_lock:
                # Finished turns leave here, when the next one starts, and by
                # when their worker finished (CFOP-889). They used to leave
                # inside the events poll, on the first poll that saw `done`
                # more than five minutes after the turn STARTED. One page
                # watched a turn then. Now a second can join it, and for a
                # turn that ran longer than five minutes the first page to
                # see the end deleted it from under the other, which was
                # told the agent had restarted and the turn was lost. (For
                # a shorter turn that poll never came again, so nothing was
                # removed at all.)
                cutoff = time.time() - _CHAT_TURN_KEEP_S
                for old in [cid for cid, turn in self._chat_sessions.items()
                            if turn.get('settled_at') is not None and turn['settled_at'] < cutoff]:
                    del self._chat_sessions[old]
                self._chat_sessions[chat_id] = {
                    'events': [],
                    'cursor': 0,
                    'done': False,
                    'cancelled': False,
                    'created': time.time(),
                    # Host-write questions this turn asked (CFOP-442): the
                    # confirm route answers only these, and Stop declines them.
                    'confirms': set(),
                    # The transcript this turn writes into, and when its
                    # worker finished writing (CFOP-889): what lets a page
                    # that did not start the turn find it and join it.
                    'session_id': session_id,
                    'settled_at': None,
                }

            def run_chat():
                stream = self.operator.handle_chat_message_stream(
                    message, history, backend, model=model,
                    actor_role=actor_role, verify_only=verify_only,
                    session_id=session_id, can_confirm_host_writes=can_confirm,
                )
                try:
                    logger.debug(f"Chat {chat_id} started")
                    for evt in stream:
                        stop_evt = None
                        with self._sessions_lock:
                            session = self._chat_sessions.get(chat_id)
                            if session is None:
                                return
                            if session['cancelled']:
                                if evt.get('event') == 'confirm':
                                    # Asked after Stop, or before Stop could
                                    # see it: nobody will answer it, so it is
                                    # declined here rather than holding the
                                    # turn for the whole window (Bugbot #356).
                                    cid = str((evt.get('data') or {}).get('id') or '')
                                    if cid:
                                        try:
                                            self.operator.resolve_host_write_confirm(
                                                cid, False, chat_actor, 'stopped')
                                        except Exception as e:
                                            logger.warning(f"Could not decline host-write "
                                                           f"confirm {cid} after stop: {e}")
                                stop_evt = {
                                    'event': 'done',
                                    'data': {'response': '', 'stopped': True}
                                }
                                session['events'].append(stop_evt)
                                session['done'] = True
                                logger.info(f"Chat {chat_id} stopped by user")
                            else:
                                session['events'].append(evt)
                                if evt['event'] == 'confirm':
                                    cid = str((evt.get('data') or {}).get('id') or '')
                                    if cid:
                                        session.setdefault('confirms', set()).add(cid)
                                if evt['event'] in ('done', 'error'):
                                    session['done'] = True
                        # Outside the sessions lock: a DB write must not stall
                        # every other chat's poll. As the event arrives, not
                        # at the end of the turn — a restart mid-exec keeps
                        # the command that already went out.
                        if stop_evt is not None:
                            persist_chat_event(self.operator.kb, session_id, stop_evt, chat_id)
                            return
                        persist_chat_event(self.operator.kb, session_id, evt, chat_id)
                except Exception as e:
                    logger.error(f"Chat session {chat_id} failed: {e}", exc_info=True)
                    err_evt = {'event': 'error', 'data': {'error': str(e)}}
                    with self._sessions_lock:
                        session = self._chat_sessions.get(chat_id)
                        if session:
                            session['events'].append(err_evt)
                            session['done'] = True
                    persist_chat_event(self.operator.kb, session_id, err_evt, chat_id)
                finally:
                    # Settled only now, after the last row is written, not when
                    # `done` was set: the final event is appended under the lock
                    # and its row is written after, outside it. A page loading
                    # in between would be told nothing is running and be handed
                    # a transcript without the answer (CFOP-889). Before the
                    # close below, which may take a while or raise.
                    with self._sessions_lock:
                        session = self._chat_sessions.get(chat_id)
                        if session is not None:
                            session['settled_at'] = time.time()
                    # Closing the generator raises GeneratorExit at its current
                    # yield point, unwinding the tool-iteration loop so a stopped
                    # chat stops calling the LLM instead of running to completion.
                    stream.close()

            thread = threading.Thread(target=run_chat, daemon=True)
            thread.start()

            return jsonify({'chat_id': chat_id})

        # Poll for chat events
        @self.app.route('/api/chat/events/<chat_id>')
        def api_chat_events(chat_id):
            """
            Return new events since last poll. Client tracks cursor via 'cursor' field.
            """
            with self._sessions_lock:
                session = self._chat_sessions.get(chat_id)
                if not session:
                    return jsonify({'error': 'Unknown chat_id'}), 404

                cursor = int(request.args.get('cursor', 0))
                new_events = session['events'][cursor:]
                new_cursor = len(session['events'])
                done = session['done']
                # Not removed here: see where a turn is created.

            return jsonify({
                'events': new_events,
                'cursor': new_cursor,
                'done': done
            })

        # Stop an in-flight chat
        @self.app.route('/api/chat/<chat_id>/stop', methods=['POST'])
        def api_chat_stop(chat_id):
            """
            Signal an in-flight chat to stop. The worker thread checks the flag
            at the next streamed event, closes the LLM stream, and emits a final
            'done' event with stopped=True.
            """
            with self._sessions_lock:
                session = self._chat_sessions.get(chat_id)
                if not session:
                    return jsonify({'error': 'Unknown chat_id'}), 404
                if session['done']:
                    return jsonify({'status': 'already_done'})
                session['cancelled'] = True
                pending = list(session.get('confirms') or ())
            # A turn parked on a host-write question would otherwise sit out
            # the whole confirm window before it noticed the Stop (CFOP-442).
            for cid in pending:
                try:
                    self.operator.resolve_host_write_confirm(cid, False, _actor(), 'stopped')
                except Exception as e:
                    logger.warning(f"Could not decline host-write confirm {cid} on stop: {e}")
            logger.info(f"Chat {chat_id} stop requested")
            return jsonify({'status': 'stopping'})

        # Answer a host-write question (CFOP-442). A console admin session
        # only — a token cannot answer what it was never shown — and only a
        # question this chat asked, so an id from elsewhere cannot be
        # approved through a chat that never showed it. Whoever answers is
        # the approver on the change record.
        @self.app.route('/api/chat/<chat_id>/confirm', methods=['POST'])
        @require_console_admin()
        def api_chat_confirm(chat_id):
            data = request.get_json(silent=True) or {}
            cid = str(data.get('confirm_id') or '').strip()
            approve = data.get('approve')
            if not cid or not isinstance(approve, bool):
                return jsonify({'error': "'confirm_id' and a boolean 'approve' are required"}), 400
            with self._sessions_lock:
                session = self._chat_sessions.get(chat_id)
                asked = bool(session) and cid in (session.get('confirms') or ())
            if not asked:
                return jsonify({'error': 'no such question in this chat'}), 404
            approver = _actor()
            outcome = self.operator.resolve_host_write_confirm(cid, approve, approver)
            if outcome == 'answered':
                return jsonify({'error': 'this question was already answered'}), 409
            if outcome != 'ok':
                return jsonify({'error': 'this question is no longer waiting (it timed out '
                                         'or the turn ended)'}), 410
            logger.info(f"Host-write confirm {cid} in chat {chat_id}: "
                        f"{'approved' if approve else 'declined'} by {approver}")
            return jsonify({'status': 'approved' if approve else 'declined', 'by': approver})

        # Chat sessions API
        @self.app.route('/api/chat-sessions')
        def list_chat_sessions():
            try:
                limit = request.args.get('limit', 30, type=int)
                sessions = self.operator.kb.list_chat_sessions(limit=limit)
                return jsonify({'sessions': sessions})
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        # The seat a new session starts on (CFOP-417): the 'chat' scope for a
        # plain session, 'handoff' for an Ask-console row. Resolved once,
        # here, through the CFOP-122 resolver and stored on the row, so a
        # later change in Admin → LLM reaches new sessions and never moves a
        # session already open. The row carries where the value came from
        # so the chip can say so.
        CHAT_SEATS = ('chat', 'handoff')

        def _seat_llm(seat):
            eff = self.operator._scope_llm(seat)
            return {'seat': seat, 'backend': eff['backend'] or 'auto',
                    'model': eff['model'] or '', 'source': eff['source']}

        @self.app.route('/api/chat-sessions', methods=['POST'])
        def create_chat_session():
            data = request.json or {}
            seat = str(data.get('seat') or 'chat').strip().lower()
            if seat not in CHAT_SEATS:
                return jsonify({'error': f'unknown seat: {seat}'}), 400
            try:
                llm = _seat_llm(seat)
                session_id = self.operator.kb.create_chat_session(title=data.get('title'), llm=llm)
                return jsonify({'id': session_id, 'llm': llm})
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        # The chip's per-session choice (CFOP-417). Admin-gated as the global
        # writes it replaces were: a hosted model costs money. backend 'auto'
        # with no model puts the session back on the seat it was created on,
        # re-resolved now (the seat may have moved in Admin → LLM meanwhile,
        # and "back to default" should mean today's default).
        @self.app.route('/api/chat-sessions/<int:session_id>/llm', methods=['PUT'])
        @require_role(ROLE_ADMIN)
        def set_chat_session_llm(session_id):
            data = request.get_json(silent=True) or {}
            backend = str(data.get('backend') or 'auto').strip().lower() or 'auto'
            model = str(data.get('model') or '').strip()
            if backend not in ('auto', 'ollama', 'anthropic', *_openai_compat_providers()):
                return jsonify({'error': f'Invalid backend: {backend}'}), 400
            if len(model) > 200:
                return jsonify({'error': 'model id too long'}), 400
            try:
                current = self.operator.kb.get_chat_session_llm(session_id) or {}
                seat = current.get('seat') if current.get('seat') in CHAT_SEATS else 'chat'
                if backend == 'auto' and not model:
                    llm = _seat_llm(seat)
                else:
                    llm = {'seat': seat, 'backend': backend,
                           'model': _normalize_model_id(backend, model) if model else '',
                           'source': 'session'}
                if not self.operator.kb.set_chat_session_llm(session_id, llm):
                    return jsonify({'error': 'Session not found'}), 404
            except Exception as e:
                # Never a 200 for a write that did not happen (CFOP-122).
                logger.warning(f"Could not persist the seat of chat session {session_id} (DB down?): {e}")
                return jsonify({'error': 'not saved: the database is unavailable'}), 503
            logger.info(f"Chat session {session_id} seat set from the console: {llm}")
            return jsonify({'success': True, 'llm': llm})

        def _active_chat_id(session_id):
            """The turn still running against this transcript, or None.
            The newest, should two pages have each started one.

            Not a turn that was stopped. The worker only sees a Stop at its
            next event, which can be a whole model call away, and until then
            the turn is neither done nor settled. The operator ended it; the
            next page they open must not show it as running again."""
            with self._sessions_lock:
                live = [(turn['created'], chat_id)
                        for chat_id, turn in self._chat_sessions.items()
                        if turn.get('session_id') == session_id
                        and turn.get('settled_at') is None and not turn.get('cancelled')]
            return max(live)[1] if live else None

        # active_chat_id (CFOP-889) is the turn a page should join: the chat
        # page is loaded afresh by the Ask panel's full-page link, by a
        # reload, and by every rail click with the panel open, and a page
        # that only drew the stored rows showed a turn in flight as a dead
        # transcript until the next refresh.
        #
        # Asked on both sides of the transcript read, because a turn can
        # end or begin while that read is out.
        #
        # Before: a turn running then is one the page can join and draw from
        # its events, whatever the transcript read catches. Asked only after,
        # a turn that ended in between would be "nothing running" next to a
        # transcript read before its answer was written.
        #
        # After: a turn that began in between has its question in the
        # transcript already (the page stores it first). Asked only before,
        # that is "nothing running" next to an unanswered question, and the
        # page never joins (review on #397). The later answer wins when it
        # names a turn; the earlier one stands when the turn has gone.
        @self.app.route('/api/chat-sessions/<int:session_id>')
        def get_chat_session(session_id):
            try:
                active = _active_chat_id(session_id)
                session = self.operator.kb.get_chat_session(session_id)
                if not session:
                    return jsonify({'error': 'Session not found'}), 404
                session['active_chat_id'] = _active_chat_id(session_id) or active
                return jsonify(session)
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/chat-sessions/<int:session_id>/messages', methods=['POST'])
        def add_chat_message(session_id):
            data = request.json or {}
            role = data.get('role', '')
            content = data.get('content', '')
            if not role or not content:
                return jsonify({'error': 'role and content required'}), 400
            try:
                ok = self.operator.kb.append_chat_message(
                    session_id, role, content,
                    backend=data.get('backend', ''),
                    model=data.get('model', '')
                )
                if not ok:
                    return jsonify({'error': 'Session not found'}), 404
                return jsonify({'success': True})
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        # Not admin-gated despite being a DELETE: a chat session is the caller's
        # own transcript, not system state, and members who may hold a
        # conversation must be able to discard it.
        @self.app.route('/api/chat-sessions/<int:session_id>', methods=['DELETE'])
        def delete_chat_session(session_id):
            try:
                ok = self.operator.kb.delete_chat_session(session_id)
                if not ok:
                    return jsonify({'error': 'Session not found'}), 404
                return jsonify({'success': True})
            except Exception as e:
                return jsonify({'error': str(e)}), 500

        # Q&A API (HTTP)
        @self.app.route('/api/qa', methods=['GET', 'POST'])
        def api_qa():
            """
            Get pending questions or submit answers.

            GET: List all pending questions
            POST: Submit answer to a question
            """
            if request.method == 'GET':
                # Get pending questions
                try:
                    questions = self.operator.kb.get_pending_questions()
                    return jsonify(questions)
                except Exception as e:
                    logger.error(f"Error fetching questions: {e}")
                    return jsonify({'error': str(e)}), 500
            else:
                # POST: Answer a question
                data = request.json
                question_id = data.get('question_id')
                answer = data.get('answer')

                if not question_id or not answer:
                    return jsonify({'error': 'Missing question_id or answer'}), 400

                try:
                    self.operator.answer_question(question_id, answer)
                    return jsonify({'success': True})
                except Exception as e:
                    logger.error(f"Error answering question: {e}")
                    return jsonify({'error': str(e)}), 500

        # Feedback API — thumbs up/down on chat responses
        @self.app.route('/api/feedback', methods=['POST'])
        def api_feedback():
            """Record user feedback on a chat response to close the learning loop."""
            data = request.json
            feedback_type = data.get('type')  # 'thumbs_up' or 'thumbs_down'
            learning_ids = data.get('learning_ids', [])

            if feedback_type not in ('thumbs_up', 'thumbs_down'):
                return jsonify({'error': 'Invalid feedback type'}), 400

            successful = (feedback_type == 'thumbs_up')
            updated = 0
            for lid in learning_ids:
                try:
                    if self.operator.kb._kb.record_learning_application(int(lid), successful):
                        updated += 1
                except Exception as e:
                    logger.warning(f"Failed to record feedback for learning {lid}: {e}")

            # Thumbs up also marks learnings as human-verified
            if successful:
                for lid in learning_ids:
                    try:
                        self.operator.kb._kb.verify_learning(int(lid), True)
                    except Exception as e:
                        logger.warning(f"Failed to mark learning {lid} as verified: {e}")

            return jsonify({'success': True, 'updated': updated})

        # Sweep Reports API
        # Remediation queue read API + operator console (see docs/OBSERVABILITY.md).
        @self.app.route('/api/remediations')
        def list_remediations_api():
            """List remediation queue rows. Query: status=, limit=."""
            try:
                status = request.args.get('status')
                limit = request.args.get('limit', 200, type=int)
                rows = self.operator.kb.list_remediations(status=status, limit=limit)
                return jsonify({'remediations': rows, 'count': len(rows)})
            except Exception as e:
                logger.error(f"Error listing remediations: {e}")
                return jsonify({'error': str(e), 'remediations': []}), 500

        # Admin because this is not merely "propose": queue_remediation() runs
        # the auto-execute gate on the caller-supplied class/risk/confidence, so
        # a low-risk mechanizable body lands straight in 'queued' and the
        # executor drains it without anyone pressing approve.
        @self.app.route('/api/remediations', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def create_remediation_api():
            """Manually enqueue a remediation (operator-authored)."""
            try:
                b = json_object()
                rec = str(b.get('recommendation') or '').strip()
                if not rec:
                    return jsonify({'error': 'recommendation required'}), 400
                conf = b.get('confidence')
                if isinstance(conf, str):
                    conf = float(conf) if conf.strip() else None
                elif not isinstance(conf, (int, float)):
                    conf = None
                key = str(b.get('dedupe_key') or f"manual-{int(time.time())}")
                rclass = str(b.get('remediation_class') or 'manual')
                op = self.operator
                # CFOP-538: cfop-dedupe decides, under the enqueue lock, so an
                # operator-authored row that repeats an open one lands on it.
                # No host or title goes to the node tier: an operator's row is
                # a request, not a symptom of a dead node, and an incident row
                # keyed node-down-<host> is closed by the recovery sweep.
                with op._remediation_lock:
                    decision = op._dedupe_decide('console', {
                        'dedupe_key': key, 'recommendation': rec,
                        'remediation_class': rclass, 'source': 'manual'})
                    rid = None
                    if decision['decision'] == 'new':
                        rid = op.kb.queue_remediation(
                            remediation_class=rclass,
                            payload={'recommendation': rec, 'title': str(b.get('title') or rec[:60]),
                                     'repo': (str(b.get('repo') or '').strip() or None),
                                     'source': 'manual', 'dedupe_key': key,
                                     'dedupe': {'source': decision['source'],
                                                'reason': decision.get('reason')}},
                            host_id=str(b.get('host_id') or 'default')[:64],
                            risk=str(b.get('risk') or 'high'), confidence=conf, dedupe_key=key)
                    elif decision['decision'] == 'fold':
                        op._apply_dedupe_fold(decision)
                if not rid:
                    return jsonify({'status': 'deduped', 'decision': decision['decision'],
                                    'remediation_id': decision.get('row_id'),
                                    'reason': decision.get('reason')}), 200
                return jsonify(self.operator.kb.get_remediation(rid)), 201
            except Exception as e:
                logger.error(f"create remediation failed: {e}", exc_info=True)
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/remediations/<int:remediation_id>')
        def get_remediation_api(remediation_id):
            """Fetch one remediation row (full detail)."""
            try:
                row = self.operator.kb.get_remediation(remediation_id)
                if not row:
                    return jsonify({'error': 'not found'}), 404
                # The CFOP-73 handoff, for the row's investigation (CFOP-109):
                # rendered from the one definition, onto a copy — the KB row is
                # not ours to grow a field on. A row with no investigation has
                # nothing to attach to and gets no line.
                payload = dict(row)
                if payload.get('investigation_id'):
                    payload['attach_command'] = ATTACH_COMMAND.format(
                        investigation_id=payload['investigation_id'])
                return jsonify(payload)
            except Exception as e:
                logger.error(f"Error fetching remediation {remediation_id}: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/remediations')
        def remediations_page():
            """Operator console: the remediation worklist."""
            return send_from_directory('ui', 'remediations.html')

        # Account is for every role (password + own tokens). Admin holds
        # user/token administration and LLM runtime config. Markup is not
        # role-gated — every /api/* call is authorised on its own. The Admin
        # nav link is filtered client-side in ui/nav.js; members who hit
        # /admin see a banner and empty/403 API responses rather than a hard
        # page gate.
        @self.app.route('/account')
        def account_page():
            """Operator console: self-service password and own API tokens."""
            return send_from_directory('ui', 'account.html')

        @self.app.route('/admin')
        def admin_page():
            """Operator console: admin panel (users, tokens, LLM settings)."""
            return send_from_directory('ui', 'admin.html')

        # Bookmarks and docs still point at /users and /tokens.
        @self.app.route('/users')
        def users_page_redirect():
            return redirect('/admin?tab=users', code=302)

        @self.app.route('/tokens')
        def tokens_page_redirect():
            return redirect('/admin?tab=tokens', code=302)

        # --- operator console actions (internal /api, like the other UI POSTs) ---
        @self.app.route('/api/remediations/<int:remediation_id>/approve', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def approve_remediation(remediation_id):
            """Send a row to the executor: status -> queued.

            Refused (409) for manual-class rows — human-only work has nothing
            for the executor to mechanize, and queuing it burns a Job that
            lands right back at needs-human (CFOP-49) — and for rows whose PR
            is already open, where the executor would open a second one
            (CFOP-116). The API is the gate so the console, MCP, and any
            future caller hit the same wall.
            """
            try:
                row = self.operator.kb.get_remediation(remediation_id)
                if not row:
                    return jsonify({'error': 'not found'}), 404
                conflict = self.operator.kb.remediation_approve_conflict(row)
                if conflict:
                    action = ('reclassify' if row.get('remediation_class') == 'manual'
                              else 'review-pr')
                    return jsonify({'error': conflict,
                                    'remediation_class': row.get('remediation_class'),
                                    'action': action}), 409
                ok = self.operator.kb.update_remediation_status(remediation_id, 'queued')
                if ok:
                    from agent.agent import REMEDIATION_HUMAN_DECISIONS
                    REMEDIATION_HUMAN_DECISIONS.labels(decision='approve').inc()
                if not ok:
                    return jsonify({'error': 'not found'}), 404
                return jsonify(self.operator.kb.get_remediation(remediation_id))
            except Exception as e:
                logger.error(f"approve remediation {remediation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/remediations/<int:remediation_id>/reject', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def reject_remediation(remediation_id):
            try:
                note = json_object().get('note')
                ok = self.operator.kb.update_remediation_status(remediation_id, 'rejected', last_error=note)
                if ok:
                    from agent.agent import REMEDIATION_HUMAN_DECISIONS
                    REMEDIATION_HUMAN_DECISIONS.labels(decision='reject').inc()
                if not ok:
                    return jsonify({'error': 'not found'}), 404
                return jsonify(self.operator.kb.get_remediation(remediation_id))
            except Exception as e:
                logger.error(f"reject remediation {remediation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/remediations/<int:remediation_id>/resolve', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def resolve_remediation(remediation_id):
            """Operator closes a row as done (fixed by hand, or no longer needed).

            The automated paths to 'resolved' are merge-reconcile and executor
            completion; this is the manual one. The note is the *why* — it lands
            in result.resolution_note, not last_error (which means failure).
            """
            try:
                note = json_object().get('note')
                note = (str(note).strip()[:2000] or None) if note else None
                ok = self.operator.kb.update_remediation_status(
                    remediation_id, 'resolved',
                    result={'resolved_by': 'operator', 'resolution_note': note})
                if not ok:
                    return jsonify({'error': 'not found'}), 404
                return jsonify(self.operator.kb.get_remediation(remediation_id))
            except Exception as e:
                logger.error(f"resolve remediation {remediation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/remediations/<int:remediation_id>/reclassify', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def reclassify_remediation_api(remediation_id):
            try:
                b = json_object()
                conf = b.get('confidence')
                if isinstance(conf, str):
                    conf = float(conf) if conf.strip() else None
                elif not isinstance(conf, (int, float)):
                    conf = None
                row = self.operator.kb.reclassify_remediation(
                    remediation_id, remediation_class=b.get('remediation_class'),
                    risk=b.get('risk'), confidence=conf, repo=b.get('repo'))
                if not row:
                    return jsonify({'error': 'not found'}), 404
                return jsonify(row)
            except Exception as e:
                logger.error(f"reclassify remediation {remediation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/remediation/flags')
        def get_remediation_flags():
            try:
                return jsonify({f: self.operator._remediation_flag(f)
                                for f in self.operator._REMEDIATION_FLAGS})
            except Exception as e:
                logger.error(f"get remediation flags failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/remediation/flags', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def set_remediation_flag():
            try:
                b = json_object()
                name, value = b.get('name'), b.get('value')
                if name not in self.operator._REMEDIATION_FLAGS:
                    return jsonify({'error': 'unknown flag'}), 400
                self.operator.kb.set_setting('remediation_' + name, '1' if value else '0')
                return jsonify({f: self.operator._remediation_flag(f)
                                for f in self.operator._REMEDIATION_FLAGS})
            except Exception as e:
                logger.error(f"set remediation flag failed: {e}")
                return jsonify({'error': str(e)}), 500

        def _na_plan():
            """Load agent/node_action_plan.py without importing the agent package.

            ``from agent import …`` would execute agent/__init__.py, which
            imports agent.py, which imports this module. File-load keeps the
            console routes usable from tests/ (PYTHONPATH=repo-root).
            """
            cached = getattr(self, '_node_action_plan_mod', None)
            if cached is not None:
                return cached
            import importlib.util
            from pathlib import Path
            path = Path(__file__).resolve().parent / 'agent' / 'node_action_plan.py'
            spec = importlib.util.spec_from_file_location(
                'cfop_node_action_plan', path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self._node_action_plan_mod = mod
            return mod

        def _na_ceiling():
            rcfg = (self.operator.config or {}).get('remediation') \
                if isinstance(getattr(self.operator, 'config', None), dict) else {}
            rcfg = rcfg if isinstance(rcfg, dict) else {}
            ex = rcfg.get('executor') if isinstance(rcfg.get('executor'), dict) else {}
            na = ex.get('node_action') if isinstance(ex.get('node_action'), dict) else {}
            return na

        def _na_setting(name):
            """'' when unset, None when the read failed — same three states
            as CFOperator._node_action_setting."""
            try:
                val = self.operator.kb.get_setting(name, '', strict=True)
            except Exception as e:
                logger.warning(f"Could not read allowlist setting '{name}' ({e})")
                return None
            if val is None:
                return ''
            if not isinstance(val, str):
                logger.warning(f"Allowlist setting '{name}' is not text "
                               f"({type(val).__name__})")
                return None
            return val.strip()

        def _na_payload():
            plan = _na_plan()
            return plan.allowlist_view(
                _na_ceiling(),
                _na_setting(plan.SETTING_BINARIES),
                _na_setting(plan.SETTING_VERBS),
            )

        def _na_audit(before, after, reset=False):
            store = getattr(self, 'auth_store', None)
            if store is None:
                return
            store.record(
                EVENT_REMEDIATION_ALLOWLIST,
                actor=_actor(),
                target='node-action',
                source_ip=request.remote_addr,
                before={'selected': before.get('selected'),
                        'effective': before.get('effective'),
                        'source': before.get('source')},
                after={'selected': after.get('selected'),
                       'effective': after.get('effective'),
                       'source': after.get('source')},
                reset=bool(reset),
            )

        @self.app.route('/api/remediation/node-action-allowlist')
        def get_node_action_allowlist():
            """Ceiling, console selection, effective set, and the hardcoded floor.

            Read is any authenticated console caller (the page is admin-tabbed;
            members who land here still 403 on write). The floor is included
            because an operator who cannot see it cannot reason about the gate.
            """
            try:
                return jsonify(_na_payload())
            except Exception as e:
                logger.error(f"get node-action allowlist failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/remediation/node-action-allowlist', methods=['POST'])
        @require_console_admin()
        def set_node_action_allowlist():
            """Narrow (or reset) the node-action command set within the ceiling.

            Widening past config.yaml is a 400, never a silent intersect.
            Tokens — including a remediate Slack bridge token — are refused
            by require_console_admin (CFOP-124).
            """
            plan = _na_plan()
            body = json_object()
            before = _na_payload()
            try:
                if body.get('reset'):
                    stored_b, stored_v = '', ''
                    reset = True
                else:
                    stored_b, stored_v = plan.stored_selection(
                        _na_ceiling(), body.get('binaries'), body.get('verbs'))
                    reset = False
            except plan.AllowlistEditError as e:
                return jsonify({'error': str(e)}), 400
            try:
                self.operator.kb.set_setting(plan.SETTING_BINARIES, stored_b)
                self.operator.kb.set_setting(plan.SETTING_VERBS, stored_v)
            except Exception as e:
                logger.warning(f"Could not persist node-action allowlist: {e}")
                return jsonify({
                    'error': f'Database unavailable, could not save: {e}'
                }), 503
            after = _na_payload()
            _na_audit(before, after, reset=reset)
            return jsonify(after)

        @self.app.route('/api/remediation/run-feed', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def run_remediation_feed():
            """Regenerate the summary (which feeds the queue); async, no notify."""
            def _run():
                try:
                    self.operator._generate_morning_summary()
                except Exception as e:
                    logger.error(f"run-feed failed: {e}", exc_info=True)
            threading.Thread(target=_run, daemon=True, name="run-feed").start()
            return jsonify({'status': 'accepted'}), 202

        @self.app.route('/api/investigations')
        def list_investigations_api():
            """List recent investigations (summary rows). (was feat/investigations-read-api)

            ``?waiting=1`` asks a different question (CFOP-879): the rows
            waiting on a human, whatever their age, newest first. ``limit``
            then caps the rows returned (absent: all of them) and ``total`` is
            how many wait in all, which is the number beside "Inbox". The rail
            and the Inbox used to work this out in the browser from the 80
            newest rows, so a row older than that was never counted.
            """
            try:
                if (request.args.get('waiting') or '').strip().lower() in ('1', 'true', 'yes'):
                    rows, total = self.operator.kb.get_waiting_investigations(
                        limit=request.args.get('limit', type=int))
                    return jsonify({'investigations': rows, 'count': len(rows), 'total': total})
                limit = request.args.get('limit', 50, type=int)
                rows = self.operator.kb.get_recent_investigations(limit=limit)
                return jsonify({'investigations': rows, 'count': len(rows)})
            except Exception as e:
                logger.error(f"Error listing investigations: {e}")
                return jsonify({'error': str(e), 'investigations': []}), 500

        @self.app.route('/api/investigations/<int:investigation_id>')
        def get_investigation_api(investigation_id):
            """Investigation drill-in (full findings) for the console + worklist drawer."""
            try:
                inv = self.operator.kb.get_investigation(investigation_id)
                if not inv:
                    return jsonify({'error': 'not found'}), 404
                # Rendered here rather than in the page so the console's copy
                # of the handoff line is the same string Slack prints (CFOP-73).
                # Copied rather than mutated: the KB row is not ours to grow a
                # field on.
                payload = dict(inv)
                payload['attach_command'] = ATTACH_COMMAND.format(
                    investigation_id=investigation_id)
                return jsonify(payload)
            except Exception as e:
                logger.error(f"get investigation {investigation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/investigations/<int:investigation_id>/explain')
        def explain_investigation_api(investigation_id):
            """How an investigation got to its answer (CFOP-324).

            The trace rows the agent wrote while it ran, oldest first, shaped
            for the drawer's timeline. Same access as the drill-in above: any
            console user. Every value in them was redacted before it was
            stored; nothing here un-redacts anything.

            No rows means one of two things, and the drawer says which:
            ``pruned`` when the investigation started before the retention
            window, ``not_recorded`` when it ran before the recorder did.
            """
            try:
                inv = self.operator.kb.get_investigation(investigation_id)
                if not inv:
                    return jsonify({'error': 'not found'}), 404
                events = self.operator.kb.get_investigation_events(investigation_id) or []
            except Exception as e:
                logger.error(f"explain investigation {investigation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500
            steps = [step for step in (_trace_step(e) for e in events) if step]
            payload = {'investigation_id': investigation_id, 'recorded': bool(steps),
                       'steps': steps}
            if not steps:
                payload['reason'] = _trace_absence(inv.get('started_at'), self._trace_retention_days())
                payload['retention_days'] = self._trace_retention_days()
            return jsonify(payload)

        # Operator triage of an investigation (CFOP-65). Until now the
        # investigations table was append-only from the console's side: the
        # read API returned triage_action/operator_notes but nothing could set
        # them, so an operator who had verified a fix had no way to say so —
        # and an attached cfassist session told a human to use a console
        # control that did not exist.
        #
        # Only 'resolved' and 'ack' are accepted here. 'retry'/'context' need
        # the re-investigation path wired (enqueue_investigation is the live
        # one, not the dead InvestigationQueue table) and 'suppress' needs a
        # reader in the alert path before the button would mean anything.
        _INVESTIGATION_TRIAGE_ACTIONS = ('resolved', 'ack')

        @self.app.route('/api/investigations/<int:investigation_id>/triage', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def triage_investigation_api(investigation_id):
            body = json_object()
            action = str(body.get('action') or '').strip()
            if action not in _INVESTIGATION_TRIAGE_ACTIONS:
                return jsonify({
                    'error': f'action must be one of '
                             f'{", ".join(_INVESTIGATION_TRIAGE_ACTIONS)}'}), 400
            note = str(body.get('note') or '').strip()[:2000] or None
            try:
                # Deliberately NOT passing outcome=, though the KB helper
                # supports it. `outcome` is the agent's own conclusion and it
                # is what find_similar_investigations_hybrid cites as
                # precedent to future triage decisions — overwriting it with
                # an operator verdict would edit the corpus that later
                # classifications reason from. The human's verdict lives in
                # triage_action; the agent's finding stays intact.
                ok = self.operator.kb.update_investigation_triage(
                    investigation_id, action, operator_notes=note)
                if not ok:
                    return jsonify({'error': 'not found'}), 404
                return jsonify(self.operator.kb.get_investigation(investigation_id))
            except Exception as e:
                logger.error(f"triage investigation {investigation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/investigations')
        def investigations_page():
            """Operator console: recent investigations + conclusions."""
            return send_from_directory('ui', 'investigations.html')

        # ---- event runtime alerts (CFOP-215) -------------------------------
        # Every alert the event runtime received and what it decided,
        # including the ones triaged to log_only/notify, suppressed as
        # duplicates or gated as info — none of which become investigations,
        # so until now the console showed none of them. Proxied rather than
        # called from the browser: the runtime's surface takes a service
        # bearer (event_runtime/client.py), and this route sits behind the
        # console's own login like /api/investigations. Parameters pass
        # through untouched; the runtime validates them and refuses unknown
        # ones, so there is one definition of what a query means.
        @self.app.route('/events')
        def events_page():
            """Operator console: every alert the event runtime has seen."""
            return send_from_directory('ui', 'events.html')

        @self.app.route('/api/events')
        def list_events_api():
            params = {key: request.args.get(key, '') for key in request.args}
            return self._event_runtime_reply(lambda client: client.list_alerts(params))

        @self.app.route('/api/events/<alert_id>')
        def get_event_api(alert_id):
            return self._event_runtime_reply(lambda client: client.get_alert(alert_id))

        # ---- cockpit (CFOP-35, ladder CFOP-36) --------------------------
        # Spawn the ephemeral cockpit for an investigation. Server-side rather
        # than "cfassist creates the workload" because the console button
        # (CFOP-59) needs this same path, and because the guards — dedupe,
        # concurrency cap, token mint, audit — must be central rather than
        # re-implemented in every client that grows a spawn button.
        #
        # Admin-gated: this creates a workload and mints a credential. It hands
        # out no shell of its own at any tier — the interactive attach is always
        # the operator's own kubectl or ssh.
        @self.app.route('/api/cockpit/spawn', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def spawn_cockpit():
            body = json_object()
            try:
                investigation_id = int(body.get('investigation_id'))
            except (TypeError, ValueError):
                return jsonify({'error': 'investigation_id is required'}), 400

            try:
                inv = self.operator.kb.get_investigation(investigation_id)
            except Exception as e:
                logger.error(f"cockpit spawn: investigation lookup failed: {e}")
                return jsonify({'error': str(e)}), 500
            if not inv:
                # A cockpit exists to work an investigation. Spawning one for an
                # id that does not exist would produce a session whose first act
                # is to fail fetching its own briefing.
                return jsonify({'error': 'not found'}), 404

            ttl = clamp_ttl(body.get('ttl_seconds'),
                            self._cockpit_spawner().config.ttl_seconds)
            try:
                host, provenance = self._resolve_cockpit_host(investigation_id, inv,
                                                              str(body.get('host') or ''))
                tier, tier_note, node, host = self._choose_cockpit_tier(
                    host, str(body.get('tier') or TIER_AUTO),
                    requested_host=str(body.get('host') or ''))
                logger.info("cockpit for #%s: host=%r (%s) -> %s",
                            investigation_id, host, provenance, tier_note)

                if tier == TIER_POD:
                    # The node lookup is handed on rather than repeated: two
                    # answers to "is this host in the cluster" could differ.
                    result = self._cockpit_spawner().spawn(
                        investigation_id, host=host, ttl_seconds=ttl, node=node)
                else:
                    result = self._cockpit_ladder().spawn(
                        investigation_id, host=host, tier=tier, ttl_seconds=ttl)
            except CockpitSpawnError as e:
                logger.warning(f"cockpit spawn refused for #{investigation_id}: {e}")
                return jsonify({'error': str(e)}), e.status
            except Exception as e:
                logger.error(f"cockpit spawn failed for #{investigation_id}: {e}",
                             exc_info=True)
                return jsonify({'error': str(e)}), 500

            result['host_provenance'] = provenance
            result['tier_note'] = tier_note
            return jsonify(result), 200 if result.get('status') == 'existing' else 201

        # ---- the browser cockpit (CFOP-59) --------------------------------
        # "Open cockpit" from the investigation drawer. The bridge (CFOP-75)
        # carries the bytes; this hands the browser what it needs to reach it:
        # a live session and a credential. The console holds a cookie, the
        # bridge takes an `investigate` bearer in its auth frame, and nothing
        # else turns one into the other.
        #
        # It *is* spawn, plus a ticket, so it is admin-gated for spawn's
        # reasons. And it refuses before spawning anything when the terminal
        # could not be opened afterwards — a session created for a bridge that
        # is off, or for an origin the bridge would reject, is a workload and a
        # credential for nothing. Each refusal carries the attach line, so the
        # drawer can fall back to the copy button rather than to an error.
        @self.app.route('/api/cockpit/<int:investigation_id>/open', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def open_cockpit(investigation_id):
            body = json_object()
            fallback = ATTACH_COMMAND.format(investigation_id=investigation_id)

            def refuse(code: str, reason: str, status: int = 409):
                return jsonify({'error': reason, 'code': code,
                                'attach_command': fallback}), status

            bridge = self._bridge_config()
            if not bridge.enabled:
                return refuse('bridge_disabled',
                              'the cockpit bridge is not enabled on this agent '
                              '(cockpit.bridge_enabled) — attach from a terminal instead')
            origin = self._console_origin()
            if origin not in bridge.allowed_origins:
                return refuse('origin',
                              f"this console's origin ({origin}) is not in "
                              "cockpit.bridge_origins, so the bridge would refuse the "
                              "terminal; add it there")

            try:
                inv = self.operator.kb.get_investigation(investigation_id)
            except Exception as e:
                logger.error(f"cockpit open: investigation lookup failed: {e}")
                return jsonify({'error': str(e)}), 500
            if not inv:
                return jsonify({'error': 'not found'}), 404

            ttl = clamp_ttl(body.get('ttl_seconds'),
                            self._cockpit_spawner().config.ttl_seconds)
            try:
                host, provenance = self._resolve_cockpit_host(
                    investigation_id, inv, str(body.get('host') or ''))
                # The bridge's own reading of "can a pod be served" decides the
                # tier here, in the resolver, and in close — one rule, three
                # callers, so the session the drawer opened is the one the
                # bridge finds and the one kill removes (CFOP-98).
                tier, tier_note, node, target = self._choose_cockpit_tier(
                    host, str(body.get('tier') or TIER_AUTO), pod_serves=bridge.pod_tier,
                    requested_host=str(body.get('host') or ''))
                placement = ''
                if target != host:
                    # The session is not on the machine the investigation named.
                    # `host_provenance` records that for the API; `placement`
                    # is the sentence the drawer puts beside the button, because
                    # what an operator actually reads on success is `tier@host`
                    # — and a host they did not expect, with nothing saying why,
                    # is how someone comes to believe they are on the affected
                    # box.
                    placement = (f"session placed on {target} (cockpit.fallback_host) — "
                                 f"beside the incident, not on it"
                                 + (f"; {host} could not take one" if host
                                    else "; this investigation names no host"))
                    provenance = f"{provenance}; {placement}"
                    host = target
                logger.info("cockpit open for #%s: host=%r (%s) -> %s",
                            investigation_id, host, provenance, tier_note)
                if tier == TIER_POD:
                    if not bridge.pod_tier:
                        reason = self._browser_pod_refusal(
                            host, node, tier_note, requested=str(body.get('tier') or ''),
                            requested_host=str(body.get('host') or ''))
                        logger.warning(f"cockpit open refused for #{investigation_id}: {reason}")
                        return refuse('tier', reason)
                    result = self._cockpit_spawner().spawn(
                        investigation_id, host=host, ttl_seconds=ttl, node=node)
                else:
                    result = self._cockpit_ladder().spawn(
                        investigation_id, host=host, tier=tier, ttl_seconds=ttl)
                ticket = self._mint_bridge_ticket(investigation_id, tier=tier, host=host)
            except CockpitSpawnError as e:
                logger.warning(f"cockpit open refused for #{investigation_id}: {e}")
                return jsonify({'error': str(e), 'attach_command': fallback}), e.status
            except Exception as e:
                logger.error(f"cockpit open failed for #{investigation_id}: {e}",
                             exc_info=True)
                return jsonify({'error': str(e)}), 500

            result['host_provenance'] = provenance
            result['tier_note'] = tier_note
            if placement:
                # Present only when the session moved: an always-there key that
                # is usually empty is a key the page learns to ignore.
                result['placement_note'] = placement
            result['bridge'] = {
                'url': self._bridge_url(bridge, investigation_id),
                'origin': origin,
                'ticket': ticket['secret'],
                'ticket_ttl_seconds': BRIDGE_TICKET_TTL_SECONDS,
                'scope': 'investigate',
            }
            return jsonify(result), 200 if result.get('status') == 'existing' else 201

        # Kill. The janitor removes what has expired; an operator closing a
        # session wants the host clean now and the credential dead now, not
        # at the next sweep. Same removals the sweep makes, applied to one
        # investigation regardless of its deadline, then every token minted
        # for it is revoked.
        @self.app.route('/api/cockpit/<int:investigation_id>/close', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def close_cockpit(investigation_id):
            body = json_object()
            try:
                inv = self.operator.kb.get_investigation(investigation_id)
            except Exception as e:
                logger.error(f"cockpit close: investigation lookup failed: {e}")
                return jsonify({'error': str(e)}), 500
            if not inv:
                return jsonify({'error': 'not found'}), 404
            try:
                host, _provenance = self._resolve_cockpit_host(
                    investigation_id, inv, str(body.get('host') or ''))
                tier, _note, _node, host = self._choose_cockpit_tier(
                    host, TIER_AUTO, pod_serves=self._pod_serves_browser(),
                    requested_host=str(body.get('host') or ''))
            except CockpitSpawnError as e:
                logger.warning(f"cockpit close refused for #{investigation_id}: {e}")
                return jsonify({'error': str(e)}), e.status
            except Exception as e:
                logger.error(f"cockpit close failed for #{investigation_id}: {e}",
                             exc_info=True)
                return jsonify({'error': str(e)}), 500

            # A pod cockpit is a Job, not a host artifact: deleting it (the
            # grant the ladder's own spawn already holds) tears down the pod
            # and GCs its token Secret, where ladder.destroy() would SSH the
            # node, find nothing, and revoke the Secret out from under a Job
            # left running. Kill is one thing across tiers or it is not kill
            # — which is also why the Job goes *whatever* tier was derived: a
            # terminal-side `attach --spawn` may have put a pod on the same
            # node under the CLI's rule while the drawer's session sits on the
            # host.
            #
            # Two control planes, each tried whatever happened to the other.
            # The cockpit is used *during* incidents — a k3s API that is down
            # must not leave a host session alive until its TTL, and an
            # unreachable host must not leave a Job running; and the tokens
            # are revoked either way, so at worst compute outlives nothing
            # that can still authenticate. The response carries what was
            # removed and what could not be, and the status of the failure.
            removals = [('pod', lambda: self._cockpit_spawner().destroy(investigation_id))]
            if tier != TIER_POD:
                removals.append(('host', lambda: self._cockpit_ladder().destroy(
                    investigation_id, host=host)))
            # And the fallback, whatever the derived tier says — for the same
            # reason the Job goes whatever it says. The tier decision agrees
            # with itself given the same probe, not with the session that was
            # opened, and the probe is exactly what changes underneath it: the
            # Pi was down when the drawer landed the shell on the control node,
            # and by the time anyone hits kill the Pi is often back. Then close
            # would ssh the Pi, find nothing, and leave a login shell running
            # until its TTL — the leak this whole route exists to prevent
            # (CFOP-177).
            ladder = self._cockpit_ladder()
            fallback = (ladder.config.fallback_host or '').strip()
            if (fallback and fallback != host and fallback in ladder.config.hosts
                    and not self._pod_serves_browser()):
                removals.append(('fallback', lambda: ladder.destroy(
                    investigation_id, host=fallback)))
            removed, errors = [], []
            for side, remove in removals:
                try:
                    removed = removed + remove()
                except CockpitSpawnError as e:
                    logger.warning(f"cockpit close: {side} removal for #{investigation_id} "
                                   f"failed: {e}")
                    errors.append({'side': side, 'error': str(e), 'status': e.status})
                except Exception as e:
                    logger.error(f"cockpit close: {side} removal for #{investigation_id} "
                                 f"failed: {e}", exc_info=True)
                    errors.append({'side': side, 'error': str(e), 'status': 500})
            revoked = self._revoke_cockpit_tokens(investigation_id)
            self.record_bridge_event(event='killed', actor=_actor(),
                                     investigation_id=investigation_id, host=host,
                                     session_name=(removed[0]['name'] if removed else None))
            result = {'status': 'closed' if not errors else 'partial', 'host': host,
                      'removed': removed, 'tokens_revoked': revoked}
            if errors:
                result['errors'] = errors
                result['error'] = ('; '.join(f"{e['side']}: {e['error']}" for e in errors)
                                   + f" — tokens revoked ({revoked}); "
                                   + (f"removed {', '.join(r['name'] for r in removed)}"
                                      if removed else "nothing else removed"))
                return jsonify(result), max(e['status'] for e in errors)
            return jsonify(result), 200

        # ---- cockpit write-back (CFOP-37) --------------------------------
        # What a human and an agent worked out in a cockpit, coming back from
        # the session that is about to be destroyed. "Compute disposable, state
        # central" only holds if the state actually arrives.
        #
        # Scope, not role: this is written by the SESSION, using the
        # per-investigation token minted for it (CFOP-32, `investigate` scope)
        # — the same scope POST /api/learnings already takes. Gating on admin
        # would mean the credential that dies with the session cannot record
        # what the session learned, which is the one thing it exists to do.
        _SESSION_OUTCOMES = ('resolved', 'mitigated', 'diagnosed',
                             'no_change', 'inconclusive', 'escalated')

        @self.app.route('/api/investigations/<int:investigation_id>/session',
                        methods=['POST'])
        @require_token_scope('investigate')
        def record_cockpit_session(investigation_id):
            """Append one cockpit session to an investigation.

            Deliberately an *append*, never an edit of ``findings``: that field
            is the corpus later triage decisions reason from, and the rule that
            the agent's finding stays intact while a human's verdict lives
            elsewhere is already recorded on the triage endpoint below. A
            session summary is a human verdict by another name.
            """
            body = json_object()
            summary = str(body.get('summary') or '').strip()
            if not summary:
                # A session record with no summary is a row that says a human
                # was here and nothing about what they found — worse than
                # nothing, because it looks like write-back working.
                return jsonify({'error': 'summary is required'}), 400

            outcome = str(body.get('outcome') or 'inconclusive').strip().lower()
            if outcome not in _SESSION_OUTCOMES:
                return jsonify({
                    'error': f"outcome must be one of {', '.join(_SESSION_OUTCOMES)}"}), 400

            try:
                inv = self.operator.kb.get_investigation(investigation_id)
            except Exception as e:
                logger.error(f"cockpit session: investigation lookup failed: {e}")
                return jsonify({'error': str(e)}), 500
            if not inv:
                return jsonify({'error': 'not found'}), 404

            detail = {
                'tier': str(body.get('tier') or '')[:32],
                'host': str(body.get('host') or '')[:64],
                'duration_seconds': _positive_int(body.get('duration_seconds')),
                'exchanges': _positive_int(body.get('exchanges')),
                'commands': [str(c).strip()[:300] for c in (body.get('commands') or [])
                             if str(c).strip()][:20],
                'learning_id': _positive_int(body.get('learning_id')) or None,
                'model': str(body.get('model') or '')[:120],
            }
            # A summary the client could not distil is stored as the raw tail,
            # marked. Losing it would throw away the only record of the session;
            # presenting it as a summary would be a lie about its quality.
            degraded = bool(body.get('degraded'))
            actor = _actor() or 'unknown'

            try:
                self.operator.kb.record_cockpit_session(
                    investigation_id,
                    summary=summary[:20000],
                    outcome=outcome,
                    actor=actor[:255],
                    detail=detail,
                    degraded=degraded,
                )
            except Exception as e:
                logger.error(f"cockpit session write-back for #{investigation_id} failed: {e}")
                return jsonify({'error': str(e)}), 500

            # The audit half of the issue's "who attached, scope, tier,
            # duration, outcome". It lands here rather than in changerecord:
            # that service's Intent is an approval workflow for a proposed
            # change (remediation_id, commands, executor image), and a session
            # is none of those — it already happened and needed no approval.
            # CFOP-32 already writes mint/revoke here with actor, investigation
            # and scopes; CFOP-36 added tier and host. This closes the row.
            store = getattr(self, 'auth_store', None)
            if store is not None:
                store.record(EVENT_COCKPIT_SESSION, actor=actor,
                             target=f"investigation:{investigation_id}",
                             source_ip=request.remote_addr,
                             investigation_id=investigation_id, outcome=outcome,
                             tier=detail['tier'], host=detail['host'],
                             duration_seconds=detail['duration_seconds'],
                             learning_id=detail['learning_id'], degraded=degraded)

            logger.info("cockpit session recorded on #%s by %s (%s, tier=%s, %ss)",
                        investigation_id, actor, outcome, detail['tier'] or '-',
                        detail['duration_seconds'])
            return jsonify({'investigation_id': investigation_id,
                            'outcome': outcome, 'degraded': degraded}), 201

        @self.app.route('/api/kb/search')
        def kb_search():
            """Thin KB search for the MCP facade (search_knowledge tool).

            Hybrid (vector + FTS) when the embedding service is up, FTS-only
            otherwise — same fallback ladder the OODA loop uses. Kept as an
            HTTP route so the MCP server never imports knowledge_base
            (facade rule: no DB/embedding deps outside the agent).
            """
            q = (request.args.get('q') or '').strip()
            if not q:
                return jsonify({'error': 'query parameter q is required'}), 400
            limit = min(request.args.get('limit', 5, type=int), 25)
            try:
                query_embedding = None
                try:
                    if self.operator.embeddings.is_available():
                        query_embedding = self.operator.embeddings.generate_embedding(q)
                except Exception as e:
                    logger.warning(f"Query embedding failed, falling back to FTS search: {e}")
                if query_embedding:
                    results = self.operator.kb._kb.find_learnings_hybrid(
                        query_text=q, query_embedding=query_embedding, limit=limit)
                    mode = 'hybrid'
                else:
                    results = self.operator.kb.find_learnings(query=q, limit=limit)
                    mode = 'fts'
                return jsonify({'query': q, 'mode': mode,
                                'results': results, 'count': len(results)})
            except Exception as e:
                logger.error(f"KB search failed: {e}")
                return jsonify({'error': str(e), 'results': []}), 500

        @self.app.route('/api/learnings', methods=['POST'])
        @require_token_scope('investigate')
        def create_learning():
            """Write seam for out-of-process components (CFOP-47).

            The discovery pass — and later the cockpit write-back (CFOP-37) —
            seed learnings through here rather than touching the DB: the KB
            schema stays private to the monolith and token scopes stay the
            security model. Provenance (source / inferred / confidence) is
            folded into tags rather than new columns, so nothing needs a
            migration and the stamps are searchable.

            applies_when is required: store_learning() auto-deprecates a
            learning without a trigger condition (retrieval can never match
            it), so accepting one would report success while seeding nothing.
            """
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return jsonify({'error': 'JSON object body required'}), 400
            missing = [f for f in ('learning_type', 'title', 'description', 'applies_when')
                       if not str(body.get(f) or '').strip()]
            if missing:
                return jsonify({'error': f"missing required fields: {', '.join(missing)}"}), 400
            allowed_types = ('pattern', 'solution', 'root_cause', 'antipattern', 'insight')
            learning_type = str(body['learning_type']).strip()
            if learning_type not in allowed_types:
                return jsonify({'error': f"learning_type must be one of {allowed_types}"}), 400

            tags = [str(t).strip() for t in (body.get('tags') or [])
                    if isinstance(t, (str, int, float)) and str(t).strip()][:20]
            source = str(body.get('source') or '').strip()
            if source:
                tags.append(f'source:{source[:50]}')
            if body.get('inferred'):
                tags.append('inferred')
            confidence = body.get('confidence')
            if isinstance(confidence, (int, float)) and 0 <= confidence <= 1:
                tags.append(f'confidence:{confidence:.2f}')

            try:
                learning_id = self.operator.kb.store_learning({
                    'learning_type': learning_type,
                    'title': str(body['title']).strip()[:500],
                    'description': str(body['description']).strip()[:20000],
                    'applies_when': str(body['applies_when']).strip()[:5000],
                    'solution_steps': body.get('solution_steps'),
                    'services': [str(s).strip() for s in (body.get('services') or [])
                                 if str(s).strip()][:20],
                    'tags': tags,
                    'category': (str(body['category']).strip()[:100]
                                 if body.get('category') else None),
                })
            except Exception as e:
                logger.error(f"store learning failed: {e}")
                return jsonify({'error': str(e)}), 500
            if not learning_id or learning_id < 0:
                # The buffered KB returns -1 when the DB is unreachable; that is
                # an outage, and 201 here would vanish the learning silently.
                return jsonify({'error': 'knowledge base unavailable'}), 503
            return jsonify({'id': learning_id, 'tags': tags}), 201

        @self.app.route('/api/learnings/<int:learning_id>', methods=['DELETE'])
        @require_role(ROLE_ADMIN)
        def delete_learning(learning_id):
            """Retire one learning (soft: deprecate, reversible in the DB).

            The reviewability contract for discovery-seeded learnings — wrong
            inferred context must be individually removable, because it feeds
            every future investigation's orient phase.
            """
            try:
                ok = self.operator.kb.deprecate_learning(learning_id)
            except Exception as e:
                logger.error(f"deprecate learning {learning_id} failed: {e}")
                return jsonify({'error': str(e)}), 500
            if not ok:
                return jsonify({'error': 'not found'}), 404
            return jsonify({'id': learning_id, 'deprecated': True})

        @self.app.route('/api/sweep-reports')
        def sweep_reports():
            """Get recent sweep reports."""
            try:
                limit = request.args.get('limit', 20, type=int)
                reports = self.operator.kb.get_recent_sweep_reports(limit=limit)
                return jsonify({'reports': reports})
            except Exception as e:
                logger.error(f"Error fetching sweep reports: {e}")
                return jsonify({'error': str(e), 'reports': []}), 500

        # Findings API
        @self.app.route('/api/findings')
        def list_findings():
            """List recent findings across sweep reports.

            Query params:
                limit: max reports to scan (default 10)
                status: filter by status (e.g., 'new', 'resolved')
            """
            try:
                limit = request.args.get('limit', 10, type=int)
                status_filter = request.args.get('status')
                reports = self.operator.kb.get_recent_sweep_reports(limit=limit)
                findings = []
                for report in reports:
                    for i, f in enumerate(report.get('findings', [])):
                        f_status = f.get('status', 'new')
                        if status_filter and f_status != status_filter:
                            continue
                        findings.append({
                            'report_id': report['id'],
                            'finding_index': i,
                            'swept_at': report['swept_at'],
                            'status': f_status,
                            'severity': f.get('severity', 'unknown'),
                            'finding': f.get('finding', ''),
                            'evidence': f.get('evidence', ''),
                            'resolution': f.get('resolution', ''),
                        })
                return jsonify({'findings': findings, 'count': len(findings)})
            except Exception as e:
                logger.error(f"Error fetching findings: {e}")
                return jsonify({'error': str(e)}), 500

        # Borderline — it edits a finding's triage state, not the fleet. Gated
        # anyway because marking a finding resolved or false_positive is what
        # stops it being fed to the remediation queue, so it silently decides
        # what the system will and will not act on.
        @self.app.route('/api/findings/<int:report_id>/<int:finding_index>', methods=['PATCH'])
        @require_role(ROLE_ADMIN)
        def update_finding(report_id, finding_index):
            """Update a finding's status and resolution.

            JSON body:
                status: 'resolved', 'acknowledged', 'investigating', 'false_positive'
                resolution: free-text description of what was done
            """
            try:
                data = request.json or {}
                status = data.get('status')
                resolution = data.get('resolution', '')

                if not status:
                    return jsonify({'error': 'status is required'}), 400

                valid_statuses = ('resolved', 'acknowledged', 'investigating', 'false_positive')
                if status not in valid_statuses:
                    return jsonify({'error': f'status must be one of: {", ".join(valid_statuses)}'}), 400

                finding_id = data.get('finding_id', '')
                ok = self.operator.kb.update_sweep_finding(
                    report_id, finding_index=finding_index, status=status,
                    resolution=resolution, finding_id=finding_id
                )
                if not ok:
                    return jsonify({'error': 'Finding not found'}), 404

                ref = finding_id or finding_index
                return jsonify({'success': True, 'report_id': report_id, 'finding': ref, 'status': status})
            except Exception as e:
                logger.error(f"Error updating finding: {e}")
                return jsonify({'error': str(e)}), 500

        # Ollama Pool status API
        @self.app.route('/api/pool/status')
        def pool_status():
            """Get Ollama pool status (instances, health, availability)."""
            if not hasattr(self.operator, 'ollama_pool') or not self.operator.ollama_pool:
                return jsonify({'error': 'Ollama pool not configured', 'instances': [], 'total': 0, 'healthy': 0, 'available': 0})
            return jsonify(self.operator.ollama_pool.status())

        @self.app.route('/api/pool/instance', methods=['POST'])
        @require_role(ROLE_ADMIN)
        def toggle_pool_instance():
            """Enable or disable an Ollama pool instance."""
            if not hasattr(self.operator, 'ollama_pool') or not self.operator.ollama_pool:
                return jsonify({'error': 'Ollama pool not configured'}), 400
            data = request.json
            name = data.get('name', '')
            enabled = data.get('enabled', True)
            ok = self.operator.ollama_pool.set_enabled(name, enabled)
            if not ok:
                return jsonify({'error': f'Instance {name} not found'}), 404
            return jsonify(self.operator.ollama_pool.status())

    # ---- cockpit (CFOP-35) ----------------------------------------------

    def _cockpit_spawner(self) -> CockpitSpawner:
        """The cockpit Job launcher, built once from the agent's config.

        Lazy rather than built in ``__init__`` so an install with no cockpit
        image configured pays nothing for it, and so tests can substitute a
        spawner with an injected kubectl runner before the first call.
        """
        spawner = getattr(self, '_cockpit', None)
        if spawner is None:
            spawner = CockpitSpawner(
                build_cockpit_config(getattr(self.operator, 'config', None)),
                token_minter=self._mint_cockpit_token,
                token_revoker=self._revoke_cockpit_token,
            )
            self._cockpit = spawner
        return spawner

    def _cockpit_ladder(self) -> HostCockpitSpawner:
        """Tiers 2/3 of the cockpit ladder, built once from the agent's config.

        Lazy for the same reason the tier-1 spawner is: an install with no SSH
        inventory never builds one, and a test can substitute a spawner with an
        injected ssh runner before the first call.
        """
        ladder = getattr(self, '_ladder', None)
        if ladder is None:
            ladder = HostCockpitSpawner(
                build_ladder_config(getattr(self.operator, 'config', None),
                                    self._cockpit_spawner().config),
                token_minter=self._mint_cockpit_token,
                token_revoker=self._revoke_cockpit_token,
            )
            self._ladder = ladder
        return ladder

    def _resolve_cockpit_host(self, investigation_id: int, inv: Dict[str, Any],
                              requested: str) -> tuple:
        """Which machine the incident is on.

        Explicitly *not* ``inv['host_id']`` — see ``resolve_target_host``, which
        documents why that field reads like the answer and is not one.
        """
        try:
            rows = self.operator.kb.list_remediations_for_investigation(investigation_id)
        except Exception as e:
            # A queue that cannot be read costs precision, not the spawn: the
            # trigger text and the caller's own --host are still there.
            logger.warning(f"cockpit: remediation lookup for #{investigation_id} failed: {e}")
            rows = []
        return resolve_target_host(
            requested=requested,
            remediation_hosts=[str(r.get('host_id') or '') for r in rows],
            investigation=inv,
            known_hosts=self._cockpit_ladder().known_host_names(),
        )

    def _choose_cockpit_tier(self, host: str, requested: str, *,
                             pod_serves: bool = True,
                             requested_host: str = "") -> tuple:
        """Ladder decision. Returns ``(tier, note, node, host)`` — the node
        lookup comes back with it so the tier-1 spawn can reuse it instead of
        asking the cluster the same question a second time, and the host
        because the decision may *move* it (see the fallback below): the
        session's target and its tier are one answer, and callers that derived
        the host separately would otherwise spawn on one machine and look for
        the session on another.

        ``pod_serves=False`` is the browser cockpit's reading (CFOP-98): with
        Phase B off the bridge cannot open a terminal into a pod, so for it a
        pod is a refusal, not a rung. Under ``auto`` a host that is *both* a
        cluster node and an ``infrastructure.hosts`` entry — most of a homelab
        fleet, and every Pi in this one — is then probed and takes a host tier,
        exactly what ``--tier host`` would have asked for from a terminal. The
        alternative was a drawer that refused nearly every investigation and
        blamed the cluster (#2302, raspberrypi2). A node with no inventory
        entry still resolves to pod, because there is nowhere else to go, and
        the route says that instead. An explicit ``requested`` tier is
        honoured as before.

        The ssh probe runs when it can change the answer, which is two cases:

        * the host is not a cluster node, so a pod is not where the session
          belongs; or
        * a host tier was *explicitly asked for*. Most of this fleet is both —
          a Kubernetes node and an entry in ``infrastructure.hosts`` — and for
          those, "give me a shell on the machine, not a pod scheduled onto it"
          is a real and frequent request. raspberrypi4 is the clearest case: it
          drives a physical kiosk, and a pod on that node cannot see the
          session, the display or the USB devices the incident is about.
          Without this branch the probe never ran for such a host, so
          ``choose_tier`` had no capabilities to honour the request with and
          refused it — correct on the evidence it had, and useless.

        Auto is deliberately unchanged: a cluster node still resolves to tier 1
        without an ssh round trip. The operator asks for the host when they
        want the host.

        Last rung, for the browser only: when all of that still lands on a pod
        the bridge cannot serve, ``cockpit.fallback_host`` moves the session to
        a control host rather than refusing (CFOP-177). See
        ``_cockpit_fallback``.
        """
        ladder = self._cockpit_ladder()
        node = self._cockpit_spawner().get_node(host) if host else None
        wants = (requested or "").strip().lower()
        wants_host_tier = wants not in ("", TIER_AUTO, TIER_POD)
        in_inventory = bool(host) and host in ladder.config.hosts
        # The browser's auto: a node that is also an ssh host is a host,
        # because the pod the cluster rule would pick cannot be served.
        node_as_host = (not pod_serves and not wants_host_tier and wants != TIER_POD
                        and node is not None and in_inventory)
        caps = None
        if in_inventory and (node is None or wants_host_tier or node_as_host):
            # refresh on an explicit request: --tier is what an operator reaches
            # for after changing something on the host.
            caps = ladder.probe(host, refresh=wants_host_tier)
        tier, note = choose_tier(caps, requested=requested,
                                 is_cluster_node=node is not None and not node_as_host,
                                 has_host=bool(host), allow_sudo=ladder.config.allow_sudo)
        if node_as_host and tier != TIER_POD:
            note += (" — a cluster node too, taken as a host because the browser "
                     "cockpit cannot serve a pod (cockpit.bridge_pod_tier is off)")
        if tier == TIER_POD and not pod_serves:
            fallback = self._cockpit_fallback(host, note, requested=wants,
                                              requested_host=requested_host)
            if fallback is not None:
                return fallback
        return tier, note, node, host

    def _cockpit_fallback(self, host: str, pod_note: str, *, requested: str,
                          requested_host: str):
        """Where a browser cockpit goes when the affected machine cannot have
        one — ``(tier, note, None, fallback_host)`` — or None to keep the
        refusal. CFOP-177.

        Every path into here ends, without it, in a drawer with no terminal:
        no host resolved (the live case — #2397/#2398/#2399 all read
        ``host=''``), a name with no inventory entry, or a probe that failed.
        A pod would be no nearer the incident than a control host in any of
        them — with no host resolved tier 1 is literally "somewhere in the
        cluster" — and it is the weaker session: no host journal, no ssh
        onward, and a read-only service account. So one rule covers all three
        rather than a special case per reason.

        Two things it must not do:

        * **Answer a different question than the one asked.** An explicit
          ``tier`` or ``host`` in the request is honoured or refused on its own
          terms; someone who typed ``--tier pod`` is not handed a shell on
          another machine.
        * **Look like a session on the affected box.** The note names the
          fallback, says it is beside the incident rather than on it, and
          carries the pod note that explains why the real target was not used.

        No default host and no guess from ``role: primary|master``: the
        machine a shell lands on is not something to infer (CFOP-154), and a
        role-derived one would move when someone edited a role for an
        unrelated reason.
        """
        if requested not in ("", TIER_AUTO) or (requested_host or "").strip():
            return None
        ladder = self._cockpit_ladder()
        fallback = (ladder.config.fallback_host or "").strip()
        if not fallback or fallback == host or fallback not in ladder.config.hosts:
            return None
        # is_cluster_node=False on purpose: the fallback is wanted *as a host*,
        # and it is a control node in every install that sets one — asking the
        # cluster would send it straight back to the pod this exists to avoid.
        tier, note = choose_tier(ladder.probe(fallback), requested=TIER_AUTO,
                                 is_cluster_node=False, has_host=True,
                                 allow_sudo=ladder.config.allow_sudo)
        if tier == TIER_POD:
            # The fallback itself cannot hold a session. Refusing with the
            # original note beats landing somewhere nobody named.
            return None
        # The pod note explains the *rung*, never the machine ("the affected
        # host is a schedulable cluster node"), so the host goes in here: which
        # box was refused is the first thing an operator reading a session on a
        # different one wants to know.
        where = f"for {host}, " if host else ""
        note += (f" — on {fallback} (cockpit.fallback_host), beside the incident rather "
                 f"than on it: {where}{pod_note}, and the browser cockpit cannot serve "
                 f"a pod (cockpit.bridge_pod_tier is off)")
        return tier, note, None, fallback

    def _pod_serves_browser(self) -> bool:
        """Whether a pod cockpit is something the browser could be handed.

        True when the bridge is off, or not in the image at all: with no
        browser cockpit there is no browser reading, and the CLI's rule (a
        node is a pod) is the only one that exists — so a close on that
        install stays the Job delete it always was, with no ssh round trip in
        front of it. Otherwise Phase B's flag.
        """
        try:
            bridge = self._bridge_config()
        except Exception:
            return True
        return (not bridge.enabled) or bool(bridge.pod_tier)

    def _browser_pod_refusal(self, host: str, node, tier_note: str, *,
                             requested: str = "", requested_host: str = "") -> str:
        """Why the drawer cannot open this one, and what to do — the reason
        names the actual gap (no host, no inventory entry, a failed probe, or
        a pod asked for by name) rather than "in the cluster", which for a Pi
        that is both a node and a host was true and useless (CFOP-98)."""
        tail = ("; the browser terminal serves the host tiers only unless "
                "cockpit.bridge_pod_tier is on (and the chart grants pods/attach)")
        if (requested or "").strip().lower() == TIER_POD:
            # Not a failure to get a host tier: the caller asked for the pod.
            where = f" for {host}" if host else ""
            return (f"tier pod was requested{where}, and cockpit.bridge_pod_tier is off"
                    + tail + " — drop the tier to get a host cockpit, or use "
                    "cfassist attach --spawn --tier pod from a terminal")
        # Everything below is a case the fallback was offered and declined, so
        # each one says why there was no control host to go to instead. Without
        # that the operator reads "turn on the pod flag" as the only way out,
        # which is the expensive one (a chart grant and a restart) and the
        # weaker terminal.
        if not host:
            return ("no affected host could be resolved from this investigation, so "
                    "its cockpit would be a pod somewhere in the cluster" + tail +
                    self._fallback_hint(requested_host) +
                    " — or use cfassist attach --spawn --host <name> from a terminal")
        if host not in self._cockpit_ladder().config.hosts:
            what = "a cluster node" if node is not None else "a name"
            return (f"{host} is {what} with no infrastructure.hosts entry, so the only "
                    f"cockpit for it is a pod" + tail + self._fallback_hint(requested_host) +
                    f" — or add {host} to infrastructure.hosts, or use "
                    f"cfassist attach --spawn")
        return (f"{host} could not be given a host-tier cockpit ({tier_note})" + tail +
                self._fallback_hint(requested_host) +
                " — or use cfassist attach --spawn --tier pod from a terminal")

    def _fallback_hint(self, requested_host: str = "") -> str:
        """Why ``cockpit.fallback_host`` did not rescue this one (CFOP-177).

        Four states, because they need four different next actions: nobody
        named a control host, the caller named a host so the fallback was never
        consulted, the one named is not in the inventory, or it is and could
        not take a session either. The order matters — only the last of those
        may probe, and it reads an answer this same request has already cached.
        """
        ladder = self._cockpit_ladder()
        name = (ladder.config.fallback_host or "").strip()
        if not name:
            return ("; naming a control host in cockpit.fallback_host would put the "
                    "shell there instead of refusing")
        if (requested_host or "").strip():
            return (f"; cockpit.fallback_host ({name}) was not used because this request "
                    f"named a host — drop it to let the drawer fall back")
        if name not in ladder.config.hosts:
            return (f"; cockpit.fallback_host is {name}, which has no "
                    f"infrastructure.hosts entry, so there was nowhere to fall back to")
        # Warm from the fallback attempt earlier in this same request.
        why = ladder.probe(name).error or "no host tier is available on it"
        return f"; cockpit.fallback_host ({name}) could not take the session either ({why})"

    # ---- the browser bridge's server-side half (CFOP-75) -----------------

    def resolve_cockpit_session(self, investigation_id: int) -> Optional[Dict[str, Any]]:
        """Coordinates of the live cockpit for an investigation, or None.

        Host and tier are re-derived here exactly the way ``/api/cockpit/spawn``
        derives them, rather than being taken from the caller. A client-supplied
        host would let anyone holding a token aim a terminal at any machine in
        the inventory — the bridge authenticates *a person*, not *a target*.

        A tier-1 investigation is looked up through the pod spawner when the
        bridge serves that tier (Phase B); otherwise it comes back as a stub
        carrying only the tier, which the bridge refuses by name — and "this one
        is a pod, turn on the flag" is a more useful thing to read than "no
        session".

        Re-deriving agrees with the *decision* open made, not with the session
        it created, and those part company the moment the probe underneath them
        changes: a shell landed on ``cockpit.fallback_host`` because the Pi was
        down, and once the Pi answers again this would look for it there and
        close the operator's terminal with 4404. So when the derived host has
        no session, the fallback is asked too (CFOP-177).
        """
        inv = self.operator.kb.get_investigation(investigation_id)
        if not inv:
            return None
        host, _provenance = self._resolve_cockpit_host(investigation_id, inv, '')
        pod_serves = self._bridge_config().pod_tier
        tier, _note, _node, host = self._choose_cockpit_tier(host, TIER_AUTO,
                                                             pod_serves=pod_serves)
        if tier == TIER_POD:
            if not pod_serves:
                return {'tier': TIER_POD, 'host': host,
                        'investigation_id': investigation_id}
            return self._cockpit_spawner().live_session(investigation_id)
        ladder = self._cockpit_ladder()
        live = ladder.live_session(investigation_id, host=host)
        fallback = (ladder.config.fallback_host or '').strip()
        if live is None and fallback and fallback != host and fallback in ladder.config.hosts:
            # Nothing on the derived host is not "no cockpit": it is also what
            # a recovered Pi looks like when the shell is on the control node.
            # An unreachable derived host still raises from the call above, and
            # deliberately — that case cannot have gone to the fallback, since
            # the tier decision would have sent it there itself.
            live = ladder.live_session(investigation_id, host=fallback)
        return live

    def verify_bridge_token(self, presented: str):
        """The same token check every other caller gets, or None with no store.

        No store means auth is disabled, which is a local-development posture —
        and a development posture must not silently become "anyone may open a
        terminal on a production host". Refusing here is the safe direction.
        """
        store = getattr(self, 'auth_store', None)
        if store is None:
            return None
        identity = store.verify_token(presented)
        # A bridge ticket is spent by being verified. It was minted for this
        # one handshake (see /api/cockpit/<id>/open), so once the bridge has
        # its answer the credential has no further purpose — and a page that
        # somehow kept it holds nothing. The session token is not a ticket
        # and is left alone: it is what the session on the host authenticates
        # with, for as long as the session lives.
        if (identity is not None and identity.token_id
                and _BRIDGE_TICKET_LABEL_RE.match(str(identity.label or ''))):
            try:
                row = store.revoke_token(identity.token_id, actor=identity.label)
                store.record(EVENT_TOKEN_REVOKED, actor=identity.label,
                             target=row['token_prefix'], source_ip=None,
                             token_id=row['id'], label=row['label'],
                             cockpit=True, bridge=True, spent=True)
            except Exception as e:
                logger.warning(f"cockpit bridge ticket could not be spent: {e}")
        return identity

    # ---- the browser cockpit's console half (CFOP-59) --------------------

    def _bridge_config(self):
        """The bridge's own reading of the ``cockpit:`` block, so the console
        refuses on exactly the facts the listener would. Imported here rather
        than at module load: cockpit.bridge is optional in the image."""
        from cockpit.bridge import build_bridge_config
        return build_bridge_config(getattr(self.operator, 'config', None))

    @staticmethod
    def _console_origin() -> str:
        """Where this request's page lives, in the bridge's normalised form.

        The Origin header when the browser sent one; otherwise the scheme and
        host the page was served from, which is the same value for a
        same-origin fetch. Checked against ``bridge_origins`` *here* so the
        operator reads "add http://x:8083 to bridge_origins" from the console,
        instead of a 4403 from a websocket that never says which origin it saw.
        """
        from cockpit.bridge import normalize_origin
        return normalize_origin(request.headers.get('Origin')
                                or f"{request.scheme}://{request.host}")

    @staticmethod
    def _bridge_url(bridge, investigation_id: int) -> str:
        """The websocket the page should open.

        Computed here rather than in the page: the agent is hostNetwork, so
        the bridge answers on the console's own host at its own port, and the
        console knows both. ``ws`` because the console is served over plain
        HTTP on the LAN; ``wss`` follows an https console.
        """
        host = request.host
        if host.startswith('['):
            host = host.split(']', 1)[0] + ']'
        else:
            host = host.rsplit(':', 1)[0]
        scheme = 'wss' if request.scheme == 'https' else 'ws'
        return f"{scheme}://{host}:{bridge.port}/cockpit/{int(investigation_id)}"

    def _mint_bridge_ticket(self, investigation_id: int, *, tier: str = "",
                            host: str = "") -> Dict[str, Any]:
        """A credential for one handshake, through the same mint as every
        other token — one more caller of it, not a second way to create
        credentials. ``investigate`` scope: what the bridge requires, and
        what `cfassist attach` mints, so a browser terminal is no more reach
        than a terminal one."""
        store = getattr(self, 'auth_store', None)
        if store is None:
            raise CockpitSpawnError(
                'the token store is unavailable, so no bridge ticket can be minted', 503)
        label = COCKPIT_BRIDGE_TICKET_LABEL.format(investigation_id=investigation_id)
        try:
            row, secret = store.create_token(
                label, ['investigate'],
                created_by=_caller_user_id(),
                creator_role=_effective_role() or ROLE_MEMBER,
                ttl_seconds=BRIDGE_TICKET_TTL_SECONDS,
            )
        except AuthError as e:
            raise CockpitSpawnError(str(e), 400)
        except Exception as e:
            logger.error(f"bridge ticket mint failed: {e}", exc_info=True)
            raise CockpitSpawnError('authentication backend unavailable', 503)
        store.record(EVENT_TOKEN_CREATED, actor=_actor(), target=row['token_prefix'],
                     source_ip=request.remote_addr, token_id=row['id'],
                     label=row['label'], scopes=row['scopes'],
                     investigation_id=investigation_id,
                     ttl_seconds=BRIDGE_TICKET_TTL_SECONDS,
                     cockpit=True, bridge=True, tier=tier, host=host)
        return {'id': row['id'], 'prefix': row['token_prefix'], 'secret': secret}

    def _revoke_cockpit_tokens(self, investigation_id: int) -> int:
        """Every active token minted for this investigation's cockpit — the
        session token on the host and any ticket not yet spent. Returns how
        many were revoked. "The token dead" is the half of a kill the host
        cannot do for itself."""
        store = getattr(self, 'auth_store', None)
        if store is None:
            return 0
        labels = {COCKPIT_SESSION_TOKEN_LABEL.format(investigation_id=investigation_id),
                  COCKPIT_BRIDGE_TICKET_LABEL.format(investigation_id=investigation_id)}
        revoked = 0
        for token in store.list_tokens():
            if token.get('label') in labels and token.get('status') == 'active':
                self._revoke_cockpit_token(int(token['id']))
                revoked += 1
        return revoked

    def record_bridge_event(self, *, event: str, actor: str, investigation_id=None,
                            tier=None, host=None, session_name=None) -> None:
        """Audit a terminal opening and closing.

        Opening a shell on a production host is exactly what someone asks about
        afterwards, and 'who' plus 'which machine' is the answer. Source IP is
        absent on purpose rather than by omission: this runs off the Flask
        request context, so there is no `request.remote_addr` to read, and a
        wrong one would be worse than none.
        """
        store = getattr(self, 'auth_store', None)
        if store is None:
            return
        try:
            store.record(EVENT_COCKPIT_BRIDGE, actor=actor,
                         target=f"investigation:{investigation_id}",
                         source_ip=None, investigation_id=investigation_id,
                         phase=event, tier=tier, host=host,
                         session_name=session_name)
        except Exception as e:
            logger.warning(f"cockpit bridge audit failed: {e}")

    def _trace_retention_days(self) -> int:
        """The agent's ``investigations.trace_retention_days`` (CFOP-324)."""
        fn = getattr(self.operator, '_trace_retention_days', None)
        try:
            return int(fn()) if callable(fn) else 30
        except Exception:
            return 30

    def reap_cockpits(self) -> int:
        """Janitor entry point for the agent's worker loop (CFOP-36).

        Kubernetes reaps tier 1 for free (activeDeadlineSeconds plus ownership
        GC); nothing reaps a container or a /tmp directory on a Pi, and the
        session that leaked is by definition the one whose operator's laptop
        went away. Returns how many artifacts were removed.
        """
        try:
            return len(self._cockpit_ladder().reap())
        except Exception as e:
            logger.warning(f"cockpit janitor sweep failed: {e}")
            return 0

    def _mint_cockpit_token(self, investigation_id: int, ttl_seconds: int, *,
                            tier: str = TIER_POD, host: str = "") -> Dict[str, Any]:
        """Mint the pod's credential through the CFOP-32 session-token path.

        Same store call, same role ceiling and same audit event as
        ``POST /api/auth/tokens`` — the cockpit is one more caller of that
        mint, not a second way to create credentials. ``investigate`` scope
        only: the cockpit reads, and the write path stays the PR/console gate
        even from inside a pod on the affected node.
        """
        store = getattr(self, 'auth_store', None)
        if store is None:
            raise CockpitSpawnError(
                'the token store is unavailable, so no per-investigation session '
                'token can be minted', 503)
        try:
            row, secret = store.create_token(
                COCKPIT_SESSION_TOKEN_LABEL.format(investigation_id=investigation_id),
                ['investigate'],
                created_by=_caller_user_id(),
                creator_role=_effective_role() or ROLE_MEMBER,
                ttl_seconds=ttl_seconds,
            )
        except AuthError as e:
            # The auth API's rule, kept here: the caller got it wrong (400) and
            # the database being down (503) must never be reported as the same
            # thing, and neither is a permission decision.
            raise CockpitSpawnError(str(e), 400)
        except Exception as e:
            logger.error(f"cockpit token mint failed: {e}", exc_info=True)
            raise CockpitSpawnError('authentication backend unavailable', 503)
        store.record(EVENT_TOKEN_CREATED, actor=_actor(), target=row['token_prefix'],
                     source_ip=request.remote_addr, token_id=row['id'],
                     label=row['label'], scopes=row['scopes'],
                     investigation_id=investigation_id, ttl_seconds=ttl_seconds,
                     cockpit=True, tier=tier, host=host)
        return {'id': row['id'], 'prefix': row['token_prefix'], 'secret': secret}

    def _revoke_cockpit_token(self, token_id: int) -> None:
        """Undo a mint whose Job never started."""
        store = getattr(self, 'auth_store', None)
        if store is None:
            return
        row = store.revoke_token(token_id, actor=_actor())
        store.record(EVENT_TOKEN_REVOKED, actor=_actor(), target=row['token_prefix'],
                     source_ip=request.remote_addr, token_id=row['id'],
                     label=row['label'], cockpit=True)

    def _attach_auth_store(self, store) -> None:
        """Take the auth store from the retry thread: the database answered
        after startup. Every reader of ``auth_store`` looks it up per request,
        so they all see it from the next request on."""
        self.auth_store = store
        self.auth.attach_store(store)

    def run(self):
        """Start the web server using Waitress (blocking, production-ready)."""
        from waitress import serve
        logger.info(f"Starting Waitress web server on {self.host}:{self.port}")
        # Waitress is production-ready, multi-threaded, and works great with Flask
        serve(self.app, host=self.host, port=self.port, threads=8)

    @staticmethod
    def _event_runtime_reply(call):
        """Relay one runtime read, keeping its failures distinguishable.

        ``reason`` tells the console page what to say: nothing configured, the
        runtime down, the agent's token refused (a deploy fix, not the
        operator's login), or the runtime's own 400/404/503.
        """
        client = EventRuntimeClient.from_env(timeout=10)
        if client is None:
            return jsonify({'error': 'no event runtime is configured for this console '
                                     '(CFOP_EVENT_RUNTIME_URL is unset)',
                            'reason': 'not_configured'}), 503
        resp = call(client)
        if resp.ok:
            return jsonify(resp.body)
        if resp.outcome == RUNTIME_UNREACHABLE:
            return jsonify({'error': resp.describe(), 'reason': 'unreachable'}), 502
        if resp.outcome == RUNTIME_UNAUTHORIZED:
            logger.warning(f"Event runtime refused the console's read: {resp.describe()}")
            return jsonify({'error': resp.describe(), 'reason': 'unauthorized'}), 502
        passthrough = {400: 'bad_request', 404: 'not_found', 503: 'store_unavailable'}
        if resp.http_status in passthrough:
            return jsonify({'error': resp.error, 'reason': passthrough[resp.http_status]}), resp.http_status
        return jsonify({'error': resp.describe(), 'reason': 'runtime_error'}), 502

    def run_threaded(self):
        """Start the web server in a separate thread."""
        thread = threading.Thread(target=self.run, daemon=True)
        thread.start()
        logger.info("Web server thread started (Waitress)")
        return thread
