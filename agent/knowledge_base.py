"""
Knowledge Base for Autonomous SRE Agent - Phase 4 (NO RULES).

PostgreSQL-based knowledge storage using JSONB for flexibility.
Stores system profiles, baselines, drift events, and investigation learnings.

#1 RULE: NO RULES
- No confidence scoring
- No predetermined patterns
- No hardcoded thresholds
- Pure observation and learning
"""

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple
from contextlib import contextmanager

from sqlalchemy import (
    create_engine, Column, Integer, String, Float, Text, Boolean,
    DateTime, Index, CheckConstraint, text, func, cast, or_, ARRAY
)
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.types import Text as SQLText
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy import TIMESTAMP
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import QueuePool

from cfshared.db import sqlalchemy_url
from embedding_service import vector_literal

Base = declarative_base()


def _log(level: str, msg: str, **fields: Any) -> None:
    """Structured logging."""
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "msg": msg,
        **fields
    }
    print(json.dumps(payload, ensure_ascii=False))


# ============================= Outcome Normalization ==========================

VALID_OUTCOMES = {"resolved", "needs_action", "escalated", "monitoring", "failed", "in_progress", "retry"}

# The investigations.outcome CHECK constraint is *generated* from VALID_OUTCOMES
# rather than spelled out a second time. Keeping them as two hand-maintained
# lists is what let 'needs_action' — a status the investigation prompt has always
# been able to emit — stay absent from both, so every needs_action investigation
# silently normalized to 'monitoring' (CFOP-20). One source of truth, no desync.
OUTCOME_CHECK_SQL = "outcome IN ({})".format(
    ", ".join(f"'{o}'" for o in sorted(VALID_OUTCOMES))
)

# Quoted string literals inside a rendered CHECK definition.
_SQL_STRING_LITERAL = re.compile(r"'([^']*)'")


def constraint_admits_outcomes(constraint_def: Optional[str], outcomes: Iterable[str]) -> bool:
    """True if a rendered CHECK definition admits every one of ``outcomes``.

    Compares the *set of quoted literals*, not the constraint text, because
    Postgres re-renders a CHECK when it stores it: the ``outcome IN (...)`` we
    write reads back from ``pg_get_constraintdef()`` as::

        ((outcome)::text = ANY ((ARRAY['resolved'::character varying, ...])::text[]))

    Comparing against OUTCOME_CHECK_SQL directly would therefore never match,
    and the constraint would be dropped and rebuilt on *every* boot — taking an
    ACCESS EXCLUSIVE lock on investigations each time. Extracting the literals
    also avoids relying on one outcome not being a substring of another.
    """
    if not constraint_def:
        return False
    present = set(_SQL_STRING_LITERAL.findall(constraint_def))
    return set(outcomes) <= present

OUTCOME_ALIASES = {
    "investigating": "in_progress",
    "investigation": "in_progress",
    "ongoing": "in_progress",
    "pending": "in_progress",
    "active": "in_progress",
    "running": "in_progress",
    "fixed": "resolved",
    "complete": "resolved",
    "completed": "resolved",
    "done": "resolved",
    "success": "resolved",
    "successful": "resolved",
    "ok": "resolved",
    "healthy": "resolved",
    "escalate": "escalated",
    "critical": "escalated",
    "urgent": "escalated",
    "alert": "escalated",
    "failure": "failed",
    "error": "failed",
    "broken": "failed",
    "needs-action": "needs_action",
    "needs action": "needs_action",
    "action_needed": "needs_action",
    "action needed": "needs_action",
    "unresolved": "needs_action",
    "watch": "monitoring",
    "watching": "monitoring",
    "observe": "monitoring",
    "observing": "monitoring",
    "tracked": "monitoring",
    "tracking": "monitoring",
}


def normalize_outcome(outcome: str, default: str = "monitoring") -> str:
    """Normalize LLM-provided outcome to a valid database outcome."""
    if not outcome:
        return default
    outcome_lower = outcome.lower().strip()
    if outcome_lower in VALID_OUTCOMES:
        return outcome_lower
    if outcome_lower in OUTCOME_ALIASES:
        return OUTCOME_ALIASES[outcome_lower]
    _log("warn", "Unknown outcome, using default", raw_outcome=outcome, normalized_to=default)
    return default


def learning_has_trigger_condition(learning_data: Dict[str, Any]) -> bool:
    """True if a learning has a usable `applies_when` trigger condition.

    A learning with no trigger condition can never be matched on relevance by
    retrieval, so it is dead weight in the knowledge base. Callers use this to
    skip such learnings at write time; store_learning() additionally
    auto-deprecates any that slip through.
    """
    aw = learning_data.get("applies_when")
    return bool(aw and str(aw).strip())


# "in the plane namespace" / "namespace plane". Stopwords are not namespace
# names; "in the same namespace" must not be read as a namespace called same.
_NAMESPACE_MENTION = re.compile(
    r"\b(?:in|within|inside)\s+(?:the\s+)?([a-z0-9][a-z0-9-]*)\s+namespace\b"
    r"|\bnamespace\s+([a-z0-9][a-z0-9-]*)\b",
    re.IGNORECASE,
)
_NAMESPACE_STOPWORDS = frozenset({
    "a", "an", "the", "this", "that", "same", "its", "their", "each",
    "every", "other", "one", "some", "any", "no", "our",
})


def named_namespaces(*parts: Any) -> set:
    """Namespace names an insight claims, lowercased, stopwords removed."""
    found = set()
    for part in parts:
        for match in _NAMESPACE_MENTION.finditer(str(part or "")):
            name = next(group for group in match.groups() if group).lower()
            if name not in _NAMESPACE_STOPWORDS:
                found.add(name)
    return found


def _learning_substance_key(text: Any) -> str:
    """Fold a title or applies_when so near-identical wording collides.

    Short strings are not a substance key: deduping on "x" would collapse
    unrelated rows. The duplicates CFOP-149 saw were full sentences.
    """
    folded = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()
    return folded if len(folded) >= 12 else ""


def correlation_insight_keys(insight: Dict[str, Any]) -> set:
    """Identity of a correlation insight for dedupe: title and applies_when."""
    keys = set()
    for field in ("title", "applies_when"):
        folded = _learning_substance_key((insight or {}).get(field))
        if folded:
            keys.add(f"{field}:{folded}")
    return keys


def correlation_insight_subject(insight: Dict[str, Any]) -> Optional[frozenset]:
    """The services a correlation insight is about, or None when it names none.

    CFOP-568. The pass rewords the same pair every sweep ("Cascade failure
    pattern: cfoperator to cfoperator-mcp", "Cascading failure from cfoperator
    to cfoperator-mcp", ...), so wording is no identity; the subject is.
    Lowercased with the pod hash stripped, order ignored.
    """
    services = (insight or {}).get("services")
    if not isinstance(services, list):
        return None
    names = frozenset(
        normalize_service_name(s.strip().lower())
        for s in services if isinstance(s, str) and s.strip()
    )
    return names or None


def correlation_insight_rejection(
    insight: Dict[str, Any],
    *,
    known_namespaces: Optional[Iterable[str]] = None,
    seen_keys: Optional[Iterable[str]] = None,
    seen_subjects: Optional[Iterable[frozenset]] = None,
) -> Optional[str]:
    """Why an automated correlation insight must not be stored, or None.

    CFOP-149. Co-occurrence is not a root cause, so ``root_cause`` from this
    pass is refused rather than relabelled. A namespace the cluster does not
    have is refutable at write time, but only when a namespace list was
    actually read — an empty or missing list skips the check instead of
    blocking every insight. A title or applies_when already stored (or
    already accepted in this response) is the same observation again.

    CFOP-568. So is an insight about a set of services that already has a
    correlation learning, however it is worded.
    """
    if not isinstance(insight, dict):
        return "not an insight"
    if str(insight.get("learning_type") or "").strip().lower() == "root_cause":
        return "automated correlation cannot claim root_cause"
    if known_namespaces:
        known = {str(name).strip().lower() for name in known_namespaces if str(name or "").strip()}
        if known:
            missing = sorted(
                name for name in named_namespaces(
                    insight.get("title"), insight.get("description"), insight.get("applies_when"),
                )
                if name not in known
            )
            if missing:
                return f"names namespace {missing[0]!r}, which is not in the cluster"
    seen = set(seen_keys or ())
    if correlation_insight_keys(insight) & seen:
        return "duplicate correlation learning"
    subject = correlation_insight_subject(insight)
    if subject and subject in set(seen_subjects or ()):
        return f"a correlation learning about {', '.join(sorted(subject))} already exists"
    return None


def correlate_events(investigations, drift_events, window_seconds: int = 300) -> List[Dict[str, Any]]:
    """Pair an investigation with a drift event that landed inside the window.

    Investigation-investigation pairs are not correlations (CFOP-149). Two
    investigations starting near each other is a fact about the queue, and
    writing that down as causation is how the learning pass fabricated
    "camera-api correlates with plane-api" from its own timestamps.
    """
    correlations: List[Dict[str, Any]] = []
    for inv in investigations or []:
        started = getattr(inv, "started_at", None)
        if started is None:
            continue
        for drift in drift_events or []:
            detected = getattr(drift, "detected_at", None)
            if detected is None:
                continue
            delta = abs((started - detected).total_seconds())
            if delta > window_seconds:
                continue
            correlations.append({
                "event_a": {
                    "type": "investigation",
                    "id": getattr(inv, "id", None),
                    "time": started.isoformat(),
                    "trigger": getattr(inv, "trigger", None),
                    "outcome": getattr(inv, "outcome", None),
                },
                "event_b": {
                    "type": "drift",
                    "id": getattr(drift, "id", None),
                    "time": detected.isoformat(),
                    "drift_type": getattr(drift, "drift_type", None),
                    "description": getattr(drift, "description", None),
                },
                "time_delta_seconds": delta,
                "likely_related": delta < 60,
            })
    correlations.sort(key=lambda item: item["time_delta_seconds"])
    return correlations


# CronJob-run pod names look like '<cronjob>-<unix-minute-timestamp>-<podhash>',
# e.g. 'freshet-alerter-29676615-6slrn'. The all-digit middle segment is the
# distinguishing signal vs a Deployment pod ('searxng-c55b97cbb-ccnj6', hash has
# letters). These pods come and go on a schedule, so their churn must never be
# read as a service failure / container drift.
_EPHEMERAL_JOB_POD = re.compile(r'-\d{8,}-[a-z0-9]{5}$')


def is_ephemeral_job_pod(name: str) -> bool:
    """True for CronJob-run pods, whose appearance/disappearance is by design
    (a completed job is success, not a failure or drift)."""
    return bool(name and _EPHEMERAL_JOB_POD.search(name))


def normalize_service_name(name: str) -> str:
    """Strip k8s pod hash suffixes to get the base service/deployment name.

    E.g. 'searxng-c55b97cbb-ccnj6' -> 'searxng'
         'immich-server-868f4dd875-p7kcc' -> 'immich-server'
         'cfoperator-759f67fddb-sskq6' -> 'cfoperator'
    """
    # Match k8s ReplicaSet hash + pod hash suffix: -<rs-hash>-<pod-hash>
    return re.sub(r'-[a-f0-9]{6,10}-[a-z0-9]{5}$', '', name)


def drift_failed_services(drift_type: str, details: Optional[Dict[str, Any]]) -> set:
    """Services a drift event shows as having failed, by base name (CFOP-568).

    A ``container_change`` diffs pod names. A service with a pod removed and
    another of its pods added in the same diff was replaced -- a rollout or a
    reschedule -- and one that was only added appeared. Neither is a failure:
    counting them turned every deploy of the cfoperator stack into a four-way
    "cascade". Only a service that went away with nothing in its place
    counts. A crash-restart keeps its pod name and never reaches this diff.

    The other drift types have no producer left; their keys are read as
    before, for the rows they wrote. CronJob-run pods never count.
    """
    details = details or {}

    def base_names(names):
        return {
            normalize_service_name(n) for n in names
            if isinstance(n, str) and n and not is_ephemeral_job_pod(n)
        }

    if drift_type == 'container_change':
        return (base_names(details.get('removed') or [])
                - base_names(details.get('added') or []))
    raw = [details.get(key) for key in ('service', 'container', 'service_name')]
    raw.extend(details.get('affected_services') or [])
    current = details.get('current_state')
    if isinstance(current, dict):
        raw.extend(current.keys())
    return base_names(raw)


def service_failure_patterns(drift_events, window_seconds: int = 300) -> List[Dict[str, Any]]:
    """Pairs of services that failed within ``window_seconds`` of each other, twice or more.

    ``drift_events`` in time order, each with ``detected_at``, ``drift_type``
    and ``drift_details``. Services failed in one event are one observation,
    not a pair.
    """
    from collections import defaultdict

    service_events = []
    for drift in drift_events or []:
        for svc in sorted(drift_failed_services(drift.drift_type, drift.drift_details)):
            service_events.append({'service': svc, 'time': drift.detected_at})

    co_failures = defaultdict(lambda: {"count": 0, "time_deltas": []})
    for i, event1 in enumerate(service_events):
        for event2 in service_events[i + 1:]:
            delta = (event2['time'] - event1['time']).total_seconds()
            if delta > window_seconds:
                break
            # Same timestamp: one drift event that named several services.
            if delta < 1:
                continue
            if event1['service'] != event2['service']:
                key = tuple(sorted([event1['service'], event2['service']]))
                co_failures[key]["count"] += 1
                co_failures[key]["time_deltas"].append(delta)

    patterns = []
    for (service_a, service_b), data in co_failures.items():
        if data["count"] >= 2:
            avg_delta = sum(data["time_deltas"]) / len(data["time_deltas"])
            patterns.append({
                "service_a": service_a,
                "service_b": service_b,
                "co_failure_count": data["count"],
                "avg_time_delta_seconds": round(avg_delta, 1),
                "correlation_type": "cascade_failure" if avg_delta > 30 else "co_failure"
            })
    patterns.sort(key=lambda x: x["co_failure_count"], reverse=True)
    return patterns


def normalize_finding_signature(text: str) -> str:
    """A count-insensitive signature for a finding summary, so dismissals
    generalize across changing numbers. "restarted 11 times" and
    "restarted 14 times" map to the same signature. Used by Tier-3 learning to
    suppress future variants of a dismissed finding."""
    s = re.sub(r'\d+', 'N', (text or '').lower())
    return re.sub(r'\s+', ' ', s).strip()


# ============================= Schema Models ==================================

class Host(Base):
    """Host registry for multi-host deployments."""
    __tablename__ = 'hosts'

    id = Column(String(64), primary_key=True)  # e.g., 'pi', 'pi2', 'default'
    name = Column(String(255), nullable=False)  # Display name (hostname)
    description = Column(Text)
    first_seen = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    last_seen = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    agent_version = Column(String(32))
    host_metadata = Column('metadata', JSONB, default={})  # 'metadata' in DB, 'host_metadata' in Python
    status = Column(String(20), default='active')  # active, inactive, maintenance

    __table_args__ = (
        Index('idx_hosts_last_seen', 'last_seen', postgresql_using='btree', postgresql_ops={'last_seen': 'DESC'}),
        Index('idx_hosts_status', 'status'),
    )


class SystemProfile(Base):
    """System profile from bootstrap discovery."""
    __tablename__ = 'system_profile'

    id = Column(Integer, primary_key=True, autoincrement=True)
    discovered_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    os_type = Column(String(50), nullable=False)  # linux, darwin, windows
    architecture = Column(String(50), nullable=False)  # x86_64, arm64, armv7l
    hostname = Column(String(255))
    profile = Column(JSONB, nullable=False)  # Flexible: services, network, filesystem

    __table_args__ = (
        CheckConstraint("jsonb_typeof(profile) = 'object'", name='valid_profile'),
        Index('idx_system_profile_discovered', 'discovered_at', postgresql_using='btree', postgresql_ops={'discovered_at': 'DESC'}),
        Index('idx_system_profile_gin', 'profile', postgresql_using='gin'),
    )


class SystemPurpose(Base):
    """System purpose learned through investigation - single source of truth."""
    __tablename__ = 'system_purpose'

    id = Column(Integer, primary_key=True, autoincrement=True)
    learned_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    last_updated = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    purpose_description = Column(Text, nullable=False)  # "home automation with ESP sensors"
    purpose_details = Column(JSONB, nullable=False)  # data_flows, critical_services, dependencies

    __table_args__ = (
        CheckConstraint("jsonb_typeof(purpose_details) = 'object'", name='valid_purpose'),
        Index('idx_system_purpose_updated', 'last_updated', postgresql_using='btree', postgresql_ops={'last_updated': 'DESC'}),
        Index('idx_system_purpose_gin', 'purpose_details', postgresql_using='gin'),
    )


class BaselineState(Base):
    """Baseline expectations (what is "normal") per service."""
    __tablename__ = 'baseline_state'

    id = Column(Integer, primary_key=True, autoincrement=True)
    host_id = Column(String(64), nullable=False, default='default')  # Multi-host support
    service_name = Column(String(255), nullable=False)
    established_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    last_updated = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    expected_state = Column(String(50), nullable=False)  # "running", "stopped"
    baseline_metrics = Column(JSONB, nullable=False)  # resource patterns, traffic, error rates

    __table_args__ = (
        CheckConstraint("jsonb_typeof(baseline_metrics) = 'object'", name='valid_metrics'),
        Index('idx_baseline_service', 'service_name'),
        Index('idx_baseline_host', 'host_id'),
        Index('idx_baseline_updated', 'last_updated', postgresql_using='btree', postgresql_ops={'last_updated': 'DESC'}),
        Index('idx_baseline_gin', 'baseline_metrics', postgresql_using='gin'),
        # Unique constraint: service_name unique per host
        {'extend_existing': True}
    )


class DriftEvent(Base):
    """Drift detection (changes from baseline)."""
    __tablename__ = 'drift_events'

    id = Column(Integer, primary_key=True, autoincrement=True)
    host_id = Column(String(64), nullable=False, default='default')  # Multi-host support
    detected_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    drift_type = Column(String(100), nullable=False)  # "new_service", "config_change", "state_change"
    description = Column(Text, nullable=False)
    drift_details = Column(JSONB, nullable=False)  # what changed, why, impact
    investigated = Column(Boolean, default=False)
    purpose_understood = Column(Boolean, default=False)
    baseline_updated = Column(Boolean, default=False)

    __table_args__ = (
        CheckConstraint("jsonb_typeof(drift_details) = 'object'", name='valid_drift'),
        Index('idx_drift_detected', 'detected_at', postgresql_using='btree', postgresql_ops={'detected_at': 'DESC'}),
        Index('idx_drift_type', 'drift_type'),
        Index('idx_drift_host', 'host_id'),
        Index('idx_drift_investigated', 'investigated', postgresql_where=text('investigated = false')),
        Index('idx_drift_gin', 'drift_details', postgresql_using='gin'),
        {'extend_existing': True}
    )


class Investigation(Base):
    """Investigation history (for learning) - complete record of agent reasoning."""
    __tablename__ = 'investigations'

    id = Column(Integer, primary_key=True, autoincrement=True)
    host_id = Column(String(64), nullable=False, default='default')  # Multi-host support
    started_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    completed_at = Column(TIMESTAMP)
    trigger = Column(Text, nullable=False)  # what prompted investigation
    findings = Column(JSONB, nullable=False)  # hypothesis, evidence, actions, learnings
    outcome = Column(String(50), nullable=False)  # one of VALID_OUTCOMES
    duration_seconds = Column(Float)
    tool_calls_count = Column(Integer, default=0)
    # The event_runtime alert this investigation answers, so the console can
    # link back to /events#<alert_id> (CFOP-216). NULL for investigations no
    # event_runtime alert started (the reactive Alertmanager loop, chat).
    # Added to existing databases by _ensure_investigation_alert_id_column.
    alert_id = Column(Text, nullable=True)
    # Triage fields
    parent_investigation_id = Column(Integer, nullable=True)  # For reinvestigations/deep dives
    operator_notes = Column(Text, nullable=True)  # Notes from operator triage
    triage_action = Column(String(50), nullable=True)  # 'retry', 'context', 'resolved', 'suppress', 'ack'

    # Phase 6.2: Root Cause Analysis
    root_cause = Column(JSONB, nullable=True)  # Structured RCA: primary_cause, contributing_factors, etc.
    postmortem_generated = Column(Boolean, default=False)
    postmortem_generated_at = Column(TIMESTAMP, nullable=True)

    __table_args__ = (
        CheckConstraint("jsonb_typeof(findings) = 'object'", name='valid_findings'),
        CheckConstraint(OUTCOME_CHECK_SQL, name='valid_outcome'),
        Index('idx_investigations_started', 'started_at', postgresql_using='btree', postgresql_ops={'started_at': 'DESC'}),
        Index('idx_investigations_trigger', 'trigger'),
        Index('idx_investigations_outcome', 'outcome'),
        Index('idx_investigations_host', 'host_id'),
        Index('idx_investigations_gin', 'findings', postgresql_using='gin'),
        {'extend_existing': True}
    )


#: Event type for a cockpit session's write-back (CFOP-37). A distinct type
#: rather than a flag on the investigation, so the sessions can be selected
#: without scanning every tool call an investigation made.
COCKPIT_SESSION_EVENT = "cockpit_session"

#: Everything ``investigation_events.event_type`` may hold.
#:
#: Generated into the CHECK below rather than spelled out a second time — the
#: CFOP-20 lesson, now on its third table. Adding a value here without
#: regenerating the constraint is exactly how 'needs_action' came to be
#: unwritable on investigations and 'k8s-imperative' unwritable on the
#: remediation queue.
VALID_EVENT_TYPES = ("tool_call", "reasoning", "action", "error",
                     COCKPIT_SESSION_EVENT)

EVENT_TYPE_CHECK_SQL = "event_type IN ({})".format(
    ", ".join(f"'{e}'" for e in sorted(VALID_EVENT_TYPES))
)


class InvestigationEvent(Base):
    """Individual events within an investigation - tool calls, reasoning, actions, errors."""
    __tablename__ = 'investigation_events'

    id = Column(Integer, primary_key=True, autoincrement=True)
    investigation_id = Column(Integer, nullable=False)  # References investigations(id)
    event_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    event_type = Column(String(50), nullable=False)  # 'tool_call', 'reasoning', 'action', 'error'

    # For tool calls
    tool_name = Column(String(100))
    tool_input = Column(JSONB)
    tool_output = Column(JSONB)
    duration_ms = Column(Integer)
    success = Column(Boolean, default=True)

    # For reasoning blocks
    reasoning_text = Column(Text)

    # For actions
    action_type = Column(String(100))  # 'restart', 'update_baseline', 'escalate'
    action_target = Column(String(255))

    # For errors
    error_message = Column(Text)

    __table_args__ = (
        CheckConstraint(EVENT_TYPE_CHECK_SQL, name='valid_event_type'),
        Index('idx_inv_events_investigation', 'investigation_id'),
        Index('idx_inv_events_time', 'event_at', postgresql_using='btree', postgresql_ops={'event_at': 'DESC'}),
        Index('idx_inv_events_type', 'event_type'),
    )


class PendingQuestion(Base):
    """Questions from investigations awaiting human response."""
    __tablename__ = 'pending_questions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    investigation_id = Column(Integer, nullable=False)  # References investigations(id)
    host_id = Column(String(64), nullable=False, default='default')
    question = Column(Text, nullable=False)
    context = Column(Text)
    answer = Column(Text)
    asked_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    answered_at = Column(TIMESTAMP)
    status = Column(String(20), nullable=False, default='pending')

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'answered', 'cancelled')", name='valid_question_status'),
        Index('idx_pending_questions_status', 'status'),
        Index('idx_pending_questions_investigation', 'investigation_id'),
        Index('idx_pending_questions_asked', 'asked_at', postgresql_using='btree', postgresql_ops={'asked_at': 'DESC'}),
    )


class AgentSettings(Base):
    """Agent runtime settings - configurable via dashboard."""
    __tablename__ = 'agent_settings'

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)
    updated_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        Index('idx_agent_settings_updated', 'updated_at'),
    )


class InvestigationQueue(Base):
    """Queue for investigations requested via dashboard triage actions.

    DEAD as of CFOP-65: nothing writes or reads this table. The live
    re-investigation path is ``CFOperator.enqueue_investigation`` (used by
    ``/v1/investigate``). If console-driven retry/context is built, route it
    through that rather than reviving a second mechanism, and delete this.
    """
    __tablename__ = 'investigation_queue'

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    investigation_id = Column(Integer, nullable=True)  # Parent investigation being triaged
    queue_type = Column(String(50), nullable=False)  # 'retry', 'context', 'service_check'
    target_service = Column(String(255), nullable=True)  # For service-specific queues
    operator_context = Column(Text, nullable=True)  # Context/notes from operator (the KEY value!)
    priority = Column(Integer, default=5)  # 1=highest, 10=lowest
    status = Column(String(50), default='pending')  # 'pending', 'processing', 'completed', 'cancelled'
    processed_at = Column(TIMESTAMP, nullable=True)
    result_investigation_id = Column(Integer, nullable=True)  # Investigation created from this queue item

    __table_args__ = (
        CheckConstraint("queue_type IN ('retry', 'context', 'service_check')", name='valid_queue_type'),
        CheckConstraint("status IN ('pending', 'processing', 'completed', 'cancelled')", name='valid_queue_status'),
        Index('idx_queue_status', 'status'),
        Index('idx_queue_created', 'created_at', postgresql_using='btree', postgresql_ops={'created_at': 'DESC'}),
        Index('idx_queue_priority', 'priority'),
    )


# Auto-execute gate for the remediation queue. Only low-risk, mechanizable
# classes at/above this confidence enter 'queued' (drainable by the executor);
# everything else is recorded as 'needs-human'. Mirrors the worker-side
# classification — keep the class list in sync with _VALID_REMEDIATION_CLASSES.
#
# These tuples are the SHIPPED DEFAULTS (CFOP-133). Live policy is
# remediation.auto.classes / min_confidence in config.yaml, applied onto a
# KnowledgeBase at agent startup. A class belongs in the default only if the
# executor can actually run it AND a feed can stamp a confidence that clears
# the gate. 'k8s-action' left the default (CFOP-128): a FIX-fed row of that
# class can never carry a confidence, and stamping 0.8 on k8s-object would
# drain a bare name into run_gitops (CFOP-61). Config may still list it; it
# is not park-only. 'k8s-imperative' is deliberately absent (CFOP-61): a
# one-off kubectl verb has no manifest to patch. 'node-action' joined the
# default (CFOP-131): the executor has a path, and confidence comes from the
# investigation classifier, not a FIX stamp (kind `host` still stamps None).
# Add a class here in the same change that gives the executor a path and a
# feed that can clear the floor. Config cannot put a park-only class into
# the live list either (_NEVER_AUTO_CLASSES).
_AUTO_REMEDIATION_CLASSES = ('gitops-patch', 'node-action')
# Default auto classes whose confidence is investigation-classifier-fed, not
# a FIX stamp. The CFOP-128 invariant treats these as a reachable feed so
# adding node-action does not force a host-kind 0.8 (which 131 rejected).
# Summary-fed mutation recs stay capped at 0.5 and cannot clear the floor.
_CLASSIFIER_FED_AUTO_CLASSES = ('node-action',)
_AUTO_REMEDIATION_MIN_CONFIDENCE = 0.8
# Reaper: an in-flight lease older than this (no terminal transition) is
# assumed dead (pod OOM/evicted) and requeued. Worker Jobs have a 6h TTL.
_REMEDIATION_LEASE_TIMEOUT_S = 1800
_REMEDIATION_MAX_ATTEMPTS = 3
# Morning-summary hunches are clamped to this so a cheap model cannot look
# like a diagnosis. Agent-side; listed here so the default schema and the
# policy resolver share one literal.
_SUMMARY_CONFIDENCE_CAP = 0.5
_REMEDIATION_INFLIGHT = ('claimed', 'executing')
# CFOP-442: payload.source of a row that holds one command a named console
# admin confirmed in the chat. Such a row runs once or not at all: it enters
# already claimed (the drainer never sees it) and is never re-queued.
CONSOLE_CONFIRMED_SOURCE = 'console-chat-confirm'
# Enum the code branches on — not configurable (CFOP-133 bucket C). Adding a
# name here does nothing without a runner, a rubric line, and a CHECK widener.
_REMEDIATION_CLASSES = ('gitops-patch', 'k8s-action', 'k8s-imperative',
                        'node-action', 'data-fix', 'external-system', 'manual')
_REMEDIATION_RISKS = ('low', 'med', 'high')
# Classes that exist to PARK. Config may not auto-enable them: that would
# drain a Job into a path the executor refuses (CFOP-61) or into 'manual'.
# node-action is not in this set — it is in the default auto list (CFOP-131).
_NEVER_AUTO_CLASSES = frozenset({
    'k8s-imperative', 'data-fix', 'external-system', 'manual',
})

# Rendered from _REMEDIATION_CLASSES rather than written out again, so the
# table's CHECK cannot fall behind the tuple normalize_remediation_fields
# validates against. It did exactly that when k8s-imperative was added
# (PR #150 review): normalize let the new class through and the INSERT then
# died on a four-class CHECK, so the class that exists to PARK rows would
# have failed to record them at all. Widened at startup by
# _ensure_remediation_class_constraint — create_all never alters an existing
# table, so the model alone does not reach a database that already exists.
REMEDIATION_CLASS_CHECK_SQL = "remediation_class IN ({})".format(
    ", ".join(f"'{c}'" for c in sorted(_REMEDIATION_CLASSES))
)

# Queue statuses. 'filed' (CFOP-170) is the hand-off: the row's item lives in
# an issue tracker, the row leaves the console's active list, and the tracker
# tick closes it when the item is done or cancelled. Non-terminal on purpose —
# a recurrence must fold into it, not file a second item.
_REMEDIATION_STATUSES = (
    'queued', 'claimed', 'executing', 'pr-open', 'verifying',
    'resolved', 'failed', 'needs-human', 'rejected', 'filed',
)
REMEDIATION_STATUS_CHECK_SQL = "status IN ({})".format(
    ", ".join(f"'{c}'" for c in _REMEDIATION_STATUSES)
)


def published_investigation_id(investigation_id: Optional[int]) -> Optional[int]:
    """An id ``remediation_queue.investigation_id`` may hold: a real row id or None.

    ``ResilientKnowledgeBase.start_investigation`` hands out negative local
    placeholders while the database is deemed unreachable (CFOP-216). Three
    remediation rows stored -2 before this guard (CFOP-431); the console then
    offered ``cfassist attach -2`` and the link went nowhere. The feeds
    resolve a placeholder upstream when they can; here, anything that is not
    a positive id becomes None so no feed can store one.
    """
    if investigation_id is None:
        return None
    if isinstance(investigation_id, bool) or not isinstance(investigation_id, int) \
            or investigation_id <= 0:
        _log("warning", "Remediation row stored without an investigation link: "
                        "id is not a database row id", investigation_id=investigation_id)
        return None
    return investigation_id


def normalize_remediation_fields(remediation_class: str, risk: str):
    """Coerce class/risk to valid values, defaulting conservatively.

    Unknown class -> 'manual' (human-only); unknown risk -> 'high' (never
    auto). Keeps a malformed worker payload from ever becoming auto-eligible.
    """
    if remediation_class not in _REMEDIATION_CLASSES:
        remediation_class = 'manual'
    if risk not in _REMEDIATION_RISKS:
        risk = 'high'
    return remediation_class, risk


class RemediationPolicy(NamedTuple):
    """Live auto-eligibility / reaper knobs, resolved from config.

    The module tuples above are the shipped defaults. An omitted config key
    keeps them; an explicit empty class list disables auto-execution.
    """

    auto_classes: tuple
    min_confidence: float
    lease_timeout_s: int
    max_attempts: int
    summary_confidence_cap: float


def _bounded_float(raw, default: float, lo: float, hi: float, *, what: str) -> float:
    if raw is None or raw == '':
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        _log("warn", "ignoring unparseable remediation policy value",
             key=what, got=repr(raw), using=default)
        return default
    if val < lo or val > hi:
        _log("warn", "ignoring out-of-range remediation policy value",
             key=what, got=val, lo=lo, hi=hi, using=default)
        return default
    return val


def _positive_int(raw, default: int, *, what: str) -> int:
    if raw is None or raw == '':
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        _log("warn", "ignoring unparseable remediation policy value",
             key=what, got=repr(raw), using=default)
        return default
    if val < 1:
        _log("warn", "ignoring out-of-range remediation policy value",
             key=what, got=val, using=default)
        return default
    return val


def _configured_auto_classes(raw) -> tuple:
    """None/absent → shipped default. An explicit list (including empty) is honoured, then filtered."""
    if raw is None:
        return _AUTO_REMEDIATION_CLASSES
    if isinstance(raw, str):
        names = [t for t in re.split(r'[,\s]+', raw.strip()) if t]
    elif isinstance(raw, (list, tuple)):
        names = [str(t).strip() for t in raw if str(t).strip()]
    else:
        _log("warn", "remediation.auto.classes is not a list; using shipped default",
             got=type(raw).__name__)
        return _AUTO_REMEDIATION_CLASSES
    out = []
    for name in names:
        if name not in _REMEDIATION_CLASSES:
            _log("warn", "ignoring unknown auto-remediation class", name=name)
            continue
        if name in _NEVER_AUTO_CLASSES:
            _log("warn", "ignoring park-only class in auto list", name=name)
            continue
        if name not in out:
            out.append(name)
    return tuple(out)


def resolve_auto_policy(rcfg=None) -> RemediationPolicy:
    """Read remediation policy from a config ``remediation:`` block.

    Missing or broken values fall back to the shipped defaults, so an
    existing install that omits the new keys does not change behaviour.
    """
    rcfg = rcfg if isinstance(rcfg, dict) else {}
    auto = rcfg.get('auto') if isinstance(rcfg.get('auto'), dict) else {}
    classes_raw = auto['classes'] if 'classes' in auto else None
    return RemediationPolicy(
        auto_classes=_configured_auto_classes(classes_raw),
        min_confidence=_bounded_float(
            auto.get('min_confidence'), _AUTO_REMEDIATION_MIN_CONFIDENCE, 0.0, 1.0,
            what='auto.min_confidence'),
        lease_timeout_s=_positive_int(
            rcfg.get('lease_timeout_s'), _REMEDIATION_LEASE_TIMEOUT_S,
            what='lease_timeout_s'),
        max_attempts=_positive_int(
            rcfg.get('max_attempts'), _REMEDIATION_MAX_ATTEMPTS,
            what='max_attempts'),
        summary_confidence_cap=_bounded_float(
            rcfg.get('summary_confidence_cap'), _SUMMARY_CONFIDENCE_CAP, 0.0, 1.0,
            what='summary_confidence_cap'),
    )


def remediation_is_auto_eligible(remediation_class: str, risk: str, confidence,
                                 classes=None, min_confidence=None) -> bool:
    """The auto-execute gate: low-risk, mechanizable, confident enough.

    Pure policy so the drainer and queue agree on what may run unattended.
    ``classes`` / ``min_confidence`` default to the shipped tuples; callers
    with a live config pass the resolved policy.
    """
    allowed = _AUTO_REMEDIATION_CLASSES if classes is None else classes
    floor = _AUTO_REMEDIATION_MIN_CONFIDENCE if min_confidence is None else min_confidence
    return (
        remediation_class in allowed
        and risk == 'low'
        and confidence is not None
        and confidence >= floor
    )


def node_incident_is_auto_resolvable(status: str) -> bool:
    """May a recovered node's incident row close itself? (CFOP-71)

    Pure policy, same posture as remediation_is_auto_eligible, so the rule is
    testable without a database. Deliberately a WHITELIST of rows that are
    still pure paperwork — a node returning to Ready says nothing about
    whether any automated work against it succeeded:

      - claimed / executing: an executor holds a lease; the reaper owns them.
      - pr-open / verifying: a real PR is open against this row, and
        _reconcile_remediation_prs only tracks 'pr-open' — resolving it here
        would orphan the PR from its reconciler.
      - failed: an attempt genuinely failed. The node coming back does not
        mean the fix worked, and 'resolved' is what dashboards key off.

    'filed' (CFOP-170) is still pure paperwork — the row was handed to an
    issue tracker, nothing ran — so a recovered node closes it too, and the
    tracker tick then closes the item.
    """
    return status in ('queued', 'needs-human', 'filed')


def remediation_approve_conflict(row) -> Optional[str]:
    """Why a row must NOT be handed to the executor, or None if approvable.

    Pure policy (same posture as remediation_is_auto_eligible): 'manual' means
    human-only work by definition — there is nothing for the executor to
    mechanize, so Approve would only burn a Job that parks the row right back
    at needs-human behind a misleading error (CFOP-49, observed live on row
    #42). The two legitimate exits for a manual row are Reclassify (then
    approve) or do-by-hand + Resolve. Enforced at the API so every caller
    (console, MCP, future clients) hits the same wall.
    """
    row = row if isinstance(row, dict) else {}
    if row.get('remediation_class') == 'manual':
        return ("manual-class rows are human-only work — the executor has "
                "nothing to mechanize. Reclassify it (gitops-patch / "
                "k8s-action / node-action) if the executor should attempt it, "
                "or do it by hand and Resolve.")
    if row.get('pr_url'):
        # CFOP-116: a PR already exists for this fix — the investigation
        # opened it, or the executor did on an earlier pass. The executor
        # regenerates its own diff, so queuing the row again opens a second
        # PR. Merge closes the row through the reconciler; closing rejects it.
        # The column only: a PR the recommendation merely names
        # (named_pr_url) is a link for the operator, not a gate.
        return (f"a PR is already open for this row ({row['pr_url']}). Merge it "
                "and the reconciler resolves the row, or close it and the row "
                "is rejected; approving would have the executor open a second "
                "PR for the same fix.")
    return None


def _investigation_provider(findings) -> Optional[str]:
    """The LLM that wrote this investigation, as ``backend/model``.

    The investigation loop stamps ``findings['provider']`` with the model
    that actually served the call (the configured primary may have been
    bypassed). Older rows and failures that never reached a model have
    none — callers show an em dash rather than inventing "unknown".
    """
    f = findings if isinstance(findings, dict) else {}
    provider = f.get('provider')
    if not isinstance(provider, str):
        return None
    provider = provider.strip()
    return provider or None


def _investigation_remediation_id(findings) -> Optional[int]:
    """The queue row an investigation's needs_action fed (or deduped onto)."""
    f = findings if isinstance(findings, dict) else {}
    rid = f.get('remediation_id')
    return rid if isinstance(rid, int) else None


def _linked_remediation_statuses(session, investigations) -> Dict[int, str]:
    """Investigation id -> status of the queue row its recommendation went to.

    Linked the way the console pages already link it (CFOP-46): the newest
    queue row whose ``investigation_id`` is this investigation, else the row
    ``findings.remediation_id`` names. The second half is how a deduped repeat
    is found: its row is keyed under the FIRST investigation, so only the id
    on the repeat's own findings points at it.

    The list API carries this (CFOP-709) so "is anything still waiting on a
    human here" is one field on the row rather than a second request: the
    rail's Inbox count runs on every page, and joining there meant fetching
    500 payload-carrying remediation rows a minute to compute one number.
    Two queries for the page, not one per row. An investigation with no row
    is simply absent.
    """
    return _remediation_statuses(
        session, {inv.id: _investigation_remediation_id(inv.findings) for inv in investigations})


# How many ids one IN (...) carries. The waiting query below asks about every
# undecided needs_action row there has ever been, and that set only grows; a
# single statement has a ceiling on bound parameters, so it is asked in parts.
_IN_CHUNK = 1000


def _chunks(ids):
    ids, size = list(ids), _IN_CHUNK
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def _remediation_statuses(session, named: Dict[int, Optional[int]]) -> Dict[int, str]:
    """The link itself: ``named`` is investigation id -> the remediation id its
    findings name (or None). Apart from the callers so the waiting query can
    hand over ids it read without loading a findings document each."""
    if not named:
        return {}
    out: Dict[int, str] = {}
    for part in _chunks(named):
        rows = (session.query(RemediationQueue.investigation_id, RemediationQueue.status)
                .filter(RemediationQueue.investigation_id.in_(part))
                .order_by(RemediationQueue.created_at.desc(), RemediationQueue.id.desc()).all())
        for inv_id, status in rows:
            out.setdefault(inv_id, status)  # newest first, so first seen wins
    wanted = {rid for inv_id, rid in named.items() if rid is not None and inv_id not in out}
    by_id: Dict[int, str] = {}
    for part in _chunks(wanted):
        by_id.update(session.query(RemediationQueue.id, RemediationQueue.status)
                     .filter(RemediationQueue.id.in_(part)).all())
    for inv_id, rid in named.items():
        if inv_id not in out and rid in by_id:
            out[inv_id] = by_id[rid]
    return out


# ---- what "waiting on a human" means (CFOP-709, CFOP-879) ----------------
# An investigation the agent ended on needs_action, that no operator has put a
# verdict on, and whose recommendation nobody has decided: a remediation that
# was resolved or rejected IS that decision, and a filed one is in the tracker.
#
# One rule, and it is here. It used to be CFOP.needsAction in nav.js, applied
# to the 80 newest investigations the browser had fetched, and a rule in the
# browser can only judge the rows the browser holds: on 2026-12-24 the Inbox
# said 0 while 132 investigations, back to August, had left that window
# undecided. The server can ask the question of every row.
#
# triage_action is empty on almost every investigation, by default. An empty
# one is not "untriaged" in any sense that asks for work; that reading is how
# a chat agent came to report a backlog of thousands the same day.
SETTLED_REMEDIATION_STATUSES = frozenset({'resolved', 'rejected', 'filed'})


def investigation_is_waiting(outcome, triage_action, remediation_status) -> bool:
    return (outcome == 'needs_action' and not triage_action
            and remediation_status not in SETTLED_REMEDIATION_STATUSES)


def _waiting_investigations(session, limit: Optional[int] = None) -> Tuple[List[Dict[str, Any]], int]:
    """Every investigation waiting on a human, newest first, and how many.

    ``limit`` caps the rows handed back; the count is always of all of them,
    because the number beside "Inbox" must not depend on how many rows the
    page chose to draw. No window on age: a row waits until it is decided.

    The candidates (needs_action, no verdict) are every such row there has
    been, most of them long settled by their remediation, so they are read as
    an id and the one findings key the link needs. A findings document runs
    to tens of kilobytes and the rail asks this once a minute; the full rows
    are loaded only for the ones returned.
    """
    candidates = (session.query(Investigation.id, Investigation.findings['remediation_id'])
                  .filter(Investigation.outcome == 'needs_action',
                          or_(Investigation.triage_action.is_(None), Investigation.triage_action == ''))
                  .order_by(Investigation.started_at.desc(), Investigation.id.desc()).all())
    named = {inv_id: _investigation_remediation_id({'remediation_id': rid}) for inv_id, rid in candidates}
    status = _remediation_statuses(session, named)
    waiting = [inv_id for inv_id, _ in candidates
               if investigation_is_waiting('needs_action', None, status.get(inv_id))]
    page = waiting if limit is None else waiting[:max(0, limit)]
    by_id: Dict[int, Any] = {}
    for part in _chunks(page):
        by_id.update((inv.id, inv) for inv in
                     session.query(Investigation).filter(Investigation.id.in_(part)))
    rows = [_investigation_list_row(by_id[i], status.get(i)) for i in page if i in by_id]
    return rows, len(waiting)


def _investigation_list_row(inv, remediation_status: Optional[str]) -> Dict[str, Any]:
    """One row of the investigations list, for the recent list and the waiting
    one alike. No findings: the drill-in carries those."""
    return {
        "id": inv.id,
        "started_at": inv.started_at.isoformat(),
        "completed_at": inv.completed_at.isoformat() if inv.completed_at else None,
        "trigger": inv.trigger,
        "outcome": inv.outcome,
        # The operator's verdict, distinct from the agent's
        # `outcome`. The list needs it so a row resolved by a human
        # stops sitting in the needs_action pile looking unhandled
        # (CFOP-65). The drill-in already returned it, which is what
        # made the omission easy to miss.
        "triage_action": inv.triage_action,
        "duration_seconds": inv.duration_seconds,
        "tool_calls_count": inv.tool_calls_count,
        # Where the recommendation went (CFOP-46): a queue row id,
        # and/or the inline proposer's PR — so the console list can
        # say "none" only when neither exists.
        "remediation_id": _investigation_remediation_id(inv.findings),
        "remediation_pr_url": _investigation_remediation_pr_url(inv.findings),
        # What became of that row (CFOP-709): a needs_action whose
        # remediation is resolved, rejected or filed has had its
        # decision made and is not waiting on anyone. None when
        # there is no row.
        "remediation_status": remediation_status,
        # Is this row waiting on a human (CFOP-879). Said outright so
        # that nobody has to work it out from the three fields above,
        # least of all from an empty triage_action, which nearly every
        # row has.
        "waiting": investigation_is_waiting(inv.outcome, inv.triage_action, remediation_status),
        # Which LLM wrote the report. The list used to drop
        # findings entirely, so the only place the model appeared
        # was a suffix inside the drawer — and only after opening
        # the row. Same string Slack prints as "Investigated by".
        "provider": _investigation_provider(inv.findings),
    }


def _investigation_remediation_pr_url(findings) -> Optional[str]:
    """URL of a PR opened during this investigation, or None.

    The inline unschedulable-pod path opens its PR directly and deliberately
    skips the queue (one fix, one driver) — the only trace is
    findings.remediation_proposal.remediation_pr. Surfacing it keeps the
    console's explicit "none proposed" copy true. A PR the model opened
    itself through github_create_pr lands in findings.opened_prs (CFOP-116).
    """
    f = findings if isinstance(findings, dict) else {}
    prop = f.get('remediation_proposal')
    pr = prop.get('remediation_pr') if isinstance(prop, dict) else None
    if isinstance(pr, dict) and pr.get('status') == 'opened' and pr.get('html_url'):
        return str(pr['html_url'])
    opened = f.get('opened_prs')
    if isinstance(opened, list) and opened and opened[-1]:
        return str(opened[-1])
    return None


_PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/\d+")


def _row_repos(payload) -> set:
    """Repos a row claims, lower-cased: top-level ``repo`` plus every FIX
    target's ``repo``. Kept as written — the slug, or the short name that
    ``_resolve_fix_repo`` exists for and older rows still carry."""
    p = payload if isinstance(payload, dict) else {}
    names = [p.get('repo')]
    for t in (p.get('targets') or []):
        if isinstance(t, dict):
            names.append(t.get('repo'))
    return {str(n).strip().lower() for n in names if n and str(n).strip()}


def _pr_url_named_by_row(payload) -> Optional[str]:
    """A PR in the row's own repo that its recommendation names, or None.

    Rows enqueued before CFOP-116 (and any path that still misses the tool
    result) carry a PR the model opened only as prose — "Merge PR #114
    (https://github.com/…/pull/114)". The link is real, so the read side
    surfaces it as ``named_pr_url``: a link, not a tracked PR. ``pr_url``
    stays the column, which is what the reconciler, the stamp path and the
    approve gate read — a recommendation that merely cites a PR must not
    close the gate. Restricted to the row's own repo (slug or short name,
    top-level or per target) so an upstream PR cited as context cannot pass
    for the fix.
    """
    repos = _row_repos(payload)
    if not repos:
        return None
    p = payload if isinstance(payload, dict) else {}
    for m in _PR_URL_RE.finditer(str(p.get('recommendation') or '')):
        slug = m.group(1).lower()
        if slug in repos or slug.split('/', 1)[1] in repos:
            return m.group(0)
    return None


def _tracker_field(result, name: str) -> Optional[str]:
    """``result.tracker.<name>`` as a string, tolerating any shape of result."""
    tr = result.get('tracker') if isinstance(result, dict) else None
    if not isinstance(tr, dict):
        return None
    val = tr.get(name)
    return str(val) if val not in (None, '') else None


def payload_carries_dedupe_key(payload, dedupe_key: str) -> bool:
    """The row's own key, or one that folded onto it (CFOP-453).

    Module-level and pure so the alias half is testable without a database:
    find_open_remediation_by_dedupe_key is the only caller in production.
    """
    if not isinstance(payload, dict) or not dedupe_key:
        return False
    if payload.get('dedupe_key') == dedupe_key:
        return True
    aliases = payload.get('dedupe_aliases')
    return isinstance(aliases, list) and dedupe_key in aliases


def remediation_row_dict(r) -> Dict[str, Any]:
    """Serialize a RemediationQueue row for the read API / operator console."""
    return {
        "id": r.id,
        "status": r.status,
        "remediation_class": r.remediation_class,
        "risk": r.risk,
        "confidence": r.confidence,
        "host_id": r.host_id,
        "investigation_id": r.investigation_id,
        "priority": r.priority,
        "attempts": r.attempts,
        "pr_url": r.pr_url,
        # A link the row does not track (CFOP-116); None once the column is set.
        "named_pr_url": None if r.pr_url else _pr_url_named_by_row(r.payload),
        "last_error": r.last_error,
        # The issue-tracker item this row was handed to (CFOP-170); None until
        # the tick files it. Read from result.tracker so there is no column.
        "tracker_url": _tracker_field(r.result, 'url'),
        "tracker_key": _tracker_field(r.result, 'key'),
        "tracker_state": _tracker_field(r.result, 'synced_status'),
        "result": r.result,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "claimed_at": r.claimed_at.isoformat() if r.claimed_at else None,
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        "payload": r.payload,
    }


class RemediationQueue(Base):
    """Queue of mechanizable recommendations handed off to the executor tier.

    Distinct lifecycle from InvestigationQueue: that queues investigations to
    *run*; this queues remediations to *execute*. A row is created from an
    investigation's structured hints (remediation_class/risk/confidence emitted
    by the worker). A disposable executor Job leases a row (status='claimed' +
    executor_job_name + claimed_at), acts, and drives it to a terminal state.
    The row IS the executor's state, so the Job stays stateless and a dead
    Job's stale lease is reaped back to 'queued' (see requeue_stale_remediations).

    Lifecycle (docs/REMEDIATION.md, "Remediation queue state machine"):
        queued -> claimed -> pr-open -> resolved (merged) | rejected (closed)
        claimed -> resolved (a host plan ran clean) | needs-human (parked)
        pr-open on entry when the investigation opened the PR itself (CFOP-116)
        claimed on entry for a console-confirmed host command (CFOP-442)
        retry: fail_remediation re-queues under the attempt cap, else
            needs-human; it never passes through 'failed'
        failed is terminal: the executor raised (CFOP-554), or a confirmed
            command exited non-zero
        needs-human -> filed (tracker) | queued (Approve)
        any state -> resolved | rejected (operator closes it in the console)
        'executing' and 'verifying' are in the status set but never written.
    Non-auto-eligible recommendations are recorded directly as 'needs-human'
    so the queue is the single ledger of everything that wants doing.
    """
    __tablename__ = 'remediation_queue'

    id = Column(Integer, primary_key=True, autoincrement=True)
    investigation_id = Column(Integer, nullable=True)  # source recommendation
    host_id = Column(String(64), nullable=False, default='default')
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    claimed_at = Column(TIMESTAMP, nullable=True)  # lease timestamp
    completed_at = Column(TIMESTAMP, nullable=True)

    remediation_class = Column(String(50), nullable=False)  # gitops-patch|k8s-action|node-action|manual
    risk = Column(String(20), nullable=False, default='high')  # conservative default
    confidence = Column(Float, nullable=True)
    status = Column(String(50), nullable=False, default='queued')
    priority = Column(Integer, default=5)  # 1=highest, 10=lowest
    attempts = Column(Integer, nullable=False, default=0)

    payload = Column(JSONB, nullable=False)  # self-contained work order (target, recommendation, context)
    result = Column(JSONB, nullable=True)    # what the executor did (commands, verification)
    pr_url = Column(String(500), nullable=True)
    executor_job_name = Column(String(253), nullable=True)  # lease holder (k8s name max 253)
    last_error = Column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            REMEDIATION_CLASS_CHECK_SQL,
            name='valid_remediation_class'),
        CheckConstraint("risk IN ('low', 'med', 'high')", name='valid_remediation_risk'),
        CheckConstraint(REMEDIATION_STATUS_CHECK_SQL, name='valid_remediation_status'),
        Index('idx_remediation_status', 'status'),
        Index('idx_remediation_lease', 'status', 'claimed_at'),
        Index('idx_remediation_investigation', 'investigation_id'),
        Index('idx_remediation_created', 'created_at',
              postgresql_using='btree', postgresql_ops={'created_at': 'DESC'}),
    )


class SuppressionPattern(Base):
    """Patterns to suppress alerts - learned from false positive triages."""
    __tablename__ = 'suppression_patterns'

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    service_name = Column(String(255), nullable=False)  # e.g., 'influxdb3-core'
    trigger_pattern = Column(String(500), nullable=False)  # substring match, e.g., 'health check failing'
    reason = Column(Text, nullable=True)  # Why this is being suppressed
    created_from_investigation_id = Column(Integer, nullable=True)  # Which investigation led to this
    active = Column(Boolean, default=True)
    expires_at = Column(TIMESTAMP, nullable=True)  # Optional auto-expiry

    __table_args__ = (
        Index('idx_suppress_service', 'service_name'),
        Index('idx_suppress_active', 'active', postgresql_where=text('active = true')),
    )


class DataFreshnessCheck(Base):
    """Configurable data freshness checks - observe pipeline health without auto-acting.

    Supports multiple check types:
    - influxdb_query: Query InfluxDB for latest timestamp per measurement
    - prometheus_metric: Check metric staleness via Prometheus
    - redis_key: Check Redis key TTL/age
    - http_endpoint: Check if endpoint returns recent data
    - mqtt_topic: Check last message timestamp on MQTT topic
    """
    __tablename__ = 'data_freshness_checks'

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)  # Human-readable name, e.g., "ESP Temperature Sensors"
    check_type = Column(String(50), nullable=False)  # influxdb_query, prometheus_metric, redis_key, http_endpoint, mqtt_topic
    description = Column(Text, nullable=True)  # What this check monitors

    # Check configuration - varies by type
    # influxdb_query: {db: "temperature_data", measurement: "esp_temperature", time_field: "time"}
    # prometheus_metric: {metric_name: "up", labels: {job: "mqtt"}, staleness_query: "..."}
    # redis_key: {key_pattern: "sensor:*:last_reading", host: "redis:6379"}
    # http_endpoint: {url: "http://service/health", json_path: "$.last_updated"}
    # mqtt_topic: {topic: "esp-sensor-hub/+/temperature", broker: "mosquitto"}
    check_config = Column(JSONB, nullable=False)

    # Threshold configuration
    stale_threshold_minutes = Column(Integer, nullable=False, default=10)  # Minutes before considered stale
    critical_threshold_minutes = Column(Integer, nullable=True)  # Optional: escalate if stale beyond this

    # Status tracking
    enabled = Column(Boolean, nullable=False, default=True)
    last_check_at = Column(TIMESTAMP, nullable=True)
    last_check_result = Column(JSONB, nullable=True)  # {success: bool, data_age_minutes: float, error: str}

    # Metadata
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), server_default=text('NOW()'))
    created_by = Column(String(100), nullable=True)  # user or 'auto-discovered'
    tags = Column(JSONB, nullable=True)  # For grouping, e.g., {"pipeline": "esp-sensors", "tier": "critical"}

    __table_args__ = (
        CheckConstraint("check_type IN ('influxdb_query', 'prometheus_metric', 'redis_key', 'http_endpoint', 'mqtt_topic')", name='valid_check_type'),
        CheckConstraint("jsonb_typeof(check_config) = 'object'", name='valid_check_config'),
        CheckConstraint("stale_threshold_minutes > 0", name='positive_threshold'),
        Index('idx_freshness_enabled', 'enabled', postgresql_where=text('enabled = true')),
        Index('idx_freshness_type', 'check_type'),
        Index('idx_freshness_last_check', 'last_check_at', postgresql_using='btree', postgresql_ops={'last_check_at': 'DESC'}),
    )


class Postmortem(Base):
    """Auto-generated postmortem reports - Phase 6.2 Root Cause Analysis."""
    __tablename__ = 'postmortems'

    id = Column(Integer, primary_key=True, autoincrement=True)
    investigation_id = Column(Integer, nullable=False)  # References investigations(id)
    host_id = Column(String(64), nullable=False, default='default')
    generated_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))

    # Timeline
    incident_start = Column(TIMESTAMP, nullable=False)
    incident_end = Column(TIMESTAMP, nullable=True)
    detection_time_seconds = Column(Float, nullable=True)  # Time from start to detection
    resolution_time_seconds = Column(Float, nullable=True)  # Time from detection to resolution

    # Impact
    services_affected = Column(JSONB, nullable=True)  # List of service names
    impact_summary = Column(Text, nullable=True)
    severity = Column(String(20), nullable=True)  # critical, high, medium, low

    # Root cause analysis
    root_cause = Column(JSONB, nullable=True)  # Structured RCA from investigation

    # Timeline of events
    timeline = Column(JSONB, nullable=True)  # Ordered list of events with timestamps

    # Actions taken
    actions_taken = Column(JSONB, nullable=True)  # What was done
    action_effectiveness = Column(JSONB, nullable=True)  # Did each action help?

    # Prevention
    prevention_recommendations = Column(JSONB, nullable=True)
    follow_up_tasks = Column(JSONB, nullable=True)

    # Status
    status = Column(String(20), nullable=False, default='draft')  # draft, reviewed, published
    reviewed_by = Column(String(100), nullable=True)
    reviewed_at = Column(TIMESTAMP, nullable=True)

    __table_args__ = (
        CheckConstraint("severity IN ('critical', 'high', 'medium', 'low')", name='valid_pm_severity'),
        CheckConstraint("status IN ('draft', 'reviewed', 'published')", name='valid_pm_status'),
        Index('idx_postmortem_investigation', 'investigation_id'),
        Index('idx_postmortem_generated', 'generated_at', postgresql_using='btree', postgresql_ops={'generated_at': 'DESC'}),
        Index('idx_postmortem_severity', 'severity'),
        Index('idx_postmortem_status', 'status'),
    )


class ConfigChange(Base):
    """Configuration change proposals and history - Phase 5 Self-Healing."""
    __tablename__ = 'config_changes'

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    config_type = Column(String(50), nullable=False)  # 'docker-compose', 'prometheus-rules', 'telegraf'
    target_file = Column(String(500), nullable=False)  # Full path to config file
    change_type = Column(String(50), nullable=False)  # 'resource_limit', 'alert_rule', 'health_check'
    service = Column(String(255), nullable=False)  # Service affected
    description = Column(Text, nullable=False)  # Human-readable description
    change_spec = Column(JSONB, nullable=False)  # Specification of the change
    reason = Column(Text, nullable=False)  # Why this change is needed
    proposed_diff = Column(Text, nullable=True)  # Unified diff preview
    original_content = Column(Text, nullable=True)  # Backup of original content
    status = Column(String(20), nullable=False, default='proposed')  # 'proposed', 'approved', 'applied', 'rejected', 'rolled_back', 'failed'
    applied_at = Column(TIMESTAMP, nullable=True)
    applied_by = Column(String(100), nullable=True)  # 'auto' or 'user:<name>'
    verification_result = Column(JSONB, nullable=True)  # Result of post-apply verification
    backup_path = Column(String(500), nullable=True)  # Path to backup file
    investigation_id = Column(Integer, nullable=True)  # Investigation that triggered this
    dedup_key = Column(String(255), nullable=True)  # MD5 hash for deduplication

    __table_args__ = (
        CheckConstraint("jsonb_typeof(change_spec) = 'object'", name='valid_change_spec'),
        CheckConstraint("status IN ('proposed', 'approved', 'applied', 'rejected', 'rolled_back', 'failed')", name='valid_config_status'),
        Index('idx_config_changes_status', 'status'),
        Index('idx_config_changes_created', 'created_at', postgresql_using='btree', postgresql_ops={'created_at': 'DESC'}),
        Index('idx_config_changes_type', 'config_type'),
        Index('idx_config_changes_service', 'service'),
        Index('idx_config_changes_dedup', 'dedup_key', 'status'),
    )


class NotificationChannel(Base):
    """Notification channel configuration - Phase 5.5 Alerting."""
    __tablename__ = 'notification_channels'

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    channel_type = Column(String(50), nullable=False)  # 'slack', 'pagerduty', 'email', 'ntfy'
    name = Column(String(255), nullable=False)  # User-friendly name
    enabled = Column(Boolean, nullable=False, default=True)
    config = Column(JSONB, nullable=False)  # Channel-specific config (webhook_url, api_key, etc.)
    severity_filter = Column(String(20), nullable=False, default='warning')  # Minimum severity: 'info', 'warning', 'critical'
    last_success_at = Column(TIMESTAMP, nullable=True)
    last_failure_at = Column(TIMESTAMP, nullable=True)
    failure_count = Column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint("jsonb_typeof(config) = 'object'", name='valid_channel_config'),
        CheckConstraint("channel_type IN ('slack', 'pagerduty', 'email', 'ntfy')", name='valid_channel_type'),
        CheckConstraint("severity_filter IN ('info', 'warning', 'critical')", name='valid_severity_filter'),
        Index('idx_notification_channels_type', 'channel_type'),
        Index('idx_notification_channels_enabled', 'enabled', postgresql_where=text('enabled = true')),
    )


class NotificationHistory(Base):
    """History of sent notifications for audit trail."""
    __tablename__ = 'notification_history'

    id = Column(Integer, primary_key=True, autoincrement=True)
    sent_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    channel_id = Column(Integer, nullable=False)  # FK to notification_channels
    channel_type = Column(String(50), nullable=False)  # Denormalized for queries
    severity = Column(String(20), nullable=False)  # 'info', 'warning', 'critical'
    title = Column(String(500), nullable=False)
    message = Column(Text, nullable=False)
    context = Column(JSONB, nullable=True)  # Additional context (investigation_id, etc.)
    success = Column(Boolean, nullable=False)
    error_message = Column(Text, nullable=True)
    read_at = Column(TIMESTAMP, nullable=True)  # When notification was marked as read

    __table_args__ = (
        CheckConstraint("severity IN ('info', 'warning', 'critical')", name='valid_notification_severity'),
        Index('idx_notification_history_sent', 'sent_at', postgresql_using='btree', postgresql_ops={'sent_at': 'DESC'}),
        Index('idx_notification_history_channel', 'channel_id'),
        Index('idx_notification_history_severity', 'severity'),
    )


class MetricSnapshot(Base):
    """Metric snapshots captured during investigations - Phase 6 Correlation Analysis."""
    __tablename__ = 'metric_snapshots'

    id = Column(Integer, primary_key=True, autoincrement=True)
    captured_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    host_id = Column(String(64), nullable=False, default='default')
    investigation_id = Column(Integer, nullable=True)  # FK to investigations (optional)
    snapshot_type = Column(String(50), nullable=False)  # 'health_check', 'investigation_start', 'investigation_end', 'anomaly'
    metrics = Column(JSONB, nullable=False)  # cpu, memory, disk, network, mqtt, service_latencies

    __table_args__ = (
        CheckConstraint("jsonb_typeof(metrics) = 'object'", name='valid_metrics'),
        CheckConstraint("snapshot_type IN ('health_check', 'investigation_start', 'investigation_end', 'anomaly', 'periodic')", name='valid_snapshot_type'),
        Index('idx_metric_snapshots_captured', 'captured_at', postgresql_using='btree', postgresql_ops={'captured_at': 'DESC'}),
        Index('idx_metric_snapshots_investigation', 'investigation_id'),
        Index('idx_metric_snapshots_type', 'snapshot_type'),
        Index('idx_metric_snapshots_host', 'host_id'),
        Index('idx_metric_snapshots_gin', 'metrics', postgresql_using='gin'),
    )


class ServiceCorrelation(Base):
    """Learned service correlations - which services fail together - Phase 6."""
    __tablename__ = 'service_correlations'

    id = Column(Integer, primary_key=True, autoincrement=True)
    first_seen = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    last_seen = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    service_a = Column(String(255), nullable=False)  # Primary service
    service_b = Column(String(255), nullable=False)  # Correlated service
    correlation_type = Column(String(50), nullable=False)  # 'cascade_failure', 'co_failure', 'dependency', 'resource_contention'
    occurrence_count = Column(Integer, nullable=False, default=1)
    avg_time_delta_seconds = Column(Float)  # Average time between service_a and service_b events
    correlation_details = Column(JSONB, nullable=False, default={})  # Additional context

    __table_args__ = (
        CheckConstraint("jsonb_typeof(correlation_details) = 'object'", name='valid_correlation_details'),
        CheckConstraint("correlation_type IN ('cascade_failure', 'co_failure', 'dependency', 'resource_contention')", name='valid_correlation_type'),
        Index('idx_service_correlations_services', 'service_a', 'service_b'),
        Index('idx_service_correlations_type', 'correlation_type'),
        Index('idx_service_correlations_count', 'occurrence_count', postgresql_using='btree', postgresql_ops={'occurrence_count': 'DESC'}),
        Index('idx_service_correlations_last', 'last_seen', postgresql_using='btree', postgresql_ops={'last_seen': 'DESC'}),
    )


class EventCorrelation(Base):
    """Correlated events found during analysis - Phase 6."""
    __tablename__ = 'event_correlations'

    id = Column(Integer, primary_key=True, autoincrement=True)
    detected_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    correlation_window_seconds = Column(Integer, nullable=False)  # Time window used for correlation
    event_a_type = Column(String(50), nullable=False)  # 'investigation', 'drift', 'metric_anomaly'
    event_a_id = Column(Integer, nullable=False)
    event_b_type = Column(String(50), nullable=False)
    event_b_id = Column(Integer, nullable=False)
    time_delta_seconds = Column(Float)  # Time between events (negative = B before A)
    correlation_strength = Column(Float)  # 0.0 to 1.0 based on frequency
    root_cause_candidate = Column(String(50))  # Which event is likely root cause: 'event_a', 'event_b', 'unknown'
    analysis_notes = Column(Text)

    __table_args__ = (
        CheckConstraint("event_a_type IN ('investigation', 'drift', 'metric_anomaly')", name='valid_event_a_type'),
        CheckConstraint("event_b_type IN ('investigation', 'drift', 'metric_anomaly')", name='valid_event_b_type'),
        Index('idx_event_correlations_detected', 'detected_at', postgresql_using='btree', postgresql_ops={'detected_at': 'DESC'}),
        Index('idx_event_correlations_events', 'event_a_type', 'event_a_id', 'event_b_type', 'event_b_id'),
        Index('idx_event_correlations_strength', 'correlation_strength', postgresql_using='btree', postgresql_ops={'correlation_strength': 'DESC'}),
    )


class ScheduledJob(Base):
    """Scheduled jobs for the cron scheduler."""
    __tablename__ = 'scheduled_jobs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    description = Column(Text)
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # Schedule type: 'interval', 'cron', 'once'
    schedule_type = Column(String(20), nullable=False)
    # For interval: seconds between runs
    interval_seconds = Column(Integer)
    # For cron: cron expression (e.g., "0 3 * * *" for 3am daily)
    cron_expr = Column(String(100))
    # For cron: timezone (e.g., "America/New_York")
    cron_tz = Column(String(50))
    # For once: timestamp to run at
    run_at = Column(TIMESTAMP)

    # Job type: 'monitoring_cycle', 'deep_analysis', 'custom_prompt'
    job_type = Column(String(50), nullable=False)
    # For custom_prompt: the prompt to send to the agent
    custom_prompt = Column(Text)
    # Optional host_id filter (null = all hosts)
    host_id = Column(String(64))

    # Execution state
    next_run_at = Column(TIMESTAMP)
    last_run_at = Column(TIMESTAMP)
    last_status = Column(String(20))  # 'ok', 'error', 'skipped', 'running'
    last_error = Column(Text)
    last_duration_seconds = Column(Float)
    run_count = Column(Integer, default=0)

    __table_args__ = (
        CheckConstraint("schedule_type IN ('interval', 'cron', 'once')", name='valid_schedule_type'),
        CheckConstraint("job_type IN ('monitoring_cycle', 'deep_analysis', 'custom_prompt')", name='valid_job_type'),
        Index('idx_scheduled_jobs_next_run', 'next_run_at', postgresql_using='btree'),
        Index('idx_scheduled_jobs_enabled', 'enabled'),
        Index('idx_scheduled_jobs_host', 'host_id'),
    )


class InvestigationLearning(Base):
    """
    Structured learnings extracted from investigations.

    Stores reusable patterns, insights, and solutions discovered during
    investigations. Unlike raw investigation data, these are distilled
    knowledge that can be directly applied to future issues.

    Inspired by OpenClaw's structured memory system.
    """
    __tablename__ = 'investigation_learnings'

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # Source tracking
    investigation_id = Column(Integer, nullable=True)  # Which investigation produced this
    host_id = Column(String(64), nullable=False, default='default')

    # Learning classification
    learning_type = Column(String(50), nullable=False)  # 'pattern', 'solution', 'root_cause', 'antipattern', 'insight'

    # Core content
    title = Column(String(500), nullable=False)  # Brief description
    description = Column(Text, nullable=False)  # Detailed explanation
    applies_when = Column(Text)  # Conditions when this learning applies
    solution_steps = Column(JSONB)  # For solution type: ordered steps

    # Categorization
    services = Column(JSONB)  # List of services this applies to
    tags = Column(JSONB)  # Flexible tags: ["memory", "restart", "docker"]
    category = Column(String(100))  # High-level category: "resource", "network", "config", "dependency"

    # Effectiveness tracking
    times_applied = Column(Integer, default=0)  # How many times this was used
    times_successful = Column(Integer, default=0)  # How many times it helped
    success_rate = Column(Float)  # Computed: times_successful / times_applied

    # Search vectors (for hybrid search)
    search_text = Column(Text)  # Combined text for FTS
    embedding_hash = Column(String(64))  # MD5 of search_text for cache dedup

    # Status
    verified = Column(Boolean, default=False)  # Manually verified as useful
    deprecated = Column(Boolean, default=False)  # No longer applicable

    __table_args__ = (
        CheckConstraint(
            "learning_type IN ('pattern', 'solution', 'root_cause', 'antipattern', 'insight')",
            name='valid_learning_type'
        ),
        Index('idx_learnings_type', 'learning_type'),
        Index('idx_learnings_created', 'created_at', postgresql_using='btree', postgresql_ops={'created_at': 'DESC'}),
        Index('idx_learnings_host', 'host_id'),
        Index('idx_learnings_investigation', 'investigation_id'),
        Index('idx_learnings_category', 'category'),
        Index('idx_learnings_success', 'success_rate', postgresql_using='btree', postgresql_ops={'success_rate': 'DESC'}),
        Index('idx_learnings_services_gin', 'services', postgresql_using='gin'),
        Index('idx_learnings_tags_gin', 'tags', postgresql_using='gin'),
    )


class LLMProviderState(Base):
    """
    Tracks LLM provider health and cooldown state.

    Used by LLMFallbackManager to persist cooldown state across agent restarts.
    Enables exponential backoff when providers fail (timeout, rate limit, etc).
    """
    __tablename__ = 'llm_provider_state'

    provider_key = Column(String(255), primary_key=True)  # e.g., "ollama/localhost/qwen3:14b"
    cooldown_until = Column(TIMESTAMP, nullable=True)  # NULL if not in cooldown
    error_count = Column(Integer, default=0)
    last_error_at = Column(TIMESTAMP, nullable=True)
    last_error_reason = Column(SQLText, nullable=True)  # 'timeout', 'rate_limit', 'auth', 'connection'
    last_success_at = Column(TIMESTAMP, nullable=True)
    updated_at = Column(TIMESTAMP, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class SweepReport(Base):
    """Proactive sweep results — stored per sweep cycle."""
    __tablename__ = 'sweep_reports'

    id = Column(Integer, primary_key=True, autoincrement=True)
    host_id = Column(String(64), nullable=False, default='default')
    swept_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    severity = Column(String(20), nullable=False)  # 'info', 'warning', 'critical'
    finding_count = Column(Integer, nullable=False, default=0)
    findings = Column(JSONB, nullable=False)  # list of {severity, finding, sweep_phase}
    summary = Column(Text, nullable=False)
    sweep_meta = Column(JSONB, nullable=True)  # provider, model, token usage, durations

    __table_args__ = (
        Index('idx_sweep_swept_at', 'swept_at', postgresql_using='btree', postgresql_ops={'swept_at': 'DESC'}),
        Index('idx_sweep_severity', 'severity'),
        Index('idx_sweep_host', 'host_id'),
        Index('idx_sweep_findings_gin', 'findings', postgresql_using='gin'),
        {'extend_existing': True}
    )


class ChatSession(Base):
    """Persisted chat conversations."""
    __tablename__ = 'chat_sessions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(TIMESTAMP, nullable=False, default=lambda: datetime.now(timezone.utc))
    title = Column(String(255), nullable=True)  # Auto-generated from first user message
    messages = Column(JSONB, nullable=False, default=list)  # [{role, content, backend?, model?, ts}]
    message_count = Column(Integer, nullable=False, default=0)
    # The seat this session runs on (CFOP-417): {seat, backend, model, source}.
    # Resolved once at creation from the chat / handoff scope, overridden by
    # the console chip for this session only. NULL on rows from before the
    # column existed, which the chat route reads as 'auto'.
    llm = Column(JSONB, nullable=True)

    __table_args__ = (
        Index('idx_chat_created', 'created_at', postgresql_using='btree', postgresql_ops={'created_at': 'DESC'}),
        {'extend_existing': True}
    )


# ============================= Connection Health Monitor ======================

class ConnectionHealthMonitor:
    """
    Fast PostgreSQL connection health monitoring.

    Used by ResilientKnowledgeBase to detect connection issues quickly
    and trigger failover to local buffering.
    """

    def __init__(self, engine, check_interval: int = 10, failure_threshold: int = 2):
        """
        Initialize health monitor.

        Args:
            engine: SQLAlchemy engine to monitor
            check_interval: Seconds between health checks (cached)
            failure_threshold: Consecutive failures before marking unhealthy
        """
        self.engine = engine
        self.check_interval = check_interval
        self.failure_threshold = failure_threshold
        self._last_check = 0.0
        self._is_healthy = True
        self._consecutive_failures = 0
        self._lock = threading.Lock()

    def is_healthy(self) -> bool:
        """
        Check if connection is healthy (cached with TTL).

        Returns:
            True if database is reachable, False otherwise
        """
        now = time.time()
        if now - self._last_check < self.check_interval:
            return self._is_healthy

        with self._lock:
            # Double-check after acquiring lock
            if now - self._last_check < self.check_interval:
                return self._is_healthy

            self._last_check = now
            try:
                # Fast check - just test connection
                with self.engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
                    conn.commit()
                if not self._is_healthy:
                    _log("info", "PostgreSQL connection restored",
                         previous_failures=self._consecutive_failures)
                self._is_healthy = True
                self._consecutive_failures = 0
            except Exception as e:
                self._consecutive_failures += 1
                # Only mark unhealthy after threshold consecutive failures
                if self._consecutive_failures >= self.failure_threshold:
                    if self._is_healthy:
                        _log("warn", "PostgreSQL marked unhealthy",
                             error=str(e),
                             consecutive_failures=self._consecutive_failures)
                    self._is_healthy = False

        return self._is_healthy

    def mark_unhealthy(self):
        """Immediately mark connection as unhealthy (called on operation failure)."""
        with self._lock:
            self._is_healthy = False
            self._consecutive_failures += 1
            _log("warn", "PostgreSQL marked unhealthy (operation failure)",
                 consecutive_failures=self._consecutive_failures)

    def get_status(self) -> Dict[str, Any]:
        """Get current health status."""
        return {
            "healthy": self._is_healthy,
            "consecutive_failures": self._consecutive_failures,
            "last_check": self._last_check
        }


# ============================= Knowledge Base =================================

class KnowledgeBase:
    """
    Autonomous SRE Knowledge Base - Phase 4.

    Stores system profiles, baselines, drift events, and investigation learnings.
    NO RULES. Pure observation and learning.
    """

    def __init__(self, db_url: Optional[str] = None, host_id: Optional[str] = None):
        """Initialize knowledge base with PostgreSQL connection."""
        if db_url is None:
            # Read from environment
            db_type = os.getenv("KNOWLEDGE_BASE_DB_TYPE", "postgresql")
            if db_type != "postgresql":
                raise ValueError(f"Phase 4 requires PostgreSQL, got: {db_type}")

            host = os.getenv("KNOWLEDGE_BASE_PG_HOST", "localhost")
            port = os.getenv("KNOWLEDGE_BASE_PG_PORT", "5432")
            database = os.getenv("KNOWLEDGE_BASE_PG_DATABASE", "sre_knowledge")
            user = os.getenv("KNOWLEDGE_BASE_PG_USER", "sre_agent")
            password = os.getenv("KNOWLEDGE_BASE_PG_PASSWORD", "")

            db_url = f"postgresql://{user}:{password}@{host}:{port}/{database}"

        # Host ID for multi-host support (defaults to 'default' for backwards compatibility)
        if host_id is None:
            host_id = os.getenv("SENTINEL_HOST_ID", "default")
        self.host_id = host_id

        self.db_url = db_url
        self.engine = create_engine(
            sqlalchemy_url(db_url),
            poolclass=QueuePool,
            pool_size=5,
            max_overflow=10,
            pool_pre_ping=True,
        )
        self.Session = sessionmaker(bind=self.engine)

        self.apply_remediation_policy(None)

        _log("info", "Knowledge base initialized", db_type="postgresql", host_id=self.host_id)

    def apply_remediation_policy(self, rcfg=None) -> None:
        """Install live auto-eligibility / reaper knobs from a remediation config block."""
        self._remediation_policy = resolve_auto_policy(rcfg)

    def remediation_policy(self) -> RemediationPolicy:
        return getattr(self, '_remediation_policy', resolve_auto_policy(None))

    def is_auto_eligible(self, remediation_class: str, risk: str, confidence) -> bool:
        policy = self.remediation_policy()
        return remediation_is_auto_eligible(
            remediation_class, risk, confidence,
            classes=policy.auto_classes,
            min_confidence=policy.min_confidence,
        )

    def initialize_schema(self):
        """Create all tables if they don't exist.

        Returns True when the schema is fully ensured. False means the
        investigations.outcome CHECK could not be widened to the current
        vocabulary — the tables exist and are usable, but writes of a
        newly-added outcome would be rejected, so callers should not latch this
        as "initialized" (ResilientKnowledgeBase retries on that signal).
        """
        Base.metadata.create_all(self.engine)
        # Ensure investigation_embeddings exists BEFORE ensure_fts_schema, which
        # ALTERs it. Until CFOP-31's fresh-install demo, nothing ever created
        # this table (the production DB predates the code and was built by
        # hand), so on every new install store_investigation_embedding and the
        # similar-investigation search both failed silently — the
        # institutional-memory feature was dead exactly where it was being
        # shown off.
        self._ensure_investigation_embeddings_table()
        # Ensure FTS columns exist (added after initial schema)
        self.ensure_fts_schema()
        # Ensure learning_embeddings table exists for semantic search on learnings
        self._ensure_learning_embeddings_table()
        # embedding_cache is written by EmbeddingCache._put_to_db, which (like
        # everything touching this table before CFOP-54) only ever existed in
        # the hand-built production DB — fresh installs lost the persistent
        # cache silently because the read/write failures are debug-level.
        self._ensure_embedding_cache_table()
        # create_all never adds a column to an existing table, and every ORM
        # read of Investigation selects alert_id — so this must succeed before
        # the first one, or report failure so ResilientKB retries.
        alert_col_ok = self._ensure_investigation_alert_id_column()
        # Same shape: chat_sessions.llm (CFOP-417) is selected by every ORM
        # read of ChatSession, so a database from before it must grow it.
        llm_col_ok = self._ensure_chat_session_llm_column()
        # Widen investigations.outcome CHECK if the vocabulary grew since this
        # database was created (create_all never alters an existing table)
        outcome_ok = self._ensure_outcome_constraint()
        # Same problem, same shape, different table: remediation_queue's class
        # CHECK was written when there were four classes (CFOP-61 added a fifth).
        class_ok = self._ensure_remediation_class_constraint()
        status_ok = self._ensure_remediation_status_constraint()
        # Third table, same shape: investigation_events' type CHECK was written
        # with four types (CFOP-37 added cockpit_session for session write-back).
        event_ok = self._ensure_event_type_constraint()
        _log("info", "Knowledge base schema initialized",
             outcome_constraint_ok=outcome_ok, remediation_class_constraint_ok=class_ok,
             remediation_status_constraint_ok=status_ok, event_type_constraint_ok=event_ok,
             alert_id_column_ok=alert_col_ok, chat_llm_column_ok=llm_col_ok)
        return outcome_ok and class_ok and status_ok and event_ok and alert_col_ok and llm_col_ok

    def _ensure_investigation_alert_id_column(self) -> bool:
        """Add investigations.alert_id to a database created before CFOP-216.

        Nullable with no default, so on an existing table this is a catalog
        change rather than a rewrite — the same shape event_runtime used for
        its own alert_id column (CFOP-215). Checked first: even a no-op ALTER
        takes an ACCESS EXCLUSIVE lock, and this runs on every start.
        """
        try:
            with self.session_scope() as session:
                present = session.execute(text("""
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'investigations' AND column_name = 'alert_id'
                """)).fetchone()
                if present:
                    return True
                _log("info", "Adding investigations.alert_id")
                session.execute(text(
                    "ALTER TABLE investigations ADD COLUMN IF NOT EXISTS alert_id TEXT"
                ))
            return True
        except Exception as e:
            _log("error", "Could not add investigations.alert_id; investigation reads will fail "
                          "until it exists", error=str(e))
            return False

    def _ensure_chat_session_llm_column(self) -> bool:
        """Add chat_sessions.llm to a database created before CFOP-417.

        Nullable JSONB with no default: a catalog change, not a rewrite, like
        investigations.alert_id above. Checked first for the same reason —
        even a no-op ALTER takes an ACCESS EXCLUSIVE lock on every start.
        """
        try:
            with self.session_scope() as session:
                present = session.execute(text("""
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'chat_sessions' AND column_name = 'llm'
                """)).fetchone()
                if present:
                    return True
                _log("info", "Adding chat_sessions.llm")
                session.execute(text(
                    "ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS llm JSONB"
                ))
            return True
        except Exception as e:
            _log("error", "Could not add chat_sessions.llm; chat session reads will fail "
                          "until it exists", error=str(e))
            return False

    def _ensure_outcome_constraint(self) -> bool:
        """Rebuild investigations.valid_outcome to match VALID_OUTCOMES.

        ``create_all`` only ever *creates* a table, so a database created before
        an outcome joined the vocabulary keeps the narrower CHECK and rejects
        the new value outright. That is not hypothetical: 'needs_action' was
        missing, which is what made normalize_outcome()'s coercion to
        'monitoring' load-bearing (CFOP-20).

        This runs at startup, in the same process that goes on to write
        investigations, so the widening necessarily precedes the first write
        that needs it. Doing it here rather than as a hand-run ALTER is
        deliberate: a merge to main builds and rolls the image automatically,
        so there is no window in which to run the migration by hand first.
        """
        try:
            with self.session_scope() as session:
                current = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_outcome'
                      AND c.conrelid = to_regclass('investigations')
                """)).scalar()

                # Common path: already admits every outcome we can emit. Skip,
                # so a normal restart takes no lock on the investigations table.
                # See constraint_admits_outcomes() for why this compares
                # literals rather than the constraint text.
                if constraint_admits_outcomes(current, VALID_OUTCOMES):
                    return True

                _log("info", "Widening investigations.valid_outcome CHECK",
                     existing=current, outcomes=sorted(VALID_OUTCOMES))
                session.execute(text(
                    "ALTER TABLE investigations DROP CONSTRAINT IF EXISTS valid_outcome"
                ))
                session.execute(text(
                    f"ALTER TABLE investigations ADD CONSTRAINT valid_outcome CHECK ({OUTCOME_CHECK_SQL})"
                ))

            # Verify in a fresh transaction. A silent failure here would turn a
            # mislabelling bug into a persistence bug — writes of the new value
            # would raise instead of being coerced — so this is loud on purpose.
            with self.session_scope() as session:
                after = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_outcome'
                      AND c.conrelid = to_regclass('investigations')
                """)).scalar()
            if not constraint_admits_outcomes(after, VALID_OUTCOMES):
                present = set(_SQL_STRING_LITERAL.findall(after or ""))
                missing = sorted(VALID_OUTCOMES - present)
                _log("error", "investigations.valid_outcome still rejects known outcomes; "
                              "investigations with these outcomes will fail to persist",
                     missing=missing, constraint=after)
                return False
            _log("info", "investigations.valid_outcome up to date", constraint=after)
            return True
        except Exception as e:
            _log("error", "Could not ensure investigations.valid_outcome constraint", error=str(e))
            return False

    def _ensure_remediation_status_constraint(self) -> bool:
        """Rebuild remediation_queue.valid_remediation_status to match
        _REMEDIATION_STATUSES (CFOP-170 added 'filed').

        Same shape as _ensure_remediation_class_constraint, for the same
        reason: create_all never alters, so a database made before a status
        joined the vocabulary keeps the narrower CHECK and the first
        hand-off would die on it inside the worker tick.
        """
        wanted = set(_REMEDIATION_STATUSES)
        try:
            with self.session_scope() as session:
                current = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_remediation_status'
                      AND c.conrelid = to_regclass('remediation_queue')
                """)).scalar()
                if constraint_admits_outcomes(current, wanted):
                    return True
                _log("info", "Widening remediation_queue.valid_remediation_status CHECK",
                     existing=current, statuses=list(_REMEDIATION_STATUSES))
                session.execute(text(
                    "ALTER TABLE remediation_queue "
                    "DROP CONSTRAINT IF EXISTS valid_remediation_status"
                ))
                session.execute(text(
                    "ALTER TABLE remediation_queue ADD CONSTRAINT "
                    f"valid_remediation_status CHECK ({REMEDIATION_STATUS_CHECK_SQL})"
                ))
            with self.session_scope() as session:
                after = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_remediation_status'
                      AND c.conrelid = to_regclass('remediation_queue')
                """)).scalar()
            if not constraint_admits_outcomes(after, wanted):
                present = set(_SQL_STRING_LITERAL.findall(after or ""))
                _log("error", "remediation_queue.valid_remediation_status still rejects "
                              "known statuses; the tracker hand-off will fail to persist",
                     missing=sorted(wanted - present), constraint=after)
                return False
            _log("info", "remediation_queue.valid_remediation_status up to date", constraint=after)
            return True
        except Exception as e:
            _log("error", "Could not ensure remediation_queue.valid_remediation_status constraint",
                 error=str(e))
            return False

    def _ensure_remediation_class_constraint(self) -> bool:
        """Rebuild remediation_queue.valid_remediation_class to match
        _REMEDIATION_CLASSES.

        Exactly the CFOP-20 problem on a second table: ``create_all`` only
        ever *creates*, so a database made before a class joined the
        vocabulary keeps the narrower CHECK. Found in review of PR #150 —
        ``normalize_remediation_fields`` would pass 'k8s-imperative' through
        and the INSERT would then die on a four-class CHECK, with
        ``_maybe_queue_remediation`` swallowing the exception into None. The
        class whose entire purpose is to PARK a row would have silently
        failed to record one.

        Runs at startup in the process that goes on to write the queue, so
        the widening precedes the first write that needs it.
        """
        try:
            with self.session_scope() as session:
                current = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_remediation_class'
                      AND c.conrelid = to_regclass('remediation_queue')
                """)).scalar()

                # Nothing to do on the common restart. constraint_admits_outcomes
                # is vocabulary-agnostic — it compares the set of quoted
                # literals, which is what makes it reusable here.
                if constraint_admits_outcomes(current, set(_REMEDIATION_CLASSES)):
                    return True

                _log("info", "Widening remediation_queue.valid_remediation_class CHECK",
                     existing=current, classes=sorted(_REMEDIATION_CLASSES))
                session.execute(text(
                    "ALTER TABLE remediation_queue "
                    "DROP CONSTRAINT IF EXISTS valid_remediation_class"
                ))
                session.execute(text(
                    "ALTER TABLE remediation_queue ADD CONSTRAINT "
                    f"valid_remediation_class CHECK ({REMEDIATION_CLASS_CHECK_SQL})"
                ))

            # Verify in a fresh transaction, loudly: a silent failure here
            # turns a classification change into a persistence failure.
            with self.session_scope() as session:
                after = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_remediation_class'
                      AND c.conrelid = to_regclass('remediation_queue')
                """)).scalar()
            if not constraint_admits_outcomes(after, set(_REMEDIATION_CLASSES)):
                present = set(_SQL_STRING_LITERAL.findall(after or ""))
                missing = sorted(set(_REMEDIATION_CLASSES) - present)
                _log("error", "remediation_queue.valid_remediation_class still rejects "
                              "known classes; remediations of these classes will fail "
                              "to persist", missing=missing, constraint=after)
                return False
            _log("info", "remediation_queue.valid_remediation_class up to date",
                 constraint=after)
            return True
        except Exception as e:
            _log("error", "Could not ensure remediation_queue.valid_remediation_class "
                          "constraint", error=str(e))
            return False

    def _ensure_event_type_constraint(self) -> bool:
        """Rebuild investigation_events.valid_event_type to match
        VALID_EVENT_TYPES.

        The CFOP-20 problem for the third time, and the third table it has
        bitten: ``create_all`` only ever *creates*, so every database that
        predates a new event type keeps the CHECK that rejects it. Caught in
        review of CFOP-37, before it shipped — the cockpit write-back writes
        ``cockpit_session``, the four-value CHECK would have refused the
        INSERT, the endpoint would have 500'd, and the operator would have
        seen "the session was NOT recorded" at the end of every session.

        Unit tests could not have found it: they fake the knowledge base, so
        nothing in the suite ever inserts into this table. The guard that does
        find it is the contract test asserting COCKPIT_SESSION_EVENT appears in
        the rendered constraint.
        """
        try:
            with self.session_scope() as session:
                current = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_event_type'
                      AND c.conrelid = to_regclass('investigation_events')
                """)).scalar()

                if constraint_admits_outcomes(current, set(VALID_EVENT_TYPES)):
                    return True

                _log("info", "Widening investigation_events.valid_event_type CHECK",
                     existing=current, types=sorted(VALID_EVENT_TYPES))
                session.execute(text(
                    "ALTER TABLE investigation_events "
                    "DROP CONSTRAINT IF EXISTS valid_event_type"
                ))
                session.execute(text(
                    "ALTER TABLE investigation_events ADD CONSTRAINT "
                    f"valid_event_type CHECK ({EVENT_TYPE_CHECK_SQL})"
                ))

            with self.session_scope() as session:
                after = session.execute(text("""
                    SELECT pg_get_constraintdef(c.oid)
                    FROM pg_constraint c
                    WHERE c.conname = 'valid_event_type'
                      AND c.conrelid = to_regclass('investigation_events')
                """)).scalar()
            if not constraint_admits_outcomes(after, set(VALID_EVENT_TYPES)):
                present = set(_SQL_STRING_LITERAL.findall(after or ""))
                missing = sorted(set(VALID_EVENT_TYPES) - present)
                _log("error", "investigation_events.valid_event_type still rejects known "
                              "event types; events of these types will fail to persist",
                     missing=missing, constraint=after)
                return False
            _log("info", "investigation_events.valid_event_type up to date", constraint=after)
            return True
        except Exception as e:
            _log("error", "Could not ensure investigation_events.valid_event_type "
                          "constraint", error=str(e))
            return False

    def _ensure_investigation_embeddings_table(self):
        """Create investigation_embeddings if it doesn't exist.

        Mirrors _ensure_learning_embeddings_table. The UNIQUE on
        investigation_id is load-bearing: store_investigation_embedding
        upserts with ON CONFLICT (investigation_id). search_tsv is created
        here directly; ensure_fts_schema keeps backfilling it for databases
        that predate the column.
        """
        try:
            from sqlalchemy import text
            with self.session_scope() as session:
                session.execute(text("""
                    CREATE TABLE IF NOT EXISTS investigation_embeddings (
                        id SERIAL PRIMARY KEY,
                        investigation_id INTEGER NOT NULL UNIQUE
                            REFERENCES investigations(id) ON DELETE CASCADE,
                        embedding vector(768),
                        embedding_model VARCHAR(100) NOT NULL,
                        embedding_text TEXT NOT NULL,
                        search_tsv tsvector,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """))
                session.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_investigation_embeddings_vector
                    ON investigation_embeddings USING hnsw (embedding vector_cosine_ops)
                    WITH (m = 16, ef_construction = 64)
                """))
                session.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_investigation_embeddings_tsv
                    ON investigation_embeddings USING gin (search_tsv)
                """))
                session.commit()
        except Exception as e:
            _log("error", "investigation_embeddings table setup failed", error=str(e))

    def _ensure_embedding_cache_table(self):
        """Create embedding_cache if it doesn't exist.

        Schema mirrors the hand-built production table exactly: embedding is
        TEXT, not vector — EmbeddingCache._put_to_db binds a string literal
        and _get_from_db json-parses it back, so a vector column here would
        diverge from what the only reader/writer expects.
        """
        try:
            from sqlalchemy import text
            with self.session_scope() as session:
                session.execute(text("""
                    CREATE TABLE IF NOT EXISTS embedding_cache (
                        hash_key VARCHAR(64) PRIMARY KEY,
                        embedding_model VARCHAR(100) NOT NULL,
                        embedding TEXT NOT NULL,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """))
                session.commit()
        except Exception as e:
            _log("error", "embedding_cache table setup failed", error=str(e))

    def _ensure_learning_embeddings_table(self):
        """Create learning_embeddings table if it doesn't exist."""
        try:
            from sqlalchemy import text
            with self.session_scope() as session:
                session.execute(text("""
                    CREATE TABLE IF NOT EXISTS learning_embeddings (
                        id SERIAL PRIMARY KEY,
                        learning_id INTEGER NOT NULL UNIQUE REFERENCES investigation_learnings(id) ON DELETE CASCADE,
                        embedding vector(768),
                        embedding_model VARCHAR(100) NOT NULL,
                        embedding_text TEXT NOT NULL,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """))
                session.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_learning_embeddings_lid
                    ON learning_embeddings (learning_id)
                """))
                session.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_learning_embeddings_vector
                    ON learning_embeddings USING hnsw (embedding vector_cosine_ops)
                    WITH (m = 16, ef_construction = 64)
                """))
                session.commit()
        except Exception as e:
            _log("debug", "learning_embeddings table setup", note=str(e))

    def register_host(self, name: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None):
        """Register or update this host in the hosts table."""
        import socket
        if name is None:
            # Try HOST_HOSTNAME env var first (set by docker-compose), then socket.gethostname()
            name = os.getenv("HOST_HOSTNAME") or socket.gethostname()
        if metadata is None:
            metadata = {}

        with self.session_scope() as session:
            # Upsert host record
            result = session.execute(text("""
                INSERT INTO hosts (id, name, metadata, first_seen, last_seen)
                VALUES (:id, :name, :metadata, NOW(), NOW())
                ON CONFLICT (id) DO UPDATE SET
                    name = EXCLUDED.name,
                    last_seen = NOW(),
                    metadata = hosts.metadata || EXCLUDED.metadata
                RETURNING id
            """), {
                'id': self.host_id,
                'name': name,
                'metadata': json.dumps(metadata)
            })
            _log("info", "Host registered", host_id=self.host_id, name=name)

    def heartbeat(self):
        """Update last_seen timestamp for this host. Also re-registers if host was deleted."""
        # Just call register_host - it uses upsert so it will create if missing or update if exists
        self.register_host()

    def get_host_config(self) -> Dict[str, Any]:
        """Get configuration for this host from the metadata.config field.

        Returns configuration dict with defaults:
        - display_name: Friendly display name
        - excluded_services: List of services to exclude from health checks
        - health_check_urls: Dict of service -> URL overrides
        - monitoring_enabled: Whether monitoring is enabled for this host
        - notes: Optional notes about this host
        """
        with self.session_scope() as session:
            result = session.execute(text("""
                SELECT metadata FROM hosts WHERE id = :host_id
            """), {'host_id': self.host_id}).fetchone()

            if not result or not result[0]:
                return {
                    'display_name': '',
                    'excluded_services': [],
                    'health_check_urls': {},
                    'monitoring_enabled': True,
                    'notes': ''
                }

            metadata = result[0]
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except json.JSONDecodeError:
                    metadata = {}

            config = metadata.get('config', {})
            return {
                'display_name': config.get('display_name', ''),
                'excluded_services': config.get('excluded_services', []),
                'health_check_urls': config.get('health_check_urls', {}),
                'monitoring_enabled': config.get('monitoring_enabled', True),
                'notes': config.get('notes', '')
            }

    @contextmanager
    def session_scope(self):
        """Provide a transactional scope for database operations."""
        session = self.Session()
        try:
            yield session
            session.commit()
        except Exception as e:
            session.rollback()
            _log("error", "Database transaction failed", error=str(e))
            raise
        finally:
            session.close()

    # ========================= Bootstrap & Discovery ==========================

    def record_system_profile(self, os_type: str, architecture: str, hostname: str, profile: Dict[str, Any]) -> int:
        """Record system profile from bootstrap discovery."""
        with self.session_scope() as session:
            system_profile = SystemProfile(
                os_type=os_type,
                architecture=architecture,
                hostname=hostname,
                profile=profile
            )
            session.add(system_profile)
            session.flush()
            profile_id = system_profile.id
            _log("info", "System profile recorded", profile_id=profile_id, os=os_type, arch=architecture)
            return profile_id

    def get_latest_system_profile(self) -> Optional[Dict[str, Any]]:
        """Get the most recent system profile."""
        with self.session_scope() as session:
            profile = session.query(SystemProfile).order_by(SystemProfile.discovered_at.desc()).first()
            if profile:
                return {
                    "id": profile.id,
                    "discovered_at": profile.discovered_at.isoformat(),
                    "os_type": profile.os_type,
                    "architecture": profile.architecture,
                    "hostname": profile.hostname,
                    "profile": profile.profile
                }
            return None

    def update_system_purpose(self, purpose_description: str, purpose_details: Dict[str, Any]) -> int:
        """Update or create system purpose."""
        with self.session_scope() as session:
            # Get existing purpose (should be only one)
            purpose = session.query(SystemPurpose).first()

            if purpose:
                purpose.purpose_description = purpose_description
                purpose.purpose_details = purpose_details
                purpose.last_updated = datetime.now(timezone.utc)
                purpose_id = purpose.id
                _log("info", "System purpose updated", purpose_id=purpose_id)
            else:
                purpose = SystemPurpose(
                    purpose_description=purpose_description,
                    purpose_details=purpose_details
                )
                session.add(purpose)
                session.flush()
                purpose_id = purpose.id
                _log("info", "System purpose created", purpose_id=purpose_id)

            return purpose_id

    def get_system_purpose(self) -> Optional[Dict[str, Any]]:
        """Get current system purpose."""
        with self.session_scope() as session:
            purpose = session.query(SystemPurpose).first()
            if purpose:
                return {
                    "id": purpose.id,
                    "learned_at": purpose.learned_at.isoformat(),
                    "last_updated": purpose.last_updated.isoformat(),
                    "purpose_description": purpose.purpose_description,
                    "purpose_details": purpose.purpose_details
                }
            return None

    # ============================= Baseline Management =========================

    def update_baseline(self, service_name: str, expected_state: str, baseline_metrics: Dict[str, Any]) -> int:
        """Update or create baseline for a service (scoped to this host)."""
        with self.session_scope() as session:
            # Query scoped to this host
            baseline = session.query(BaselineState).filter_by(
                host_id=self.host_id,
                service_name=service_name
            ).first()

            if baseline:
                baseline.expected_state = expected_state
                baseline.baseline_metrics = baseline_metrics
                baseline.last_updated = datetime.now(timezone.utc)
                baseline_id = baseline.id
                _log("info", "Baseline updated", host_id=self.host_id, service=service_name, state=expected_state)
            else:
                baseline = BaselineState(
                    host_id=self.host_id,
                    service_name=service_name,
                    expected_state=expected_state,
                    baseline_metrics=baseline_metrics
                )
                session.add(baseline)
                session.flush()
                baseline_id = baseline.id
                _log("info", "Baseline created", host_id=self.host_id, service=service_name, state=expected_state)

            return baseline_id

    def get_baseline(self, service_name: Optional[str] = None) -> Dict[str, Any]:
        """Get baseline for a service or all services (scoped to this host)."""
        with self.session_scope() as session:
            if service_name:
                baseline = session.query(BaselineState).filter_by(
                    host_id=self.host_id,
                    service_name=service_name
                ).first()
                if baseline:
                    return {
                        "service_name": baseline.service_name,
                        "established_at": baseline.established_at.isoformat(),
                        "last_updated": baseline.last_updated.isoformat(),
                        "expected_state": baseline.expected_state,
                        "baseline_metrics": baseline.baseline_metrics
                    }
                return {}
            else:
                # Get all baselines for this host
                baselines = session.query(BaselineState).filter_by(host_id=self.host_id).all()
                return {
                    b.service_name: {
                        "established_at": b.established_at.isoformat(),
                        "last_updated": b.last_updated.isoformat(),
                        "expected_state": b.expected_state,
                        "baseline_metrics": b.baseline_metrics
                    }
                    for b in baselines
                }

    # ============================= Drift Detection ============================

    def record_drift_event(self, drift_type: str, description: str, drift_details: Dict[str, Any]) -> int:
        """Record a drift event (scoped to this host)."""
        with self.session_scope() as session:
            drift = DriftEvent(
                host_id=self.host_id,
                drift_type=drift_type,
                description=description,
                drift_details=drift_details
            )
            session.add(drift)
            session.flush()
            drift_id = drift.id
            _log("info", "Drift event recorded", host_id=self.host_id, drift_id=drift_id, type=drift_type)
            return drift_id

    def get_uninvestigated_drift_events(self) -> List[Dict[str, Any]]:
        """Get drift events that haven't been investigated yet."""
        with self.session_scope() as session:
            drifts = session.query(DriftEvent).filter_by(investigated=False).order_by(DriftEvent.detected_at.desc()).all()
            return [
                {
                    "id": d.id,
                    "detected_at": d.detected_at.isoformat(),
                    "drift_type": d.drift_type,
                    "description": d.description,
                    "drift_details": d.drift_details
                }
                for d in drifts
            ]

    def mark_drift_investigated(self, drift_id: int, purpose_understood: bool, baseline_updated: bool):
        """Mark a drift event as investigated."""
        with self.session_scope() as session:
            drift = session.query(DriftEvent).filter_by(id=drift_id).first()
            if drift:
                drift.investigated = True
                drift.purpose_understood = purpose_understood
                drift.baseline_updated = baseline_updated
                _log("info", "Drift marked investigated", drift_id=drift_id)

    def bulk_acknowledge_drift(self, drift_type: Optional[str] = None, before_id: Optional[int] = None) -> int:
        """Bulk acknowledge drift events. Returns count of acknowledged events."""
        with self.session_scope() as session:
            query = session.query(DriftEvent).filter_by(investigated=False)
            if drift_type:
                query = query.filter_by(drift_type=drift_type)
            if before_id:
                query = query.filter(DriftEvent.id <= before_id)
            count = query.update({
                DriftEvent.investigated: True,
                DriftEvent.purpose_understood: True
            }, synchronize_session=False)
            _log("info", "Bulk acknowledged drift", count=count, type=drift_type)
            return count

    # ============================= Sweep Reports =============================

    def store_sweep_report(self, severity: str, findings: List[Dict[str, Any]],
                           summary: str, sweep_meta: Optional[Dict[str, Any]] = None) -> int:
        """Store a sweep report. Each finding gets a stable ID for safe updates."""
        # Assign stable IDs so updates don't depend on brittle array indices
        for f in findings:
            if 'id' not in f:
                key = f.get('finding', '') + f.get('sweep_phase', '')
                f['id'] = hashlib.md5(key.encode()).hexdigest()[:8]
        with self.session_scope() as session:
            report = SweepReport(
                host_id=self.host_id,
                severity=severity,
                finding_count=len(findings),
                findings=findings,
                summary=summary,
                sweep_meta=sweep_meta or {}
            )
            session.add(report)
            session.flush()
            report_id = report.id
            _log("info", "Sweep report stored", report_id=report_id, severity=severity, findings=len(findings))
            return report_id

    def get_recent_sweep_reports(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Get recent sweep reports, newest first."""
        with self.session_scope() as session:
            reports = session.query(SweepReport).order_by(
                SweepReport.swept_at.desc()
            ).limit(limit).all()
            return [
                {
                    'id': r.id,
                    'swept_at': r.swept_at.isoformat(),
                    'severity': r.severity,
                    'finding_count': r.finding_count,
                    'findings': r.findings,
                    'summary': r.summary,
                    'sweep_meta': r.sweep_meta
                }
                for r in reports
            ]

    def get_sweep_report(self, report_id: int) -> Optional[Dict[str, Any]]:
        """Get a single sweep report by ID."""
        with self.session_scope() as session:
            r = session.query(SweepReport).filter(SweepReport.id == report_id).first()
            if not r:
                return None
            return {
                'id': r.id,
                'swept_at': r.swept_at.isoformat(),
                'severity': r.severity,
                'finding_count': r.finding_count,
                'findings': r.findings,
                'summary': r.summary,
                'sweep_meta': r.sweep_meta
            }

    def update_sweep_finding(self, report_id: int, finding_index: int = -1,
                             status: str = '', resolution: str = '',
                             finding_id: str = '') -> bool:
        """Update a specific finding within a sweep report.

        Args:
            report_id: Sweep report ID
            finding_index: Index of the finding (0-based). Used as fallback if finding_id not provided.
            status: New status (e.g., 'resolved', 'acknowledged', 'investigating', 'false_positive')
            resolution: Optional resolution note
            finding_id: Stable finding ID (preferred over index)

        Returns:
            True if updated successfully
        """
        with self.session_scope() as session:
            report = session.query(SweepReport).filter(SweepReport.id == report_id).first()
            if not report:
                _log("warning", "Sweep report not found", report_id=report_id)
                return False

            findings = list(report.findings)  # copy JSONB

            # Resolve target: prefer stable ID, fall back to index
            target_idx = None
            if finding_id:
                for i, f in enumerate(findings):
                    if f.get('id') == finding_id:
                        target_idx = i
                        break
                if target_idx is None:
                    _log("warning", "Finding ID not found", report_id=report_id, finding_id=finding_id)
                    return False
            elif 0 <= finding_index < len(findings):
                target_idx = finding_index
            else:
                _log("warning", "Finding index out of range", report_id=report_id,
                     index=finding_index, findings_len=len(findings))
                return False

            findings[target_idx]['status'] = status
            if resolution:
                findings[target_idx]['resolution'] = resolution
            report.findings = findings
            # Force SQLAlchemy to detect JSONB change
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(report, 'findings')

            _log("info", "Sweep finding updated", report_id=report_id,
                 index=finding_index, status=status)
            return True

    # ── Chat Sessions ──────────────────────────────────────────────────────

    def create_chat_session(self, title: Optional[str] = None,
                            llm: Optional[Dict[str, Any]] = None) -> int:
        """Create a new chat session, return its ID.

        ``llm`` is the seat the session starts on (CFOP-417):
        ``{seat, backend, model, source}``, resolved by the caller from the
        chat / handoff scope. Stored as given; None leaves the row on 'auto'.
        """
        with self.session_scope() as session:
            chat = ChatSession(title=title, messages=[], message_count=0, llm=llm or None)
            session.add(chat)
            session.flush()
            return chat.id

    def set_chat_session_llm(self, session_id: int, llm: Optional[Dict[str, Any]]) -> bool:
        """Replace the seat a session runs on (the console chip, CFOP-417).
        False when the session does not exist."""
        with self.session_scope() as session:
            chat = session.query(ChatSession).filter(ChatSession.id == session_id).first()
            if not chat:
                return False
            chat.llm = dict(llm) if llm else None
            chat.updated_at = datetime.now(timezone.utc)
            return True

    def get_chat_session_llm(self, session_id: int) -> Optional[Dict[str, Any]]:
        """The seat a session runs on, or None (no row, or a pre-CFOP-417 row).
        One column, not the whole transcript: the chat route reads this on
        every turn."""
        with self.session_scope() as session:
            row = session.query(ChatSession.llm).filter(ChatSession.id == session_id).first()
            if not row or not row[0]:
                return None
            return dict(row[0])

    def append_chat_message(self, session_id: int, role: str, content: str,
                            backend: str = '', model: str = '',
                            extra: Optional[Dict[str, Any]] = None) -> bool:
        """Append a message to a chat session.

        ``extra`` lands on the stored JSON next to role/content (a tool row's
        ``tool`` / ``args`` / ``result``). It cannot overwrite the fields this
        function owns.
        """
        with self.session_scope() as session:
            chat = session.query(ChatSession).filter(ChatSession.id == session_id).first()
            if not chat:
                return False
            msgs = list(chat.messages)
            msg = {'role': role, 'content': content, 'ts': datetime.now(timezone.utc).isoformat()}
            if backend:
                msg['backend'] = backend
            if model:
                msg['model'] = model
            if extra:
                for key, value in extra.items():
                    if key not in ('role', 'content', 'ts', 'backend', 'model'):
                        msg[key] = value
            msgs.append(msg)
            chat.messages = msgs
            chat.message_count = len(msgs)
            chat.updated_at = datetime.now(timezone.utc)
            if not chat.title and role == 'user':
                chat.title = content[:80]
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(chat, 'messages')
            return True

    def get_chat_session(self, session_id: int) -> Optional[Dict[str, Any]]:
        """Get a single chat session with all messages."""
        with self.session_scope() as session:
            chat = session.query(ChatSession).filter(ChatSession.id == session_id).first()
            if not chat:
                return None
            return {
                'id': chat.id,
                'created_at': chat.created_at.isoformat(),
                'updated_at': chat.updated_at.isoformat(),
                'title': chat.title,
                'messages': chat.messages,
                'message_count': chat.message_count,
                'llm': chat.llm,
            }

    def list_chat_sessions(self, limit: int = 30) -> List[Dict[str, Any]]:
        """List recent chat sessions (without full messages)."""
        with self.session_scope() as session:
            chats = session.query(ChatSession).order_by(
                ChatSession.updated_at.desc()
            ).limit(limit).all()
            return [{
                'id': c.id,
                'created_at': c.created_at.isoformat(),
                'updated_at': c.updated_at.isoformat(),
                'title': c.title,
                'message_count': c.message_count,
                'llm': c.llm,
            } for c in chats]

    def delete_chat_session(self, session_id: int) -> bool:
        """Delete a chat session."""
        with self.session_scope() as session:
            chat = session.query(ChatSession).filter(ChatSession.id == session_id).first()
            if not chat:
                return False
            session.delete(chat)
            return True

    def get_operational_summary(self, hours: int = 24) -> Dict[str, Any]:
        """Get aggregate stats across sweeps, investigations, and learnings for a time window."""
        from datetime import timedelta
        from sqlalchemy import func

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=hours)

        with self.session_scope() as session:
            # --- Sweeps ---
            sweep_rows = session.query(SweepReport).filter(SweepReport.swept_at >= cutoff).all()
            sweep_total = len(sweep_rows)
            sweep_severity = {}
            total_findings = 0
            for r in sweep_rows:
                total_findings += r.finding_count
                sweep_severity[r.severity] = sweep_severity.get(r.severity, 0) + 1
            recent_sweeps = sorted(sweep_rows, key=lambda r: r.swept_at, reverse=True)[:5]

            # --- Investigations ---
            inv_rows = session.query(Investigation).filter(Investigation.started_at >= cutoff).all()
            inv_total = len(inv_rows)
            inv_outcomes = {}
            durations = []
            tool_calls_total = 0
            for inv in inv_rows:
                inv_outcomes[inv.outcome] = inv_outcomes.get(inv.outcome, 0) + 1
                if inv.duration_seconds:
                    durations.append(inv.duration_seconds)
                tool_calls_total += inv.tool_calls_count or 0
            recent_invs = sorted(inv_rows, key=lambda i: i.started_at, reverse=True)[:5]

            # --- Learnings ---
            learn_rows = session.query(InvestigationLearning).filter(
                InvestigationLearning.created_at >= cutoff
            ).all()
            learn_total = len(learn_rows)
            learn_types = {}
            for l in learn_rows:
                learn_types[l.learning_type] = learn_types.get(l.learning_type, 0) + 1

        return {
            "time_window": {
                "hours": hours,
                "from_utc": cutoff.isoformat(),
                "to_utc": now.isoformat()
            },
            "sweeps": {
                "total": sweep_total,
                "total_findings": total_findings,
                "avg_findings": round(total_findings / sweep_total, 1) if sweep_total else 0,
                "by_severity": sweep_severity,
                "recent": [
                    {
                        "id": r.id,
                        "swept_at": r.swept_at.isoformat(),
                        "severity": r.severity,
                        "finding_count": r.finding_count,
                        "summary": (r.summary or "")[:150]
                    }
                    for r in recent_sweeps
                ]
            },
            "investigations": {
                "total": inv_total,
                "by_outcome": inv_outcomes,
                "avg_duration_seconds": round(sum(durations) / len(durations), 1) if durations else None,
                "total_tool_calls": tool_calls_total,
                "recent": [
                    {
                        "id": inv.id,
                        "started_at": inv.started_at.isoformat(),
                        "trigger": (inv.trigger or "")[:150],
                        "outcome": inv.outcome,
                        "duration_seconds": inv.duration_seconds
                    }
                    for inv in recent_invs
                ]
            },
            "learnings": {
                "total": learn_total,
                "by_type": learn_types
            }
        }

    def get_human_responses(self, unprocessed_only: bool = True) -> List[Dict[str, Any]]:
        """Get human responses to input requests.

        Returns drift events of type 'human_input_requested' that have
        a human_response in their drift_details.

        Args:
            unprocessed_only: If True, only return responses not yet marked as investigated

        Returns:
            List of dicts with id, question, context, human_response, response_at
        """
        with self.session_scope() as session:
            query = session.query(DriftEvent).filter_by(drift_type='human_input_requested')
            if unprocessed_only:
                query = query.filter_by(investigated=False)
            query = query.order_by(DriftEvent.detected_at.desc())

            responses = []
            for d in query.all():
                details = d.drift_details or {}
                if details.get('human_response'):
                    responses.append({
                        'id': d.id,
                        'detected_at': d.detected_at.isoformat() if d.detected_at else None,
                        'question': details.get('question', d.description),
                        'context': details.get('context', ''),
                        'human_response': details.get('human_response', ''),
                        'response_at': details.get('response_at', '')
                    })

            return responses

    # ============================= Investigations =============================

    def find_recent_investigation_for_alert(self, alert_id: str, trigger: str,
                                            within_seconds: int = 900) -> Optional[Tuple[int, str]]:
        """``(id, outcome)`` of the newest investigation for this alert and
        trigger started within the window, or None.

        Lets a retried deep-investigation ingest find the row its timed-out
        first attempt created instead of making a second (CFOP-216). Any
        outcome matches: storage usually finishes before a retry arrives,
        so an in_progress-only match would miss the common case. The window
        covers the worker's retries with room to spare.
        """
        since = datetime.now(timezone.utc) - timedelta(seconds=within_seconds)
        with self.session_scope() as session:
            row = (session.query(Investigation.id, Investigation.outcome)
                   .filter(Investigation.host_id == self.host_id,
                           Investigation.alert_id == str(alert_id),
                           Investigation.trigger == trigger,
                           Investigation.started_at >= since)
                   .order_by(Investigation.id.desc())
                   .first())
            return (row[0], row[1]) if row else None

    def start_investigation(self, trigger: str, alert_id: Optional[str] = None) -> int:
        """Start an investigation and return its ID for event tracking (scoped to this host).

        ``alert_id`` is the event_runtime alert that started it, when one did.
        """
        with self.session_scope() as session:
            investigation = Investigation(
                host_id=self.host_id,
                trigger=trigger,
                alert_id=str(alert_id) if alert_id else None,
                findings={},  # Empty until completion
                outcome='in_progress',  # Will be updated when complete
            )
            session.add(investigation)
            session.flush()
            inv_id = investigation.id
            _log("info", "Investigation started", host_id=self.host_id, investigation_id=inv_id, trigger=trigger[:100])
            return inv_id

    def update_investigation(
        self,
        investigation_id: int,
        findings: Dict[str, Any],
        outcome: str,
        duration_seconds: Optional[float] = None,
        tool_calls_count: int = 0
    ) -> None:
        """Update an investigation with final findings and outcome."""
        normalized_outcome = normalize_outcome(outcome)
        with self.session_scope() as session:
            investigation = session.query(Investigation).filter(
                Investigation.id == investigation_id
            ).first()
            if investigation:
                investigation.findings = findings
                investigation.outcome = normalized_outcome
                investigation.duration_seconds = duration_seconds
                investigation.tool_calls_count = tool_calls_count
                investigation.completed_at = datetime.now(timezone.utc)
                _log("info", "Investigation updated", investigation_id=investigation_id, outcome=normalized_outcome)

    def record_investigation(
        self,
        trigger: str,
        findings: Dict[str, Any],
        outcome: str,
        duration_seconds: Optional[float] = None,
        tool_calls_count: int = 0,
        parent_investigation_id: Optional[int] = None,
        host_id: Optional[str] = None
    ) -> int:
        """Record an investigation (creates record, optionally linked to parent).

        Args:
            host_id: If not provided, uses self.host_id. For context/retry investigations,
                     pass the parent's host_id to maintain proper AOR tracking.
        """
        normalized_outcome = normalize_outcome(outcome)
        effective_host_id = host_id or self.host_id
        with self.session_scope() as session:
            investigation = Investigation(
                trigger=trigger,
                findings=findings,
                outcome=normalized_outcome,
                duration_seconds=duration_seconds,
                tool_calls_count=tool_calls_count,
                parent_investigation_id=parent_investigation_id,
                completed_at=datetime.now(timezone.utc) if normalized_outcome != 'in_progress' else None,
                host_id=effective_host_id
            )
            session.add(investigation)
            session.flush()
            inv_id = investigation.id
            _log("info", "Investigation recorded", investigation_id=inv_id, outcome=normalized_outcome,
                 parent_id=parent_investigation_id, host_id=effective_host_id)
            return inv_id

    def update_investigation(
        self,
        investigation_id: int,
        completed_at: Optional[datetime] = None,
        findings: Optional[Dict[str, Any]] = None,
        outcome: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        tool_calls_count: Optional[int] = None
    ) -> bool:
        """Update an existing investigation record."""
        with self.session_scope() as session:
            inv = session.query(Investigation).filter_by(id=investigation_id).first()
            if inv:
                if completed_at is not None:
                    inv.completed_at = completed_at
                if findings is not None:
                    inv.findings = findings
                if outcome is not None:
                    inv.outcome = normalize_outcome(outcome)
                if duration_seconds is not None:
                    inv.duration_seconds = duration_seconds
                if tool_calls_count is not None:
                    inv.tool_calls_count = tool_calls_count
                _log("info", "Investigation updated", investigation_id=investigation_id)
                return True
            return False

    def record_investigation_event(
        self,
        investigation_id: int,
        event_type: str,
        tool_name: Optional[str] = None,
        tool_input: Optional[Dict[str, Any]] = None,
        tool_output: Optional[Any] = None,
        duration_ms: Optional[int] = None,
        success: bool = True,
        reasoning_text: Optional[str] = None,
        action_type: Optional[str] = None,
        action_target: Optional[str] = None,
        error_message: Optional[str] = None
    ) -> int:
        """Record an event within an investigation (tool call, reasoning, action, error)."""
        with self.session_scope() as session:
            # Truncate large outputs to avoid DB bloat
            if tool_output is not None:
                output_str = str(tool_output) if not isinstance(tool_output, (dict, list)) else json.dumps(tool_output)
                if len(output_str) > 10000:
                    tool_output = {"truncated": True, "preview": output_str[:2000], "full_length": len(output_str)}

            event = InvestigationEvent(
                investigation_id=investigation_id,
                event_type=event_type,
                tool_name=tool_name,
                tool_input=tool_input,
                tool_output=tool_output if isinstance(tool_output, (dict, list, type(None))) else {"result": str(tool_output)},
                duration_ms=duration_ms,
                success=success,
                reasoning_text=reasoning_text,
                action_type=action_type,
                action_target=action_target,
                error_message=error_message
            )
            session.add(event)
            session.flush()
            return event.id

    def record_cockpit_session(
        self,
        investigation_id: int,
        summary: str,
        outcome: str,
        actor: str,
        detail: Optional[Dict[str, Any]] = None,
        degraded: bool = False,
    ) -> int:
        """Append one cockpit session's write-back to an investigation (CFOP-37).

        A method rather than the caller passing ``COCKPIT_SESSION_EVENT`` to
        ``record_investigation_event``: the event vocabulary is this module's,
        and ``web_server`` cannot import it anyway — ``agent/__init__`` pulls in
        ``agent.py``, which uses bare imports and only resolves with ``agent/``
        itself on the path. Keeping the constant here means one definition and
        no cross-package import that works in the image and fails in a test.
        """
        return self.record_investigation_event(
            investigation_id,
            COCKPIT_SESSION_EVENT,
            reasoning_text=summary,
            action_type=outcome,
            action_target=actor,
            tool_output=detail or {},
            # success=False marks a session whose summary could not be distilled
            # and is stored as a raw tail. The read side surfaces it as
            # `degraded` so nobody mistakes a transcript fragment for a summary.
            success=not degraded,
        )

    def get_cockpit_sessions(self, investigation_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        """Cockpit sessions worked against this investigation, newest first.

        Stored as investigation *events* rather than merged into ``findings``
        (CFOP-37). ``findings`` is what ``find_similar_investigations_hybrid``
        cites as precedent to later triage decisions, and the triage endpoint
        already records the rule: the agent's finding stays intact, the human's
        verdict lives elsewhere. A session summary is a human verdict by
        another name, so it appends beside the investigation instead of editing
        it — which also means no migration and no way to lose the original.
        """
        with self.session_scope() as session:
            return self._cockpit_sessions(session, investigation_id, limit)

    @staticmethod
    def _cockpit_sessions(session, investigation_id: int, limit: int) -> List[Dict[str, Any]]:
        """The query, taking a session so ``get_investigation`` can reuse its own.

        Nesting ``session_scope`` would work and would quietly hold a second
        pooled connection for the length of the outer call — on the console's
        hot path, where every investigation drill-in goes through it.
        """
        rows = (session.query(InvestigationEvent)
                .filter(InvestigationEvent.investigation_id == investigation_id,
                        InvestigationEvent.event_type == COCKPIT_SESSION_EVENT)
                .order_by(InvestigationEvent.event_at.desc())
                .limit(limit).all())
        return [
            {
                "recorded_at": e.event_at.isoformat() if e.event_at else None,
                "outcome": e.action_type,
                "actor": e.action_target,
                "summary": e.reasoning_text,
                # tool_output is the structured half: tier, host, duration, the
                # commands that mattered, the learning id if one was seeded.
                # JSONB, so it costs no schema.
                "detail": e.tool_output if isinstance(e.tool_output, dict) else {},
                "degraded": not e.success,
            }
            for e in rows
        ]

    def get_investigation_events(self, investigation_id: int) -> List[Dict[str, Any]]:
        """Get all events for an investigation in chronological order."""
        with self.session_scope() as session:
            # id breaks ties: rows a trace writes in the same instant must
            # still read back in the order they were written (CFOP-324).
            events = session.query(InvestigationEvent).filter(
                InvestigationEvent.investigation_id == investigation_id
            ).order_by(InvestigationEvent.event_at.asc(), InvestigationEvent.id.asc()).all()

            return [
                {
                    "id": e.id,
                    "event_at": e.event_at.isoformat() if e.event_at else None,
                    "event_type": e.event_type,
                    "tool_name": e.tool_name,
                    "tool_input": e.tool_input,
                    "tool_output": e.tool_output,
                    "duration_ms": e.duration_ms,
                    "success": e.success,
                    "reasoning_text": e.reasoning_text,
                    "action_type": e.action_type,
                    "action_target": e.action_target,
                    "error_message": e.error_message
                }
                for e in events
            ]

    #: The rows an investigation trace writes (CFOP-324). The prune deletes
    #: only these: a cockpit session is a human verdict, kept like findings.
    TRACE_EVENT_TYPES = ('tool_call', 'reasoning')

    def prune_investigation_traces(self, older_than_days: int) -> int:
        """Delete trace rows older than ``older_than_days``; the count deleted."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(older_than_days))
        with self.session_scope() as session:
            return (session.query(InvestigationEvent)
                    .filter(InvestigationEvent.event_type.in_(self.TRACE_EVENT_TYPES),
                            InvestigationEvent.event_at < cutoff)
                    .delete(synchronize_session=False))

    # ========================= Pending Questions (Q&A) =========================

    def store_question(self, investigation_id: int, question: str, context: str = "") -> int:
        """Store a question from an investigation awaiting human response."""
        with self.session_scope() as session:
            pending_q = PendingQuestion(
                investigation_id=investigation_id,
                host_id=self.host_id,
                question=question,
                context=context,
                status='pending'
            )
            session.add(pending_q)
            session.flush()
            q_id = pending_q.id
            _log("info", "Question stored", question_id=q_id, investigation_id=investigation_id)
            return q_id

    def get_pending_questions(self, host_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Get all pending questions, optionally filtered by host."""
        with self.session_scope() as session:
            query = session.query(PendingQuestion).filter(
                PendingQuestion.status == 'pending'
            )

            if host_id:
                query = query.filter(PendingQuestion.host_id == host_id)

            questions = query.order_by(PendingQuestion.asked_at.desc()).all()

            return [
                {
                    'id': q.id,
                    'investigation_id': q.investigation_id,
                    'host_id': q.host_id,
                    'question': q.question,
                    'context': q.context,
                    'asked_at': q.asked_at.isoformat() if q.asked_at else None
                }
                for q in questions
            ]

    def answer_question(self, question_id: int, answer: str) -> Optional[int]:
        """Mark a question as answered and return the investigation_id."""
        with self.session_scope() as session:
            question = session.query(PendingQuestion).filter(
                PendingQuestion.id == question_id
            ).first()

            if question:
                question.answer = answer
                question.answered_at = datetime.now(timezone.utc)
                question.status = 'answered'
                inv_id = question.investigation_id
                _log("info", "Question answered", question_id=question_id, investigation_id=inv_id)
                return inv_id
            else:
                _log("warn", "Question not found", question_id=question_id)
                return None

    # ========================= Investigation Search & Similarity =========================

    def query_similar_investigations(self, search_text: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Full-text search for similar investigations."""
        with self.session_scope() as session:
            # PostgreSQL full-text search
            results = session.query(Investigation).filter(
                func.to_tsvector('english', Investigation.findings).op('@@')(func.to_tsquery('english', search_text))
            ).order_by(Investigation.started_at.desc()).limit(limit).all()

            return [
                {
                    "id": inv.id,
                    "started_at": inv.started_at.isoformat(),
                    "trigger": inv.trigger,
                    "findings": inv.findings,
                    "outcome": inv.outcome,
                    "duration_seconds": inv.duration_seconds
                }
                for inv in results
            ]

    # ============================= Semantic Search (pgvector) ===================

    def store_investigation_embedding(
        self,
        investigation_id: int,
        embedding: List[float],
        embedding_model: str,
        embedding_text: str
    ) -> bool:
        """
        Store embedding for an investigation.

        Args:
            investigation_id: ID of the investigation
            embedding: Vector embedding as list of floats
            embedding_model: Name of the model used to generate embedding
            embedding_text: The text that was embedded

        Returns:
            True if stored successfully, False otherwise
        """
        with self.session_scope() as session:
            try:
                # Use raw SQL for pgvector insertion
                # pgvector accepts array format: '[0.1, 0.2, ...]'
                embedding_str = vector_literal(embedding)
                # Insert/update embedding and FTS vector together
                session.execute(text("""
                    INSERT INTO investigation_embeddings
                        (investigation_id, embedding, embedding_model, embedding_text, search_tsv)
                    VALUES
                        (:inv_id, :embedding, :model, :text, to_tsvector('english', :text))
                    ON CONFLICT (investigation_id)
                    DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        embedding_model = EXCLUDED.embedding_model,
                        embedding_text = EXCLUDED.embedding_text,
                        search_tsv = to_tsvector('english', EXCLUDED.embedding_text),
                        created_at = NOW()
                """), {
                    'inv_id': investigation_id,
                    'embedding': embedding_str,
                    'model': embedding_model,
                    'text': embedding_text
                })
                _log("info", "Investigation embedding stored",
                     investigation_id=investigation_id,
                     model=embedding_model)
                return True
            except Exception as e:
                _log("error", "Failed to store embedding",
                     investigation_id=investigation_id,
                     error=str(e))
                return False

    def find_similar_investigations_by_vector(
        self,
        query_embedding: List[float],
        limit: int = 5,
        min_similarity: float = 0.5,
        exclude_investigation_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        Find similar investigations using vector similarity search.

        Args:
            query_embedding: Query vector to find similar investigations
            limit: Maximum number of results
            min_similarity: Minimum cosine similarity (0-1)
            exclude_investigation_id: Exclude this investigation from results

        Returns:
            List of similar investigations with similarity scores
        """
        with self.session_scope() as session:
            try:
                # Build query with optional exclusion
                exclude_clause = ""
                # Format embedding as pgvector string literal
                embedding_str = vector_literal(query_embedding)
                params = {
                    'limit': limit,
                    'min_sim': min_similarity
                }

                if exclude_investigation_id:
                    exclude_clause = "AND ie.investigation_id != :exclude_id"
                    params['exclude_id'] = exclude_investigation_id

                # pgvector cosine distance: <=> returns distance (0=identical)
                # similarity = 1 - distance
                # Note: Use string interpolation for embedding since ::vector cast conflicts with SQLAlchemy params
                results = session.execute(text(f"""
                    SELECT
                        i.id,
                        i.trigger,
                        i.findings,
                        i.outcome,
                        i.started_at,
                        i.duration_seconds,
                        ie.embedding_text,
                        1 - (ie.embedding <=> '{embedding_str}'::vector) as similarity
                    FROM investigation_embeddings ie
                    JOIN investigations i ON ie.investigation_id = i.id
                    WHERE 1 - (ie.embedding <=> '{embedding_str}'::vector) >= :min_sim
                    {exclude_clause}
                    ORDER BY ie.embedding <=> '{embedding_str}'::vector
                    LIMIT :limit
                """), params).fetchall()

                return [
                    {
                        "id": row[0],
                        "trigger": row[1],
                        "findings": row[2],
                        "outcome": row[3],
                        "started_at": row[4].isoformat() if row[4] else None,
                        "duration_seconds": row[5],
                        "embedding_text": row[6],
                        "similarity": round(float(row[7]), 3)
                    }
                    for row in results
                ]
            except Exception as e:
                _log("error", "Similar investigation search failed", error=str(e))
                return []

    def has_investigation_embedding(self, investigation_id: int) -> bool:
        """Check if an investigation already has an embedding."""
        with self.session_scope() as session:
            try:
                result = session.execute(text("""
                    SELECT 1 FROM investigation_embeddings
                    WHERE investigation_id = :inv_id
                """), {'inv_id': investigation_id}).fetchone()
                return result is not None
            except Exception:
                # Table might not exist yet
                return False

    def get_embedding_stats(self) -> Dict[str, Any]:
        """Get statistics about stored embeddings."""
        with self.session_scope() as session:
            try:
                total = session.execute(text(
                    "SELECT COUNT(*) FROM investigation_embeddings"
                )).scalar() or 0

                inv_count = session.execute(text(
                    "SELECT COUNT(*) FROM investigations"
                )).scalar() or 0

                models = session.execute(text("""
                    SELECT embedding_model, COUNT(*)
                    FROM investigation_embeddings
                    GROUP BY embedding_model
                """)).fetchall()

                return {
                    "total_embeddings": total,
                    "total_investigations": inv_count,
                    "coverage_pct": round(total / inv_count * 100, 1) if inv_count > 0 else 0,
                    "models_used": {row[0]: row[1] for row in models}
                }
            except Exception as e:
                # Table might not exist yet
                return {
                    "total_embeddings": 0,
                    "total_investigations": 0,
                    "coverage_pct": 0,
                    "models_used": {},
                    "error": str(e)
                }

    def get_recent_investigations(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Get recent investigations."""
        with self.session_scope() as session:
            investigations = session.query(Investigation).order_by(Investigation.started_at.desc()).limit(limit).all()
            remediation_status = _linked_remediation_statuses(session, investigations)
            return [_investigation_list_row(inv, remediation_status.get(inv.id))
                    for inv in investigations]

    def get_waiting_investigations(self, limit: Optional[int] = None) -> Tuple[List[Dict[str, Any]], int]:
        """The investigations waiting on a human, newest first, and how many
        there are in all (CFOP-879). Whatever their age: see
        _waiting_investigations."""
        with self.session_scope() as session:
            return _waiting_investigations(session, limit)

    # ============================= Hybrid Search (Vector + FTS) =============

    def ensure_fts_schema(self) -> bool:
        """
        Ensure full-text search column and index exist on investigation_embeddings.

        Adds search_tsv column (tsvector) for PostgreSQL full-text search.
        This enables hybrid search combining vector similarity with keyword matching.
        """
        with self.session_scope() as session:
            try:
                # Check if column exists
                result = session.execute(text("""
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'investigation_embeddings'
                    AND column_name = 'search_tsv'
                """)).fetchone()

                if not result:
                    _log("info", "Adding FTS column to investigation_embeddings")
                    # Add tsvector column
                    session.execute(text("""
                        ALTER TABLE investigation_embeddings
                        ADD COLUMN search_tsv tsvector
                    """))

                    # Create GIN index for fast FTS queries
                    session.execute(text("""
                        CREATE INDEX IF NOT EXISTS idx_inv_embeddings_fts
                        ON investigation_embeddings USING GIN(search_tsv)
                    """))

                    # Populate from existing embedding_text
                    session.execute(text("""
                        UPDATE investigation_embeddings
                        SET search_tsv = to_tsvector('english', COALESCE(embedding_text, ''))
                        WHERE search_tsv IS NULL
                    """))

                    _log("info", "FTS schema added and populated")
                return True
            except Exception as e:
                _log("error", "Failed to ensure FTS schema", error=str(e))
                return False

    def update_fts_vector(self, investigation_id: int, search_text: str) -> bool:
        """Update FTS vector for an investigation embedding."""
        with self.session_scope() as session:
            try:
                session.execute(text("""
                    UPDATE investigation_embeddings
                    SET search_tsv = to_tsvector('english', :text)
                    WHERE investigation_id = :inv_id
                """), {'inv_id': investigation_id, 'text': search_text})
                return True
            except Exception as e:
                _log("error", "Failed to update FTS vector", error=str(e), investigation_id=investigation_id)
                return False

    def find_similar_investigations_hybrid(
        self,
        query_text: str,
        query_embedding: Optional[List[float]] = None,
        limit: int = 5,
        vector_weight: float = 0.7,
        fts_weight: float = 0.3,
        min_score: float = 0.1,
        exclude_investigation_id: Optional[int] = None,
        host_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Find similar investigations using hybrid search (vector + FTS).

        Combines semantic similarity from embeddings with keyword matching from
        PostgreSQL full-text search. Results are ranked by weighted combination.

        Args:
            query_text: Query text for FTS (and embedding if not provided)
            query_embedding: Pre-computed query embedding (optional)
            limit: Maximum results to return
            vector_weight: Weight for vector similarity (0-1)
            fts_weight: Weight for FTS score (0-1)
            min_score: Minimum combined score threshold
            exclude_investigation_id: Exclude this investigation from results
            host_id: Filter to specific host (optional)

        Returns:
            List of investigations with combined scores
        """
        with self.session_scope() as session:
            try:
                params = {
                    'limit': limit * 3,  # Fetch more to re-rank
                    'query_text': query_text,
                    'vector_weight': vector_weight,
                    'fts_weight': fts_weight,
                    'min_score': min_score
                }

                # Build WHERE clauses
                where_clauses = []
                if exclude_investigation_id:
                    where_clauses.append("ie.investigation_id != :exclude_id")
                    params['exclude_id'] = exclude_investigation_id
                if host_id:
                    where_clauses.append("i.host_id = :host_id")
                    params['host_id'] = host_id

                where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"

                # If we have an embedding, do hybrid search
                if query_embedding and len(query_embedding) > 0:
                    embedding_str = vector_literal(query_embedding)

                    results = session.execute(text(f"""
                        WITH vector_scores AS (
                            SELECT
                                ie.investigation_id,
                                1 - (ie.embedding <=> '{embedding_str}'::vector) as vector_sim
                            FROM investigation_embeddings ie
                            JOIN investigations i ON ie.investigation_id = i.id
                            WHERE {where_sql}
                        ),
                        fts_scores AS (
                            SELECT
                                ie.investigation_id,
                                ts_rank_cd(ie.search_tsv, plainto_tsquery('english', :query_text)) as fts_rank
                            FROM investigation_embeddings ie
                            JOIN investigations i ON ie.investigation_id = i.id
                            WHERE ie.search_tsv @@ plainto_tsquery('english', :query_text)
                            AND {where_sql}
                        )
                        SELECT
                            i.id,
                            i.trigger,
                            i.findings,
                            i.outcome,
                            i.started_at,
                            i.duration_seconds,
                            i.host_id,
                            ie.embedding_text,
                            COALESCE(v.vector_sim, 0) as vector_sim,
                            COALESCE(f.fts_rank, 0) as fts_rank,
                            (COALESCE(v.vector_sim, 0) * :vector_weight +
                             COALESCE(f.fts_rank, 0) * :fts_weight) as combined_score
                        FROM investigation_embeddings ie
                        JOIN investigations i ON ie.investigation_id = i.id
                        LEFT JOIN vector_scores v ON ie.investigation_id = v.investigation_id
                        LEFT JOIN fts_scores f ON ie.investigation_id = f.investigation_id
                        WHERE (v.vector_sim IS NOT NULL OR f.fts_rank IS NOT NULL)
                        AND {where_sql}
                        ORDER BY combined_score DESC
                        LIMIT :limit
                    """), params).fetchall()
                else:
                    # FTS-only search (no embedding available)
                    results = session.execute(text(f"""
                        SELECT
                            i.id,
                            i.trigger,
                            i.findings,
                            i.outcome,
                            i.started_at,
                            i.duration_seconds,
                            i.host_id,
                            ie.embedding_text,
                            0 as vector_sim,
                            ts_rank_cd(ie.search_tsv, plainto_tsquery('english', :query_text)) as fts_rank,
                            ts_rank_cd(ie.search_tsv, plainto_tsquery('english', :query_text)) as combined_score
                        FROM investigation_embeddings ie
                        JOIN investigations i ON ie.investigation_id = i.id
                        WHERE ie.search_tsv @@ plainto_tsquery('english', :query_text)
                        AND {where_sql}
                        ORDER BY fts_rank DESC
                        LIMIT :limit
                    """), params).fetchall()

                # Filter by minimum score and limit
                output = []
                for row in results:
                    combined_score = float(row[10]) if row[10] else 0
                    if combined_score >= min_score:
                        output.append({
                            "id": row[0],
                            "trigger": row[1],
                            "findings": row[2],
                            "outcome": row[3],
                            "started_at": row[4].isoformat() if row[4] else None,
                            "duration_seconds": row[5],
                            "host_id": row[6],
                            "embedding_text": row[7],
                            "vector_similarity": round(float(row[8]), 3) if row[8] else 0,
                            "fts_rank": round(float(row[9]), 3) if row[9] else 0,
                            "combined_score": round(combined_score, 3)
                        })
                        if len(output) >= limit:
                            break

                return output
            except Exception as e:
                _log("error", "Hybrid search failed", error=str(e))
                # Fallback to vector-only if hybrid fails
                if query_embedding:
                    return self.find_similar_investigations_by_vector(
                        query_embedding, limit=limit, exclude_investigation_id=exclude_investigation_id
                    )
                return []

    def get_unindexed_investigations(self, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Get investigations whose embedding is missing or predates CFOP-542.

        Two kinds of row come back. A finished investigation with no
        embedding row at all: write-time embedding failed (service down) or
        the run predates it. And one whose stored embedding_text has no
        ``Findings:`` line while its findings carry a response: it was
        embedded by the builder that read keys the agent never wrote, so its
        vector is the trigger alone. store_investigation_embedding upserts on
        investigation_id, so the second kind is re-indexed in place.

        The outcome filter used to be ('resolved', 'escalated', 'failed') --
        none of which the agent emits in practice (it says 'monitoring' and
        'needs_action'), so a row that missed write-time embedding was never
        backfilled. Every terminal outcome qualifies now; only the open ones
        ('in_progress', 'retry') are left alone.

        Returns:
            List of investigation dicts needing embedding
        """
        with self.session_scope() as session:
            try:
                results = session.execute(text("""
                    SELECT i.id, i.trigger, i.findings, i.outcome, i.started_at
                    FROM investigations i
                    LEFT JOIN investigation_embeddings ie ON i.id = ie.investigation_id
                    WHERE (
                        ie.investigation_id IS NULL
                        -- '\S': the builder strips the response and writes no
                        -- Findings: line for a blank one, so a blank must not
                        -- qualify or the row is re-selected on every sweep.
                        OR (ie.embedding_text NOT LIKE '%Findings:%'
                            AND COALESCE(i.findings->>'response', '') ~ '\S')
                    )
                    AND i.outcome NOT IN ('in_progress', 'retry')
                    -- A run whose tool loop stopped before any verdict
                    -- (CFOP-271) is skipped at write time; the backfill must
                    -- not embed it on the next sweep either.
                    AND NOT (i.outcome = 'failed' AND i.findings ? 'stop_reason')
                    ORDER BY i.started_at DESC
                    LIMIT :limit
                """), {'limit': limit}).fetchall()

                return [
                    {
                        "id": row[0],
                        "trigger": row[1],
                        "findings": row[2],
                        "outcome": row[3],
                        "started_at": row[4].isoformat() if row[4] else None
                    }
                    for row in results
                ]
            except Exception as e:
                _log("error", "Failed to get unindexed investigations", error=str(e))
                return []

    def get_investigations_missing_fts(self, limit: int = 100) -> List[int]:
        """
        Get investigation IDs that have embeddings but missing FTS vectors.

        Returns:
            List of investigation IDs needing FTS update
        """
        with self.session_scope() as session:
            try:
                results = session.execute(text("""
                    SELECT investigation_id
                    FROM investigation_embeddings
                    WHERE search_tsv IS NULL
                    LIMIT :limit
                """), {'limit': limit}).fetchall()
                return [row[0] for row in results]
            except Exception as e:
                _log("error", "Failed to get investigations missing FTS", error=str(e))
                return []

    def get_unindexed_learnings(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Get learnings that don't have embeddings yet."""
        with self.session_scope() as session:
            try:
                results = session.execute(text("""
                    SELECT il.id, il.title, il.description, il.applies_when,
                           il.category, il.services, il.tags
                    FROM investigation_learnings il
                    LEFT JOIN learning_embeddings le ON il.id = le.learning_id
                    WHERE le.learning_id IS NULL
                    AND il.deprecated IS NOT TRUE
                    ORDER BY il.created_at DESC
                    LIMIT :limit
                """), {'limit': limit}).fetchall()

                return [
                    {
                        "id": row[0],
                        "title": row[1],
                        "description": row[2],
                        "applies_when": row[3],
                        "category": row[4],
                        "services": row[5],
                        "tags": row[6],
                    }
                    for row in results
                ]
            except Exception as e:
                _log("error", "Failed to get unindexed learnings", error=str(e))
                return []

    # ============================= Settings =================================

    def get_setting(self, key: str, default: Optional[str] = None,
                    *, strict: bool = False) -> Optional[str]:
        """Get a setting value by key.

        ``strict`` is accepted so callers can pass the same keyword they use
        against ResilientKnowledgeBase. This class has no degrade path — a
        failed read already raises — so the flag is a no-op.
        """
        with self.session_scope() as session:
            setting = session.query(AgentSettings).filter_by(key=key).first()
            return setting.value if setting else default

    def set_setting(self, key: str, value: str) -> None:
        """Set a setting value (upsert)."""
        with self.session_scope() as session:
            setting = session.query(AgentSettings).filter_by(key=key).first()
            if setting:
                setting.value = value
                setting.updated_at = datetime.now(timezone.utc)
            else:
                setting = AgentSettings(key=key, value=value)
                session.add(setting)
            session.commit()
            # A console-set provider key (agent/llm_keys.py, CFOP-111) is
            # ciphertext here, but ciphertext plus the session secret is the
            # key, so it stays out of the logs. Everything else logs as before.
            _log("info", "Setting updated", key=key,
                 value='<redacted>' if key.startswith('llm_key_') else value)

    def get_all_settings(self) -> Dict[str, str]:
        """Get all settings as a dictionary."""
        with self.session_scope() as session:
            settings = session.query(AgentSettings).all()
            return {s.key: s.value for s in settings}

    # ============================= Scheduled Jobs =================================

    def create_scheduled_job(self, job_data: Dict[str, Any]) -> int:
        """Create a new scheduled job."""
        with self.session_scope() as session:
            job = ScheduledJob(
                name=job_data['name'],
                description=job_data.get('description'),
                enabled=job_data.get('enabled', True),
                schedule_type=job_data['schedule_type'],
                interval_seconds=job_data.get('interval_seconds'),
                cron_expr=job_data.get('cron_expr'),
                cron_tz=job_data.get('cron_tz'),
                run_at=job_data.get('run_at'),
                job_type=job_data['job_type'],
                custom_prompt=job_data.get('custom_prompt'),
                host_id=job_data.get('host_id'),
                next_run_at=job_data.get('next_run_at')
            )
            session.add(job)
            session.flush()
            job_id = job.id
            _log("info", "Scheduled job created", job_id=job_id, name=job_data['name'])
            return job_id

    def update_scheduled_job(self, job_id: int, updates: Dict[str, Any]) -> bool:
        """Update a scheduled job."""
        with self.session_scope() as session:
            job = session.query(ScheduledJob).filter_by(id=job_id).first()
            if not job:
                return False
            for key, value in updates.items():
                if hasattr(job, key):
                    setattr(job, key, value)
            job.updated_at = datetime.now(timezone.utc)
            _log("info", "Scheduled job updated", job_id=job_id)
            return True

    def delete_scheduled_job(self, job_id: int) -> bool:
        """Delete a scheduled job."""
        with self.session_scope() as session:
            job = session.query(ScheduledJob).filter_by(id=job_id).first()
            if not job:
                return False
            session.delete(job)
            _log("info", "Scheduled job deleted", job_id=job_id)
            return True

    def get_scheduled_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        """Get a scheduled job by ID."""
        with self.session_scope() as session:
            job = session.query(ScheduledJob).filter_by(id=job_id).first()
            if not job:
                return None
            return self._job_to_dict(job)

    def list_scheduled_jobs(self, enabled_only: bool = False, host_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List all scheduled jobs."""
        with self.session_scope() as session:
            query = session.query(ScheduledJob)
            if enabled_only:
                query = query.filter_by(enabled=True)
            if host_id:
                query = query.filter((ScheduledJob.host_id == host_id) | (ScheduledJob.host_id == None))
            jobs = query.order_by(ScheduledJob.next_run_at.asc().nullslast()).all()
            return [self._job_to_dict(j) for j in jobs]

    def get_due_jobs(self, host_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Get jobs that are due to run (next_run_at <= now)."""
        now = datetime.now(timezone.utc)
        with self.session_scope() as session:
            query = session.query(ScheduledJob).filter(
                ScheduledJob.enabled == True,
                ScheduledJob.next_run_at <= now,
                ScheduledJob.last_status != 'running'
            )
            if host_id:
                query = query.filter((ScheduledJob.host_id == host_id) | (ScheduledJob.host_id == None))
            jobs = query.order_by(ScheduledJob.next_run_at.asc()).all()
            return [self._job_to_dict(j) for j in jobs]

    def mark_job_running(self, job_id: int) -> bool:
        """Mark a job as currently running."""
        with self.session_scope() as session:
            job = session.query(ScheduledJob).filter_by(id=job_id).first()
            if not job:
                return False
            job.last_status = 'running'
            return True

    def mark_job_completed(self, job_id: int, status: str, error: Optional[str] = None, duration_seconds: Optional[float] = None, next_run_at: Optional[datetime] = None) -> bool:
        """Mark a job as completed and update next run time."""
        with self.session_scope() as session:
            job = session.query(ScheduledJob).filter_by(id=job_id).first()
            if not job:
                return False
            job.last_run_at = datetime.now(timezone.utc)
            job.last_status = status
            job.last_error = error
            job.last_duration_seconds = duration_seconds
            job.run_count = (job.run_count or 0) + 1
            if next_run_at:
                job.next_run_at = next_run_at
            elif job.schedule_type == 'once':
                job.enabled = False  # Disable one-shot jobs after running
            _log("info", "Scheduled job completed", job_id=job_id, status=status)
            return True

    def _job_to_dict(self, job: 'ScheduledJob') -> Dict[str, Any]:
        """Convert a ScheduledJob to a dictionary."""
        return {
            'id': job.id,
            'name': job.name,
            'description': job.description,
            'enabled': job.enabled,
            'created_at': job.created_at.isoformat() if job.created_at else None,
            'updated_at': job.updated_at.isoformat() if job.updated_at else None,
            'schedule_type': job.schedule_type,
            'interval_seconds': job.interval_seconds,
            'cron_expr': job.cron_expr,
            'cron_tz': job.cron_tz,
            'run_at': job.run_at.isoformat() if job.run_at else None,
            'job_type': job.job_type,
            'custom_prompt': job.custom_prompt,
            'host_id': job.host_id,
            'next_run_at': job.next_run_at.isoformat() if job.next_run_at else None,
            'last_run_at': job.last_run_at.isoformat() if job.last_run_at else None,
            'last_status': job.last_status,
            'last_error': job.last_error,
            'last_duration_seconds': job.last_duration_seconds,
            'run_count': job.run_count
        }

    def count_recent_issues(self, hours: int = 24) -> int:
        """
        Count investigations with non-resolved outcomes in last N hours.
        Used for adaptive monitoring frequency - more issues = more frequent checks.

        Args:
            hours: How far back to look (default 24 hours)

        Returns:
            Count of investigations with outcomes: escalated, needs_action,
            failed, monitoring

        needs_action belongs here explicitly. Before CFOP-20 it was counted
        only by accident — such rows were being stored as 'monitoring'. Making
        the outcome storable without listing it here would have dropped the
        most actionable class out of the count, slowing the monitoring cadence
        precisely when work is outstanding.
        """
        from datetime import timedelta
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        with self.session_scope() as session:
            return session.query(Investigation).filter(
                Investigation.started_at >= cutoff,
                Investigation.outcome.in_(['escalated', 'needs_action', 'failed', 'monitoring'])
            ).count()

    # ============================= Investigation Learnings ======================

    def store_learning(self, learning_data: Dict[str, Any]) -> int:
        """
        Store a new learning extracted from an investigation.

        Args:
            learning_data: Dict with required fields:
                - learning_type: 'pattern', 'solution', 'root_cause', 'antipattern', 'insight'
                - title: Brief description
                - description: Detailed explanation
                Optional:
                - investigation_id: Source investigation
                - host_id: Which host this applies to
                - applies_when: Conditions when applicable
                - solution_steps: For solution type, ordered steps
                - services: List of services
                - tags: List of tags
                - category: High-level category

        Returns:
            Learning ID
        """
        import hashlib
        with self.session_scope() as session:
            # Build search text for FTS
            search_parts = [
                learning_data.get('title', ''),
                learning_data.get('description', ''),
                learning_data.get('applies_when', ''),
                learning_data.get('category', ''),
            ]
            services = learning_data.get('services', [])
            if services:
                search_parts.extend(services if isinstance(services, list) else [services])
            tags = learning_data.get('tags', [])
            if tags:
                search_parts.extend(tags if isinstance(tags, list) else [tags])
            search_text = ' '.join(str(p) for p in search_parts if p)

            # Hash for deduplication
            embedding_hash = hashlib.md5(search_text.encode()).hexdigest()

            # Quality gate: a learning with no `applies_when` has no trigger
            # condition, so retrieval can never match it on relevance — it is
            # dead weight that only dilutes semantic/FTS search. Store it for
            # audit but mark it deprecated so find_learnings() never surfaces it.
            applies_when = learning_data.get('applies_when')
            born_deprecated = not learning_has_trigger_condition(learning_data)
            if born_deprecated:
                _log("warning", "Learning stored without applies_when — auto-deprecated",
                     learning_type=learning_data.get('learning_type'),
                     title=str(learning_data.get('title', ''))[:50])

            learning = InvestigationLearning(
                investigation_id=learning_data.get('investigation_id'),
                host_id=learning_data.get('host_id', self.host_id),
                learning_type=learning_data['learning_type'],
                title=learning_data['title'],
                description=learning_data['description'],
                applies_when=applies_when,
                solution_steps=learning_data.get('solution_steps'),
                services=learning_data.get('services'),
                tags=learning_data.get('tags'),
                category=learning_data.get('category'),
                search_text=search_text,
                embedding_hash=embedding_hash,
                deprecated=born_deprecated,
            )
            session.add(learning)
            session.flush()
            learning_id = learning.id
            _log("info", "Learning stored",
                 learning_id=learning_id,
                 learning_type=learning_data['learning_type'],
                 title=learning_data['title'][:50],
                 deprecated=born_deprecated)
            return learning_id

    def get_learning(self, learning_id: int) -> Optional[Dict[str, Any]]:
        """Get a learning by ID."""
        with self.session_scope() as session:
            learning = session.query(InvestigationLearning).filter_by(id=learning_id).first()
            if not learning:
                return None
            return self._learning_to_dict(learning)

    def find_learnings(
        self,
        query: Optional[str] = None,
        learning_type: Optional[str] = None,
        services: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        category: Optional[str] = None,
        verified_only: bool = False,
        limit: int = 20
    ) -> List[Dict[str, Any]]:
        """
        Find learnings by various criteria with optional full-text search.

        Args:
            query: Text search query (optional)
            learning_type: Filter by type
            services: Filter by services (any match)
            tags: Filter by tags (any match)
            category: Filter by category
            verified_only: Only return verified learnings
            limit: Maximum results

        Returns:
            List of matching learnings
        """
        with self.session_scope() as session:
            # Build base query. `.isnot(True)` (not `== False`) so legacy rows
            # with a NULL `deprecated` — which predate the column default — are
            # still treated as active rather than silently dropped from results.
            q = session.query(InvestigationLearning).filter(
                InvestigationLearning.deprecated.isnot(True)
            )

            if verified_only:
                q = q.filter(InvestigationLearning.verified == True)

            if learning_type:
                q = q.filter(InvestigationLearning.learning_type == learning_type)

            if category:
                q = q.filter(InvestigationLearning.category == category)

            # Service / tag filters: "the JSONB array holds any of these".
            if services:
                q = q.filter(_jsonb_has_any(InvestigationLearning.services, services))
            if tags:
                q = q.filter(_jsonb_has_any(InvestigationLearning.tags, tags))

            # Full-text search on search_text if query provided
            if query:
                q = q.filter(
                    func.to_tsvector('english', InvestigationLearning.search_text).op('@@')(
                        func.plainto_tsquery('english', query)
                    )
                )
                # Order by FTS rank
                q = q.order_by(
                    func.ts_rank_cd(
                        func.to_tsvector('english', InvestigationLearning.search_text),
                        func.plainto_tsquery('english', query)
                    ).desc()
                )
            else:
                # Default order by success rate and recency
                q = q.order_by(
                    InvestigationLearning.success_rate.desc().nullslast(),
                    InvestigationLearning.created_at.desc()
                )

            results = q.limit(limit).all()
            return [self._learning_to_dict(l) for l in results]

    def find_learnings_hybrid(
        self,
        query_text: str,
        query_embedding: Optional[List[float]] = None,
        limit: int = 5,
        vector_weight: float = 0.7
    ) -> List[Dict[str, Any]]:
        """
        Find learnings using hybrid search (vector similarity + FTS).

        Falls back to FTS-only if no embedding provided.
        """
        from sqlalchemy import text
        try:
            with self.session_scope() as session:
                if query_embedding and len(query_embedding) > 0:
                    embedding_str = vector_literal(query_embedding)
                    fts_weight = 1.0 - vector_weight

                    result = session.execute(text(f"""
                        WITH vector_scores AS (
                            SELECT le.learning_id,
                                1 - (le.embedding <=> '{embedding_str}'::vector) as vector_sim
                            FROM learning_embeddings le
                        ),
                        fts_scores AS (
                            SELECT il.id as learning_id,
                                ts_rank_cd(to_tsvector('english', il.search_text),
                                           plainto_tsquery('english', :query)) as fts_rank
                            FROM investigation_learnings il
                            WHERE il.deprecated IS NOT TRUE
                              AND to_tsvector('english', il.search_text) @@ plainto_tsquery('english', :query)
                        )
                        SELECT id, learning_type, title, description, applies_when,
                               services, tags, category, success_rate, created_at,
                               vector_sim, fts_rank, combined_score
                        FROM (
                            SELECT il.id, il.learning_type, il.title, il.description,
                                   il.applies_when, il.services, il.tags, il.category,
                                   il.success_rate, il.created_at, il.times_applied,
                                   COALESCE(v.vector_sim, 0) as vector_sim,
                                   COALESCE(f.fts_rank, 0) as fts_rank,
                                   (COALESCE(v.vector_sim, 0) * :vw +
                                    COALESCE(f.fts_rank, 0) * :fw) as combined_score
                            FROM investigation_learnings il
                            LEFT JOIN vector_scores v ON il.id = v.learning_id
                            LEFT JOIN fts_scores f ON il.id = f.learning_id
                            WHERE il.deprecated IS NOT TRUE
                              AND (v.vector_sim IS NOT NULL OR f.fts_rank IS NOT NULL)
                        ) ranked
                        -- ORDER BY in the outer query so the combined_score alias is a
                        -- real column (Postgres rejects an alias inside an ORDER BY expression)
                        ORDER BY combined_score * COALESCE(
                            CASE WHEN times_applied >= 3 THEN 0.5 + COALESCE(success_rate, 0.5)
                                 ELSE 1.0 END,
                            1.0) DESC
                        LIMIT :limit
                    """), {
                        'query': query_text,
                        'vw': vector_weight,
                        'fw': fts_weight,
                        'limit': limit
                    })
                else:
                    # FTS-only fallback
                    return self.find_learnings(query=query_text, limit=limit)

                rows = result.fetchall()
                return [
                    {
                        'id': row[0],
                        'learning_type': row[1],
                        'title': row[2],
                        'description': row[3],
                        'applies_when': row[4] or '',
                        'services': row[5] or [],
                        'tags': row[6] or [],
                        'category': row[7] or '',
                        'success_rate': float(row[8]) if row[8] else None,
                        'vector_similarity': round(float(row[10]), 3) if row[10] else 0,
                        'fts_rank': round(float(row[11]), 3) if row[11] else 0,
                    }
                    for row in rows
                ]
        except Exception as e:
            _log("warn", "Hybrid learning search failed, falling back to FTS", error=str(e))
            return self.find_learnings(query=query_text, limit=limit)

    def record_learning_application(self, learning_id: int, successful: bool) -> bool:
        """
        Record that a learning was applied and whether it was successful.

        This updates the effectiveness tracking for the learning.

        Args:
            learning_id: ID of the learning that was applied
            successful: Whether the application was successful

        Returns:
            True if updated successfully
        """
        with self.session_scope() as session:
            learning = session.query(InvestigationLearning).filter_by(id=learning_id).first()
            if not learning:
                return False

            learning.times_applied = (learning.times_applied or 0) + 1
            if successful:
                learning.times_successful = (learning.times_successful or 0) + 1

            # Update success rate
            if learning.times_applied > 0:
                learning.success_rate = learning.times_successful / learning.times_applied

            _log("info", "Learning application recorded",
                 learning_id=learning_id,
                 successful=successful,
                 times_applied=learning.times_applied,
                 success_rate=learning.success_rate)
            return True

    def verify_learning(self, learning_id: int, verified: bool = True) -> bool:
        """Mark a learning as verified or not."""
        with self.session_scope() as session:
            learning = session.query(InvestigationLearning).filter_by(id=learning_id).first()
            if not learning:
                return False
            learning.verified = verified
            return True

    def deprecate_learning(self, learning_id: int, deprecated: bool = True) -> bool:
        """Mark a learning as deprecated."""
        with self.session_scope() as session:
            learning = session.query(InvestigationLearning).filter_by(id=learning_id).first()
            if not learning:
                return False
            learning.deprecated = deprecated
            return True

    def get_learnings_for_services(self, services: List[str], limit: int = 10) -> List[Dict[str, Any]]:
        """
        Get top learnings relevant to specific services.

        Ordered by success rate for quick lookup during investigations.

        Args:
            services: List of service names
            limit: Maximum results

        Returns:
            List of learnings
        """
        return self.find_learnings(services=services, limit=limit)

    def get_learnings_since(self, since, limit: int = 50) -> List[Dict[str, Any]]:
        """Get all learnings created since a given timestamp."""
        with self.session_scope() as session:
            learnings = session.query(InvestigationLearning).filter(
                InvestigationLearning.created_at >= since,
                InvestigationLearning.deprecated.isnot(True)
            ).order_by(InvestigationLearning.created_at.desc()).limit(limit).all()
            return [self._learning_to_dict(l) for l in learnings]

    def _learning_to_dict(self, learning: 'InvestigationLearning') -> Dict[str, Any]:
        """Convert an InvestigationLearning to a dictionary."""
        return {
            'id': learning.id,
            'created_at': learning.created_at.isoformat() if learning.created_at else None,
            'updated_at': learning.updated_at.isoformat() if learning.updated_at else None,
            'investigation_id': learning.investigation_id,
            'host_id': learning.host_id,
            'learning_type': learning.learning_type,
            'title': learning.title,
            'description': learning.description,
            'applies_when': learning.applies_when,
            'solution_steps': learning.solution_steps,
            'services': learning.services,
            'tags': learning.tags,
            'category': learning.category,
            'times_applied': learning.times_applied,
            'times_successful': learning.times_successful,
            'success_rate': learning.success_rate,
            'verified': learning.verified,
            'deprecated': learning.deprecated,
        }

    # ============================= Statistics =================================

    def get_stats(self) -> Dict[str, Any]:
        """Get knowledge base statistics."""
        with self.session_scope() as session:
            return {
                "enabled": True,
                "db_type": "postgresql",
                "system_profiles_count": session.query(SystemProfile).count(),
                "has_system_purpose": session.query(SystemPurpose).count() > 0,
                "baselines_count": session.query(BaselineState).count(),
                "drift_events_count": session.query(DriftEvent).count(),
                "investigations_count": session.query(Investigation).count(),
                "uninvestigated_drift_count": session.query(DriftEvent).filter_by(investigated=False).count()
            }

    # ============================= Investigation Priority Helpers =====================

    def get_trigger_occurrences(self, trigger: str, hours: int = 1) -> int:
        """
        Count how many times a similar trigger occurred in the last N hours.

        Uses fuzzy matching on trigger text to find similar issues.

        Args:
            trigger: The trigger text to match
            hours: How far back to look (default 1 hour)

        Returns:
            Count of similar investigations
        """
        from datetime import timedelta
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

        # Extract key terms for matching (lowercase, remove noise)
        trigger_lower = trigger.lower().strip()

        with self.session_scope() as session:
            # Use PostgreSQL ILIKE for case-insensitive partial matching
            # Match investigations where trigger contains key terms
            count = session.query(Investigation).filter(
                Investigation.started_at >= cutoff,
                func.lower(Investigation.trigger).contains(trigger_lower[:50])  # First 50 chars
            ).count()

            # If no exact match, try to match on service name patterns
            if count == 0:
                # Extract potential service name (common patterns)
                import re
                service_match = re.search(r'(\w[\w-]{2,})', trigger_lower)
                if service_match:
                    service_name = service_match.group(1)
                    count = session.query(Investigation).filter(
                        Investigation.started_at >= cutoff,
                        func.lower(Investigation.trigger).contains(service_name)
                    ).count()

            return count

    def get_escalation_count(self, trigger: str, days: int = 7) -> int:
        """
        Count how many times similar issues were escalated in the last N days.

        Args:
            trigger: The trigger text to match
            days: How far back to look (default 7 days)

        Returns:
            Count of escalated investigations with similar triggers
        """
        from datetime import timedelta
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        trigger_lower = trigger.lower().strip()

        with self.session_scope() as session:
            return session.query(Investigation).filter(
                Investigation.started_at >= cutoff,
                Investigation.outcome == 'escalated',
                func.lower(Investigation.trigger).contains(trigger_lower[:50])
            ).count()

    def get_failed_remediation_count(self, trigger: str, days: int = 7) -> int:
        """
        Count failed remediations for similar issues.

        Args:
            trigger: The trigger text to match
            days: How far back to look (default 7 days)

        Returns:
            Count of failed investigations with similar triggers
        """
        from datetime import timedelta
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        trigger_lower = trigger.lower().strip()

        with self.session_scope() as session:
            return session.query(Investigation).filter(
                Investigation.started_at >= cutoff,
                Investigation.outcome == 'failed',
                func.lower(Investigation.trigger).contains(trigger_lower[:50])
            ).count()

    def get_last_investigation_time(self, trigger: str) -> Optional[datetime]:
        """
        Get the time of the most recent investigation for a similar issue.

        Args:
            trigger: The trigger text to match

        Returns:
            Datetime of last investigation, or None if never investigated
        """
        trigger_lower = trigger.lower().strip()

        with self.session_scope() as session:
            result = session.query(Investigation.started_at).filter(
                func.lower(Investigation.trigger).contains(trigger_lower[:50])
            ).order_by(Investigation.started_at.desc()).first()

            return result[0] if result else None

    def get_affected_services_from_correlations(self, service_name: str) -> List[str]:
        """
        Get services that are correlated with the given service.

        Uses ServiceCorrelation table to find related services.

        Args:
            service_name: The primary service name

        Returns:
            List of correlated service names
        """
        with self.session_scope() as session:
            # Get services where this is service_a
            correlations_a = session.query(ServiceCorrelation.service_b).filter(
                ServiceCorrelation.service_a == service_name
            ).all()

            # Get services where this is service_b
            correlations_b = session.query(ServiceCorrelation.service_a).filter(
                ServiceCorrelation.service_b == service_name
            ).all()

            services = set()
            for (svc,) in correlations_a:
                services.add(svc)
            for (svc,) in correlations_b:
                services.add(svc)

            return list(services)

    def calculate_investigation_priority(self, trigger: str, operator_flagged: bool = False) -> int:
        """
        Calculate dynamic priority for an investigation based on multiple factors.

        Priority ranges from 1 (highest) to 10 (lowest).

        Args:
            trigger: The trigger text that prompted investigation
            operator_flagged: Whether operator marked this as urgent

        Returns:
            Priority value 1-10
        """
        from agent.priority import calculate_priority_from_trigger

        # Get historical data
        occurrences_1h = self.get_trigger_occurrences(trigger, hours=1)
        occurrences_24h = self.get_trigger_occurrences(trigger, hours=24)
        escalations = self.get_escalation_count(trigger, days=7)
        failed_remediations = self.get_failed_remediation_count(trigger, days=7)

        # Calculate time since last investigation
        last_time = self.get_last_investigation_time(trigger)
        if last_time:
            minutes_since = (datetime.now(timezone.utc) - last_time).total_seconds() / 60
        else:
            minutes_since = float('inf')

        # Get affected services if we can identify the service
        import re
        service_match = re.search(r'(\w[\w-]{2,})', trigger.lower())
        affected_services = None
        if service_match:
            service_name = service_match.group(1)
            affected_services = self.get_affected_services_from_correlations(service_name)

        # Calculate priority
        result = calculate_priority_from_trigger(
            trigger=trigger,
            occurrences_last_hour=occurrences_1h,
            occurrences_last_24h=occurrences_24h,
            previous_escalations=escalations,
            failed_remediations=failed_remediations,
            operator_flagged=operator_flagged,
            affected_services=affected_services,
            minutes_since_last_investigation=minutes_since,
        )

        _log("debug", "Calculated investigation priority",
             trigger=trigger[:100],
             priority=result.priority,
             reasoning=result.reasoning,
             severity_score=result.severity_score,
             impact_score=result.impact_score,
             history_score=result.history_score,
             time_score=result.time_score)

        return result.priority

    # ============================= Investigation Queue =================================

    def queue_investigation(
        self,
        queue_type: str,
        investigation_id: Optional[int] = None,
        target_service: Optional[str] = None,
        operator_context: Optional[str] = None,
        priority: Optional[int] = None,
        trigger: Optional[str] = None,
        auto_priority: bool = True,
        operator_flagged: bool = False
    ) -> int:
        """
        Add an investigation to the queue (from triage actions).

        Args:
            queue_type: Type of queue entry ('retry', 'context', 'service_check')
            investigation_id: Parent investigation ID if retriggering
            target_service: Specific service to investigate
            operator_context: Notes/context from operator
            priority: Explicit priority (1-10, lower = higher priority).
                     If None and auto_priority=True, calculated dynamically.
            trigger: Trigger text for auto-priority calculation
            auto_priority: If True, calculate priority from trigger/context
            operator_flagged: If True, boosts priority for urgent issues

        Returns:
            Queue ID
        """
        # Calculate priority if not explicitly provided
        if priority is None and auto_priority:
            # Build trigger text from available context
            if trigger:
                priority_trigger = trigger
            elif operator_context:
                priority_trigger = operator_context
            elif target_service:
                priority_trigger = f"service check for {target_service}"
            else:
                priority_trigger = queue_type

            priority = self.calculate_investigation_priority(
                trigger=priority_trigger,
                operator_flagged=operator_flagged
            )
        elif priority is None:
            priority = 5  # Default mid-priority

        with self.session_scope() as session:
            queue_item = InvestigationQueue(
                investigation_id=investigation_id,
                queue_type=queue_type,
                target_service=target_service,
                operator_context=operator_context,
                priority=priority,
                status='pending'
            )
            session.add(queue_item)
            session.flush()
            queue_id = queue_item.id
            _log("info", "Investigation queued",
                 queue_id=queue_id, type=queue_type, priority=priority,
                 auto_calculated=auto_priority and trigger is not None)
            return queue_id

    def get_next_queued_investigation(self) -> Optional[Dict[str, Any]]:
        """Get the next pending investigation from the queue (highest priority first)."""
        with self.session_scope() as session:
            item = session.query(InvestigationQueue).filter_by(
                status='pending'
            ).order_by(
                InvestigationQueue.priority.asc(),
                InvestigationQueue.created_at.asc()
            ).first()

            if item:
                # Mark as processing
                item.status = 'processing'
                session.flush()
                return {
                    "id": item.id,
                    "queue_type": item.queue_type,
                    "investigation_id": item.investigation_id,
                    "target_service": item.target_service,
                    "operator_context": item.operator_context,
                    "priority": item.priority,
                    "created_at": item.created_at.isoformat() if item.created_at else None
                }
            return None

    def complete_queued_investigation(self, queue_id: int, result_investigation_id: int) -> None:
        """Mark a queued investigation as completed with result."""
        with self.session_scope() as session:
            item = session.query(InvestigationQueue).filter_by(id=queue_id).first()
            if item:
                item.status = 'completed'
                item.processed_at = datetime.now(timezone.utc)
                item.result_investigation_id = result_investigation_id
                _log("info", "Queue item completed",
                     queue_id=queue_id, result_investigation_id=result_investigation_id)

    def cancel_queued_investigation(self, queue_id: int) -> bool:
        """Cancel a queued investigation."""
        with self.session_scope() as session:
            item = session.query(InvestigationQueue).filter_by(id=queue_id, status='pending').first()
            if item:
                item.status = 'cancelled'
                _log("info", "Queue item cancelled", queue_id=queue_id)
                return True
            return False

    # ---- remediation queue ---------------------------------------------------

    def queue_remediation(
        self,
        remediation_class: str,
        payload: Dict[str, Any],
        investigation_id: Optional[int] = None,
        host_id: str = 'default',
        risk: str = 'high',
        confidence: Optional[float] = None,
        priority: int = 5,
        dedupe_key: Optional[str] = None,
        pr_url: Optional[str] = None,
    ) -> Optional[int]:
        """Record a recommendation for remediation and return its queue id.

        The auto-execute gate runs here: only low-risk, mechanizable classes
        at/above the confidence threshold enter 'queued' (drainable by the
        executor). Everything else is still recorded — as 'needs-human' — so
        the queue is the single ledger of everything that wants doing. Unknown
        classes fall back to 'manual'.

        ``dedupe_key`` suppresses duplicates: if a non-terminal row already
        carries the same key, returns None instead of enqueuing again — so a
        recurring sweep finding doesn't pile up daily. Since CFOP-538 every
        caller asks cfop-dedupe first (CFOperator._dedupe_decide), so this check
        is the backstop, and the whole decision while the service is down.
        Nothing but the agent's enqueue sites may call this
        (tests/test_dedupe_funnel.py). The match runs against
        ``payload['dedupe_key']``, which this function does NOT inject — the
        caller must put the key in the payload as well as the kwarg, or the
        key silently never matches anything.

        ``pr_url`` (CFOP-116) means the investigation opened the PR itself:
        the row enters as 'pr-open' carrying it — the state the executor's
        completion would have produced — so the PR reconciler owns it from
        the start and the drainer never sees it.
        """
        remediation_class, risk = normalize_remediation_fields(remediation_class, risk)
        pr_url = str(pr_url or '').strip() or None
        investigation_id = published_investigation_id(investigation_id)
        if pr_url:
            status = 'pr-open'
        else:
            status = 'queued' if self.is_auto_eligible(
                remediation_class, risk, confidence) else 'needs-human'

        with self.session_scope() as session:
            if dedupe_key:
                existing = session.query(RemediationQueue.id).filter(
                    RemediationQueue.status.notin_(('resolved', 'rejected')),
                    RemediationQueue.payload['dedupe_key'].astext == dedupe_key,
                ).first()
                if existing:
                    _log("info", "Remediation dedup skip",
                         dedupe_key=dedupe_key, existing_id=existing[0])
                    return None
            item = RemediationQueue(
                investigation_id=investigation_id,
                host_id=host_id,
                remediation_class=remediation_class,
                risk=risk,
                confidence=confidence,
                status=status,
                priority=priority,
                payload=payload,
                pr_url=pr_url,
            )
            session.add(item)
            session.flush()
            queue_id = item.id
            _log("info", "Remediation queued", queue_id=queue_id,
                 remediation_class=remediation_class, risk=risk,
                 confidence=confidence, status=status)
        return queue_id

    def queue_confirmed_host_command(self, payload: Dict[str, Any], executor_job_name: str,
                                     host_id: str = 'default') -> int:
        """Record one console-confirmed host command, already claimed (CFOP-442).

        Not ``queue_remediation``: that applies the auto-execute gate, which
        asks whether a *model* may run something unattended, and a named admin
        already answered for this command. The row enters ``claimed`` with its
        Job name so the drainer never picks it up and the open-PR cap cannot
        hold it, and the reaper still recovers a Job that dies. ``payload``
        must carry ``source = CONSOLE_CONFIRMED_SOURCE``; that is what keeps
        ``fail_remediation`` from ever re-queueing it.
        """
        if (payload or {}).get('source') != CONSOLE_CONFIRMED_SOURCE:
            raise ValueError("a confirmed host command must carry source "
                             f"{CONSOLE_CONFIRMED_SOURCE!r}")
        with self.session_scope() as session:
            item = RemediationQueue(
                investigation_id=None,
                host_id=host_id or 'default',
                remediation_class='node-action',
                risk='high',
                confidence=None,
                status='claimed',
                priority=1,
                payload=payload,
                executor_job_name=executor_job_name,
                claimed_at=datetime.now(timezone.utc),
            )
            session.add(item)
            session.flush()
            _log("info", "Confirmed host command recorded", queue_id=item.id,
                 job=executor_job_name)
            return item.id

    def find_open_remediation_by_dedupe_key(self, dedupe_key: str) -> Optional[Dict[str, Any]]:
        """Return the non-terminal remediation row carrying ``dedupe_key``, or None.

        The read half of the dedupe contract above: lets a feed ask "is this
        problem already on the worklist?" before dispatching another
        investigation for it (CFOP-46 part D). Same terminal-state semantics
        as the enqueue-side suppression — a resolved/rejected row does not
        match, so a genuine recurrence is investigated again.
        """
        if not dedupe_key:
            return None
        with self.session_scope() as session:
            row = session.query(RemediationQueue).filter(
                RemediationQueue.status.notin_(('resolved', 'rejected')),
                RemediationQueue.payload['dedupe_key'].astext == dedupe_key,
            ).first()
            if row:
                return remediation_row_dict(row)
            # CFOP-453: a row that absorbed an enqueue keyed another way
            # carries that key as an alias, and answers for it here -- or the
            # sweep that stamped the key re-dispatches every morning.
            # Python-side over the bounded open set rather than a JSONB
            # containment query: nothing exercises that operator before
            # production, and the open set is small.
            for cand in session.query(RemediationQueue).filter(
                RemediationQueue.status.notin_(('resolved', 'rejected')),
            ).order_by(RemediationQueue.created_at.desc()).limit(100):
                if payload_carries_dedupe_key(cand.payload, dedupe_key):
                    return remediation_row_dict(cand)
            return None

    def record_remediation_alias(self, remediation_id: int, dedupe_key: str,
                                 limit: int = 25) -> bool:
        """Record a dedupe key that folded onto this row (CFOP-453).

        The counterpart of record_remediation_absorbed for the KEY rather than
        the summary: find_open_remediation_by_dedupe_key answers for aliases,
        which is what keeps the sweep/summary loop-break (CFOP-46 D) intact
        when a dispatch-keyed enqueue folds onto a target-keyed row. Bounded
        and de-duplicated like the absorbed list.
        """
        key = str(dedupe_key or '').strip()
        if not key:
            return False
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return False
            payload = dict(item.payload or {}) if isinstance(item.payload, dict) else {}
            aliases = list(payload.get('dedupe_aliases') or [])
            if key == payload.get('dedupe_key') or key in aliases or len(aliases) >= limit:
                return False
            aliases.append(key)
            payload['dedupe_aliases'] = aliases
            item.payload = payload
            _log("info", "Remediation dedupe alias recorded",
                 queue_id=remediation_id, dedupe_key=key, alias_count=len(aliases))
            return True

    def record_remediation_absorbed(self, remediation_id: int, summary: str,
                                    limit: int = 25) -> bool:
        """Append a folded finding to the surviving row's payload.

        Written for the CFOP-71 node collapse; the CFOP-78 identifier fold
        records through it too — any tier that absorbs a row instead of
        enqueuing it leaves its trace here, so a fold is never silent.
        Bounded and de-duplicated: a flapping alert must not grow the payload
        without limit, and the same symptom re-firing is not new information.
        """
        text = str(summary or '').strip()[:200]
        if not text:
            return False
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return False
            payload = dict(item.payload or {}) if isinstance(item.payload, dict) else {}
            absorbed = list(payload.get('absorbed') or [])
            if text in absorbed or len(absorbed) >= limit:
                return False
            absorbed.append(text)
            payload['absorbed'] = absorbed
            item.payload = payload
            _log("info", "Remediation absorbed symptom",
                 queue_id=remediation_id, absorbed_count=len(absorbed))
            return True

    def resolve_node_incidents_for_ready_hosts(self, ready_hosts) -> List[int]:
        """Close open node-incident rows whose host is Ready again (CFOP-71).

        A 'manual' row saying "go physically check the power cable" has no path
        through the executor by definition — it is a notification, not a
        remediation, and it sits on the worklist until a human clicks it. When
        the node comes back, the paperwork should close itself; otherwise the
        collapse only trades twelve stale needs-human rows for one.

        Matched on the ``node-down-<host>`` key this feed owns, so no row a
        human or another feed created is ever auto-resolved, and only rows that
        are still pure paperwork ('queued' / 'needs-human') are touched — see
        the whitelist below for why each other status is excluded. Returns the
        ids closed.
        """
        keys = {f"node-down-{str(h).strip().lower()}" for h in (ready_hosts or []) if str(h).strip()}
        if not keys:
            return []
        closed: List[int] = []
        with self.session_scope() as session:
            rows = session.query(RemediationQueue).filter(
                RemediationQueue.status.notin_(('resolved', 'rejected')),
                RemediationQueue.payload['dedupe_key'].astext.in_(tuple(keys)),
            ).all()
            for item in rows:
                if not node_incident_is_auto_resolvable(item.status):
                    continue
                item.status = 'resolved'
                item.completed_at = datetime.now(timezone.utc)
                result = dict(item.result or {}) if isinstance(item.result, dict) else {}
                result['auto_resolved'] = 'node returned to Ready'
                item.result = result
                closed.append(item.id)
                _log("info", "Node incident auto-resolved", queue_id=item.id)
        return closed

    def claim_next_remediation(
        self,
        executor_job_name: str,
        exclude_ids: Optional[Iterable[int]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Lease the highest-priority queued remediation for an executor Job.

        Sets status='claimed' + executor_job_name + claimed_at atomically so a
        crashed executor leaves a stale lease the reaper can recover. Returns
        the work order, or None when the queue is empty.

        ``exclude_ids`` skips rows already released this drain tick (e.g.
        awaiting change-record approval) so they cannot starve later items.
        """
        skip = {int(i) for i in (exclude_ids or []) if i is not None}
        with self.session_scope() as session:
            q = session.query(RemediationQueue).filter_by(status='queued')
            if skip:
                q = q.filter(~RemediationQueue.id.in_(skip))
            item = q.order_by(
                RemediationQueue.priority.asc(),
                RemediationQueue.created_at.asc(),
            ).first()
            if not item:
                return None
            item.status = 'claimed'
            item.executor_job_name = executor_job_name
            item.claimed_at = datetime.now(timezone.utc)
            session.flush()
            _log("info", "Remediation claimed", queue_id=item.id, job=executor_job_name)
            return {
                "id": item.id,
                "investigation_id": item.investigation_id,
                "host_id": item.host_id,
                "remediation_class": item.remediation_class,
                "risk": item.risk,
                "confidence": item.confidence,
                "attempts": item.attempts,
                "payload": item.payload,
                "result": item.result,
                "pr_url": item.pr_url,
            }

    def merge_remediation_payload(
        self,
        remediation_id: int,
        patch: Dict[str, Any],
        *,
        pr_url: Optional[str] = None,
    ) -> bool:
        """Merge keys into a remediation's payload JSONB without changing status.

        Used to stamp follow-up metadata (reporting LLM, deep-PR attempt
        outcome) onto a row that was just enqueued. ``pr_url`` is optional so a
        successful deep-PR open can set the column in the same write. Returns
        False if the id is unknown, or if ``patch`` is empty/invalid and
        ``pr_url`` is None (nothing to apply).
        """
        if not isinstance(patch, dict) or not patch:
            if pr_url is None:
                return False
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return False
            if isinstance(patch, dict) and patch:
                existing = dict(item.payload or {}) if isinstance(item.payload, dict) else {}
                existing.update(patch)
                item.payload = existing
            if pr_url is not None:
                item.pr_url = pr_url
            return True

    def merge_remediation_result(self, remediation_id: int, patch: Dict[str, Any]) -> bool:
        """Merge keys into a remediation's result JSONB without touching status.

        The tracker tick's bookkeeping write (CFOP-170): ``result.tracker`` —
        ref, key, synced_status, last error. update_remediation_status would
        re-stamp completed_at and log a status change that did not happen, and
        release_remediation_claim forces 'queued'; neither is a carrier for a
        result-only patch. Returns False for an unknown id or an empty patch.
        """
        if not isinstance(patch, dict) or not patch:
            return False
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return False
            existing = dict(item.result or {}) if isinstance(item.result, dict) else {}
            existing.update(patch)
            item.result = existing
            return True

    def update_remediation_status(
        self,
        remediation_id: int,
        status: str,
        *,
        pr_url: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
        last_error: Optional[str] = None,
    ) -> bool:
        """Transition a remediation to a new status (executor/verify/PR hooks).

        Terminal states ('resolved', 'rejected', 'needs-human') stamp
        completed_at. When ``result`` is provided it is merged into the
        existing dict (same as ``release_remediation_claim``) so callers do
        not clobber prior attempt / change-record fields. Returns False if
        the id is unknown.
        """
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return False
            item.status = status
            if pr_url is not None:
                item.pr_url = pr_url
            if result is not None:
                existing = dict(item.result or {}) if isinstance(item.result, dict) else {}
                existing.update(result)
                item.result = existing
            if last_error is not None:
                item.last_error = last_error
            if status in ('resolved', 'rejected', 'needs-human'):
                item.completed_at = datetime.now(timezone.utc)
            _log("info", "Remediation status updated", queue_id=remediation_id, status=status)
            return True

    def release_remediation_claim(
        self,
        remediation_id: int,
        *,
        result: Optional[Dict[str, Any]] = None,
        last_error: Optional[str] = None,
    ) -> bool:
        """Return a claimed row to queued without burning an attempt.

        Used when the change-record microservice has opened a record but
        approval is not yet available — the next drain tick will reclaim and
        re-check. Optionally merges ``result`` (e.g. change_record ref) so the
        open is not repeated.
        """
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return False
            item.status = 'queued'
            item.executor_job_name = None
            item.claimed_at = None
            if result is not None:
                existing = dict(item.result or {}) if isinstance(item.result, dict) else {}
                existing.update(result)
                item.result = existing
            if last_error is not None:
                item.last_error = last_error
            _log("info", "Remediation claim released", queue_id=remediation_id)
            return True

    def fail_remediation(self, remediation_id: int, error: str,
                         result: Optional[Dict[str, Any]] = None) -> str:
        """Mark a remediation attempt failed; retry until the attempt cap.

        Increments attempts and re-queues (clearing the lease) while under
        the configured attempt cap, otherwise routes to 'needs-human'. Returns
        the resulting status ('queued' | 'needs-human' | 'unknown'). Optionally
        merges ``result`` into the row's result, as release_remediation_claim
        does (the refused commands of a node-action plan, CFOP-319).
        """
        cap = self.remediation_policy().max_attempts
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return 'unknown'
            item.attempts = (item.attempts or 0) + 1
            item.last_error = error
            if result is not None:
                existing = dict(item.result or {}) if isinstance(item.result, dict) else {}
                existing.update(result)
                item.result = existing
            payload = item.payload if isinstance(item.payload, dict) else {}
            if payload.get('source') == CONSOLE_CONFIRMED_SOURCE:
                # A confirmed command is never retried (CFOP-442). Re-queueing
                # would hand it to the drainer, which would run it again later
                # with nobody watching — not the command anyone approved. The
                # reaper reaches here for a Job that died mid-run, and whether
                # the command took effect is then unknown, which is exactly
                # why it must not run a second time on its own.
                item.status = 'failed'
                item.completed_at = datetime.now(timezone.utc)
                _log("info", "Confirmed remediation failed, not retried",
                     queue_id=remediation_id, attempts=item.attempts)
                return item.status
            if item.attempts >= cap:
                item.status = 'needs-human'
                item.completed_at = datetime.now(timezone.utc)
            else:
                item.status = 'queued'
                item.executor_job_name = None
                item.claimed_at = None
            _log("info", "Remediation failed", queue_id=remediation_id,
                 attempts=item.attempts, status=item.status)
            return item.status

    def requeue_stale_remediations(self, lease_timeout_s: Optional[int] = None) -> int:
        """Reaper: requeue in-flight remediations whose lease has expired.

        An executor Job that died (OOM/evicted) leaves a row stuck in 'claimed'
        or 'executing'. Past the lease timeout we treat it as dead, count the
        attempt, and recover it via fail_remediation (re-queue or needs-human).
        Returns the number of rows recovered.
        """
        if lease_timeout_s is None:
            lease_timeout_s = self.remediation_policy().lease_timeout_s
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=lease_timeout_s)
        with self.session_scope() as session:
            stale = session.query(RemediationQueue).filter(
                RemediationQueue.status.in_(_REMEDIATION_INFLIGHT),
                RemediationQueue.claimed_at.isnot(None),
                RemediationQueue.claimed_at < cutoff,
            ).all()
            stale_ids = [item.id for item in stale]
        for rid in stale_ids:
            self.fail_remediation(rid, "lease expired (executor Job presumed dead)")
        if stale_ids:
            _log("info", "Reaped stale remediations", count=len(stale_ids), ids=stale_ids)
        return len(stale_ids)

    def count_remediations_by_status(self) -> Dict[str, int]:
        """Return {status: count} across the remediation queue (for metrics)."""
        with self.session_scope() as session:
            rows = session.query(
                RemediationQueue.status, func.count(RemediationQueue.id)
            ).group_by(RemediationQueue.status).all()
            return {status: int(n) for status, n in rows}

    def list_open_remediations(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Non-terminal rows, newest first — id and payload only.

        The read side of the CFOP-78 repeat fold. Same terminal-state
        semantics as find_open_remediation_by_dedupe_key: resolved/rejected
        rows never match, so a genuine recurrence of a fixed problem enqueues
        fresh rather than folding onto its own history.
        """
        with self.session_scope() as session:
            rows = session.query(RemediationQueue).filter(
                RemediationQueue.status.notin_(('resolved', 'rejected'))
            ).order_by(RemediationQueue.created_at.desc()).limit(limit).all()
            return [{"id": r.id, "payload": r.payload} for r in rows]

    def list_open_remediations_for_dedupe(self) -> List[Dict[str, Any]]:
        """Every non-terminal row, newest first: id, status, class, host and
        payload.

        The dedupe funnel's snapshot (CFOP-538). Unlike list_open_remediations
        there is no limit: the enqueue-side exact check reads every open row,
        and the service is sent the same set so it can apply the fold's
        100-row window itself. The service is sent id, status and payload
        only; class and host are for the model step (CFOP-545).
        """
        with self.session_scope() as session:
            rows = session.query(RemediationQueue).filter(
                RemediationQueue.status.notin_(('resolved', 'rejected'))
            ).order_by(RemediationQueue.created_at.desc()).all()
            return [{"id": r.id, "status": r.status, "remediation_class": r.remediation_class,
                     "host_id": r.host_id, "payload": r.payload} for r in rows]

    #: Statuses the tracker tick may have to act on (CFOP-170). Everything the
    #: lifecycle table in tracker_sync.decide names, and nothing else, so an
    #: executing row with a ref is never listed and never commented on mid-run.
    _TRACKER_ACTIONABLE_STATUSES = ('needs-human', 'pr-open', 'queued', 'resolved', 'rejected', 'filed')
    #: After a failed tracker call a row waits 60s × 2^error_count (capped at
    #: this exponent, ~64 min) before it is listed again. Backoff, not a cap:
    #: a row must never be dropped for good — a create after an outage and a
    #: transition after a console Resolve both have to happen eventually, and
    #: every success resets the count.
    _TRACKER_BACKOFF_MAX_EXPONENT = 6

    def list_remediations_for_tracker(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Rows whose tracker item is behind their status, oldest-touched first.

        Three shapes, all read off ``result.tracker`` so there is no column:

          - no ref yet, and the row is parked (needs-human) or PR-open → create;
          - a ref and status 'filed' → poll the item (rotated by checked_at);
          - a ref and any other actionable status the item has not been told
            about (synced_status distinct from status) → comment / transition.

        A row whose last tracker call failed is held back for an exponential
        backoff (see ``_TRACKER_BACKOFF_MAX_EXPONENT``) rather than dropped:
        the error stays visible on the row, a dead backend is not hammered by
        every tick, and nothing is ever given up on for good.
        """
        from sqlalchemy import Integer, and_
        tr = RemediationQueue.result['tracker']
        ref = tr['ref'].astext
        synced = tr['synced_status'].astext
        errors = func.coalesce(cast(tr['error_count'].astext, Integer), 0)
        error_at = tr['error_at'].astext
        touched = func.coalesce(tr['checked_at'].astext, tr['synced_at'].astext)
        backoff_over = or_(
            errors == 0,
            error_at.is_(None),
            cast(error_at, TIMESTAMP(timezone=True)) < func.now() - func.make_interval(
                0, 0, 0, 0, 0, 0,
                60 * func.power(2, func.least(errors, self._TRACKER_BACKOFF_MAX_EXPONENT))),
        )
        with self.session_scope() as session:
            rows = session.query(RemediationQueue).filter(
                RemediationQueue.status.in_(self._TRACKER_ACTIONABLE_STATUSES),
                backoff_over,
                or_(
                    and_(ref.is_(None), RemediationQueue.status.in_(('needs-human', 'pr-open'))),
                    and_(ref.isnot(None), RemediationQueue.status == 'filed'),
                    and_(ref.isnot(None), RemediationQueue.status != 'filed',
                         or_(synced.is_(None), synced != RemediationQueue.status)),
                ),
            ).order_by(touched.asc().nulls_first(), RemediationQueue.created_at.asc()
            ).limit(max(1, int(limit))).all()
            return [remediation_row_dict(r) for r in rows]

    def list_remediations_by_status(self, status: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Return remediation rows in a given status (oldest first).

        Used by the PR reconciler to find 'pr-open' rows whose PR may have been
        merged or closed.
        """
        with self.session_scope() as session:
            rows = session.query(RemediationQueue).filter_by(
                status=status
            ).order_by(RemediationQueue.created_at.asc()).limit(limit).all()
            return [{
                "id": r.id,
                "investigation_id": r.investigation_id,
                "host_id": r.host_id,
                "remediation_class": r.remediation_class,
                "pr_url": r.pr_url,
                "payload": r.payload,
            } for r in rows]

    def list_remediations(self, status: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        """List remediation queue rows (newest first) for the operator console."""
        with self.session_scope() as session:
            q = session.query(RemediationQueue)
            if status:
                q = q.filter_by(status=status)
            rows = q.order_by(RemediationQueue.created_at.desc()).limit(limit).all()
            return [remediation_row_dict(r) for r in rows]

    def list_remediations_for_investigation(self, investigation_id: int,
                                            limit: int = 10) -> List[Dict[str, Any]]:
        """Remediation rows fed from one investigation, newest first.

        Their ``host_id`` is the only place the *affected* host survives in the
        database: it comes from the classified finding, whereas
        ``Investigation.host_id`` is the area-of-responsibility field naming the
        agent that ran the investigation. The cockpit ladder needs the former.
        """
        with self.session_scope() as session:
            rows = (session.query(RemediationQueue)
                    .filter_by(investigation_id=investigation_id)
                    .order_by(RemediationQueue.created_at.desc())
                    .limit(limit).all())
            return [remediation_row_dict(r) for r in rows]

    def get_remediation(self, remediation_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a single remediation row (full detail), or None."""
        with self.session_scope() as session:
            r = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            return remediation_row_dict(r) if r else None

    @staticmethod
    def remediation_approve_conflict(row) -> Optional[str]:
        """Method access to the module-level policy for API-layer callers.

        web_server reaches everything through ``operator.kb`` and imports
        nothing from ``agent/``; exposing the pure function as a (delegated)
        method keeps that boundary intact.
        """
        return remediation_approve_conflict(row)

    def reclassify_remediation(self, remediation_id: int, remediation_class: Optional[str] = None,
                               risk: Optional[str] = None, confidence: Optional[float] = None,
                               repo: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Operator override of class/risk/confidence (+ target repo); re-runs the gate.

        Only re-gates rows that aren't in flight or terminal (queued / needs-human
        / failed): an eligible combo -> 'queued', otherwise 'needs-human'. ``repo``
        (when given) is merged into payload so the executor targets that repo.
        Returns the updated row, or None if unknown.
        """
        _regate = ('queued', 'needs-human', 'failed')
        with self.session_scope() as session:
            item = session.query(RemediationQueue).filter_by(id=remediation_id).first()
            if not item:
                return None
            nc = remediation_class if remediation_class is not None else item.remediation_class
            nr = risk if risk is not None else item.risk
            item.remediation_class, item.risk = normalize_remediation_fields(nc, nr)
            if confidence is not None:
                item.confidence = confidence
            if repo is not None:
                # reassign (not mutate) so SQLAlchemy tracks the JSONB change
                item.payload = {**(item.payload or {}), 'repo': repo.strip() or None}
            if item.status in _regate:
                item.status = 'queued' if self.is_auto_eligible(
                    item.remediation_class, item.risk, item.confidence) else 'needs-human'
            session.flush()
            _log("info", "Remediation reclassified", queue_id=remediation_id,
                 remediation_class=item.remediation_class, risk=item.risk, status=item.status)
            return remediation_row_dict(item)

    def get_queue_wait_time_seconds(self, queue_id: int) -> Optional[float]:
        """Get the time a queue item waited before processing (seconds)."""
        with self.session_scope() as session:
            item = session.query(InvestigationQueue).filter_by(id=queue_id).first()
            if item and item.created_at and item.processed_at:
                return (item.processed_at - item.created_at).total_seconds()
            return None

    def get_investigation_queue(self, include_completed: bool = False, limit: int = 50) -> List[Dict[str, Any]]:
        """Get the investigation queue."""
        with self.session_scope() as session:
            query = session.query(InvestigationQueue)
            if not include_completed:
                query = query.filter(InvestigationQueue.status.in_(['pending', 'processing']))
            query = query.order_by(
                InvestigationQueue.status.asc(),  # pending first
                InvestigationQueue.priority.asc(),
                InvestigationQueue.created_at.desc()
            ).limit(limit)

            return [
                {
                    "id": item.id,
                    "created_at": item.created_at.isoformat() if item.created_at else None,
                    "investigation_id": item.investigation_id,
                    "queue_type": item.queue_type,
                    "target_service": item.target_service,
                    "operator_context": item.operator_context,
                    "priority": item.priority,
                    "status": item.status,
                    "processed_at": item.processed_at.isoformat() if item.processed_at else None,
                    "result_investigation_id": item.result_investigation_id
                }
                for item in query.all()
            ]

    def get_investigation(self, investigation_id: int) -> Optional[Dict[str, Any]]:
        """Get a single investigation by ID."""
        with self.session_scope() as session:
            inv = session.query(Investigation).filter_by(id=investigation_id).first()
            if inv:
                return {
                    "id": inv.id,
                    "started_at": inv.started_at.isoformat() if inv.started_at else None,
                    "completed_at": inv.completed_at.isoformat() if inv.completed_at else None,
                    "trigger": inv.trigger,
                    "findings": inv.findings,
                    "outcome": inv.outcome,
                    "duration_seconds": inv.duration_seconds,
                    "tool_calls_count": inv.tool_calls_count,
                    "parent_investigation_id": inv.parent_investigation_id,
                    "operator_notes": inv.operator_notes,
                    "triage_action": inv.triage_action,
                    "host_id": inv.host_id,
                    "alert_id": inv.alert_id,
                    # What humans worked out in a cockpit against this
                    # investigation (CFOP-37). Read here rather than through a
                    # second endpoint because every consumer that wants the
                    # investigation wants this too — the console drawer, the
                    # attach briefing, and the chat tool all go through this
                    # one call, and a session nobody can see is not write-back.
                    "sessions": self._cockpit_sessions(session, investigation_id, 10),
                }
            return None

    # Reachable from the console since CFOP-65, but only for the 'resolved'
    # and 'ack' actions. 'retry'/'context' would need the re-investigation
    # path wired (enqueue_investigation is the live one — the
    # InvestigationQueue table below is dead), and 'suppress' needs a reader
    # first (see add_suppression_pattern).
    def update_investigation_triage(
        self,
        investigation_id: int,
        triage_action: str,
        operator_notes: Optional[str] = None,
        outcome: Optional[str] = None
    ) -> bool:
        """Update an investigation with triage action."""
        with self.session_scope() as session:
            inv = session.query(Investigation).filter_by(id=investigation_id).first()
            if inv:
                inv.triage_action = triage_action
                if operator_notes:
                    inv.operator_notes = operator_notes
                if outcome:
                    inv.outcome = outcome
                _log("info", "Investigation triage updated",
                     investigation_id=investigation_id, action=triage_action)
                return True
            return False

    # ============================= Suppression Patterns =================================

    # UNIMPLEMENTED SUBSYSTEM (CFOP-65). Nothing calls these and, more to the
    # point, NOTHING READS suppression_patterns — no alert or triage path
    # filters against them. Wiring a "suppress" button to this would write
    # rows that change no behaviour. Before building it, decide whether
    # suppression is distinct from the triage rubric's existing log_only
    # class, or is just an operator-taught log_only.
    def add_suppression_pattern(
        self,
        service_name: str,
        trigger_pattern: str,
        reason: Optional[str] = None,
        investigation_id: Optional[int] = None,
        expires_hours: Optional[int] = None
    ) -> int:
        """Add a suppression pattern (from false positive triage)."""
        from datetime import timedelta
        with self.session_scope() as session:
            expires_at = None
            if expires_hours:
                expires_at = datetime.now(timezone.utc) + timedelta(hours=expires_hours)

            pattern = SuppressionPattern(
                service_name=service_name,
                trigger_pattern=trigger_pattern,
                reason=reason,
                created_from_investigation_id=investigation_id,
                expires_at=expires_at
            )
            session.add(pattern)
            session.flush()
            pattern_id = pattern.id
            _log("info", "Suppression pattern added",
                 pattern_id=pattern_id, service=service_name, pattern=trigger_pattern)
            return pattern_id

    def get_active_suppressions(self) -> List[Dict[str, Any]]:
        """Get all active suppression patterns (checking expiry)."""
        with self.session_scope() as session:
            now = datetime.now(timezone.utc)
            patterns = session.query(SuppressionPattern).filter(
                SuppressionPattern.active == True,
                (SuppressionPattern.expires_at.is_(None) | (SuppressionPattern.expires_at > now))
            ).all()

            return [
                {
                    "id": p.id,
                    "service_name": p.service_name,
                    "trigger_pattern": p.trigger_pattern,
                    "reason": p.reason,
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "expires_at": p.expires_at.isoformat() if p.expires_at else None
                }
                for p in patterns
            ]

    def should_suppress(self, service: str, trigger: str) -> bool:
        """Check if this service+trigger combo should be suppressed."""
        patterns = self.get_active_suppressions()
        for p in patterns:
            if p["service_name"] == service and p["trigger_pattern"].lower() in trigger.lower():
                _log("debug", "Alert suppressed", service=service, pattern=p["trigger_pattern"])
                return True
        return False

    def deactivate_suppression(self, pattern_id: int) -> bool:
        """Deactivate a suppression pattern."""
        with self.session_scope() as session:
            pattern = session.query(SuppressionPattern).filter_by(id=pattern_id).first()
            if pattern:
                pattern.active = False
                _log("info", "Suppression pattern deactivated", pattern_id=pattern_id)
                return True
            return False

    def get_service_investigations(self, service_name: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Get recent investigations for a specific service."""
        with self.session_scope() as session:
            # Search in trigger or findings for the service name
            investigations = session.query(Investigation).filter(
                (Investigation.trigger.ilike(f'%{service_name}%')) |
                (cast(Investigation.findings, SQLText).ilike(f'%{service_name}%'))
            ).order_by(Investigation.started_at.desc()).limit(limit).all()

            return [
                {
                    "id": inv.id,
                    "started_at": inv.started_at.isoformat() if inv.started_at else None,
                    "trigger": inv.trigger,
                    "outcome": inv.outcome,
                    "duration_seconds": inv.duration_seconds,
                    "triage_action": inv.triage_action
                }
                for inv in investigations
            ]

    def get_service_drift_events(self, service_name: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Get recent drift events for a specific service."""
        with self.session_scope() as session:
            events = session.query(DriftEvent).filter(
                (DriftEvent.description.ilike(f'%{service_name}%')) |
                (cast(DriftEvent.drift_details, SQLText).ilike(f'%{service_name}%'))
            ).order_by(DriftEvent.detected_at.desc()).limit(limit).all()

            return [
                {
                    "id": e.id,
                    "detected_at": e.detected_at.isoformat() if e.detected_at else None,
                    "drift_type": e.drift_type,
                    "description": e.description,
                    "investigated": e.investigated
                }
                for e in events
            ]

    # ========================= Config Changes (Phase 5) ==========================

    def propose_config_change(
        self,
        config_type: str,
        target_file: str,
        change_type: str,
        service: str,
        description: str,
        change_spec: Dict[str, Any],
        reason: str,
        proposed_diff: Optional[str] = None,
        investigation_id: Optional[int] = None
    ) -> int:
        """Create a new config change proposal. Returns the change ID."""
        import hashlib

        # Generate dedup key to prevent duplicate proposals
        dedup_content = (
            f"{config_type or ''}::"
            f"{target_file or ''}::"
            f"{change_type or ''}::"
            f"{service or ''}::"
            f"{json.dumps(change_spec, sort_keys=True)}"
        )
        dedup_key = hashlib.md5(dedup_content.encode()).hexdigest()

        with self.session_scope() as session:
            # Check for existing proposed change with same dedup_key
            existing = session.query(ConfigChange).filter(
                ConfigChange.dedup_key == dedup_key,
                ConfigChange.status == 'proposed'
            ).first()

            if existing:
                _log("info", "Config change already proposed (duplicate prevented)",
                     change_id=existing.id, dedup_key=dedup_key, service=service)
                return existing.id

            change = ConfigChange(
                config_type=config_type,
                target_file=target_file,
                change_type=change_type,
                service=service,
                description=description,
                change_spec=change_spec,
                reason=reason,
                proposed_diff=proposed_diff,
                status='proposed',
                investigation_id=investigation_id,
                dedup_key=dedup_key
            )
            session.add(change)
            session.flush()
            change_id = change.id
            _log("info", "Config change proposed", change_id=change_id, config_type=config_type, service=service, dedup_key=dedup_key)
            return change_id

    def get_config_change(self, change_id: int) -> Optional[Dict[str, Any]]:
        """Get a specific config change by ID."""
        with self.session_scope() as session:
            change = session.query(ConfigChange).filter(ConfigChange.id == change_id).first()
            if not change:
                return None
            return self._config_change_to_dict(change)

    def get_pending_config_changes(self) -> List[Dict[str, Any]]:
        """Get all pending (proposed) config changes."""
        with self.session_scope() as session:
            changes = session.query(ConfigChange).filter(
                ConfigChange.status == 'proposed'
            ).order_by(ConfigChange.created_at.desc()).all()
            return [self._config_change_to_dict(c) for c in changes]

    def get_all_config_changes(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Get all config changes (for history)."""
        with self.session_scope() as session:
            changes = session.query(ConfigChange).order_by(
                ConfigChange.created_at.desc()
            ).limit(limit).all()
            return [self._config_change_to_dict(c) for c in changes]

    def approve_config_change(self, change_id: int, approved_by: str = 'user') -> bool:
        """Approve a pending config change."""
        with self.session_scope() as session:
            change = session.query(ConfigChange).filter(ConfigChange.id == change_id).first()
            if not change or change.status != 'proposed':
                return False
            change.status = 'approved'
            change.applied_by = approved_by
            _log("info", "Config change approved", change_id=change_id, approved_by=approved_by)
            return True

    def reject_config_change(self, change_id: int, reason: Optional[str] = None) -> bool:
        """Reject a pending config change."""
        with self.session_scope() as session:
            change = session.query(ConfigChange).filter(ConfigChange.id == change_id).first()
            if not change or change.status != 'proposed':
                return False
            change.status = 'rejected'
            if reason:
                change.verification_result = {"rejection_reason": reason}
            _log("info", "Config change rejected", change_id=change_id)
            return True

    def mark_config_applied(
        self,
        change_id: int,
        backup_path: Optional[str] = None,
        original_content: Optional[str] = None,
        verification_result: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Mark a config change as applied."""
        with self.session_scope() as session:
            change = session.query(ConfigChange).filter(ConfigChange.id == change_id).first()
            if not change:
                return False
            change.status = 'applied'
            change.applied_at = datetime.now(timezone.utc)
            if backup_path:
                change.backup_path = backup_path
            if original_content:
                change.original_content = original_content
            if verification_result:
                change.verification_result = verification_result
            _log("info", "Config change applied", change_id=change_id, backup_path=backup_path)
            return True

    def mark_config_failed(self, change_id: int, error: str) -> bool:
        """Mark a config change as failed."""
        with self.session_scope() as session:
            change = session.query(ConfigChange).filter(ConfigChange.id == change_id).first()
            if not change:
                return False
            change.status = 'failed'
            change.verification_result = {"error": error}
            _log("error", "Config change failed", change_id=change_id, error=error)
            return True

    def rollback_config_change(self, change_id: int) -> Optional[str]:
        """Mark a config change as rolled back. Returns the original content for restoration."""
        with self.session_scope() as session:
            change = session.query(ConfigChange).filter(ConfigChange.id == change_id).first()
            if not change or change.status != 'applied':
                return None
            original = change.original_content
            change.status = 'rolled_back'
            _log("info", "Config change rolled back", change_id=change_id)
            return original

    def _config_change_to_dict(self, change: ConfigChange) -> Dict[str, Any]:
        """Convert ConfigChange model to dictionary."""
        return {
            "id": change.id,
            "created_at": change.created_at.isoformat() if change.created_at else None,
            "config_type": change.config_type,
            "target_file": change.target_file,
            "change_type": change.change_type,
            "service": change.service,
            "description": change.description,
            "change_spec": change.change_spec,
            "reason": change.reason,
            "proposed_diff": change.proposed_diff,
            "status": change.status,
            "applied_at": change.applied_at.isoformat() if change.applied_at else None,
            "applied_by": change.applied_by,
            "verification_result": change.verification_result,
            "backup_path": change.backup_path,
            "investigation_id": change.investigation_id
        }

    # ========================= Notification Methods =============================

    def get_notification_channels(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        """Get all notification channels."""
        with self.session_scope() as session:
            query = session.query(NotificationChannel)
            if enabled_only:
                query = query.filter(NotificationChannel.enabled == True)
            channels = query.order_by(NotificationChannel.channel_type).all()
            return [self._channel_to_dict(c) for c in channels]

    def get_notification_channel(self, channel_id: int) -> Optional[Dict[str, Any]]:
        """Get a specific notification channel by ID."""
        with self.session_scope() as session:
            channel = session.query(NotificationChannel).filter(NotificationChannel.id == channel_id).first()
            return self._channel_to_dict(channel) if channel else None

    def create_notification_channel(
        self,
        channel_type: str,
        name: str,
        config: Dict[str, Any],
        severity_filter: str = 'warning',
        enabled: bool = True
    ) -> int:
        """Create a new notification channel."""
        with self.session_scope() as session:
            channel = NotificationChannel(
                channel_type=channel_type,
                name=name,
                config=config,
                severity_filter=severity_filter,
                enabled=enabled
            )
            session.add(channel)
            session.flush()
            channel_id = channel.id
            _log("info", "Notification channel created", channel_id=channel_id, channel_type=channel_type, name=name)
            return channel_id

    def update_notification_channel(
        self,
        channel_id: int,
        name: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        severity_filter: Optional[str] = None,
        enabled: Optional[bool] = None
    ) -> bool:
        """Update a notification channel."""
        with self.session_scope() as session:
            channel = session.query(NotificationChannel).filter(NotificationChannel.id == channel_id).first()
            if not channel:
                return False
            if name is not None:
                channel.name = name
            if config is not None:
                channel.config = config
            if severity_filter is not None:
                channel.severity_filter = severity_filter
            if enabled is not None:
                channel.enabled = enabled
            _log("info", "Notification channel updated", channel_id=channel_id)
            return True

    def delete_notification_channel(self, channel_id: int) -> bool:
        """Delete a notification channel."""
        with self.session_scope() as session:
            channel = session.query(NotificationChannel).filter(NotificationChannel.id == channel_id).first()
            if not channel:
                return False
            session.delete(channel)
            _log("info", "Notification channel deleted", channel_id=channel_id)
            return True

    def record_notification_result(
        self,
        channel_id: int,
        success: bool,
        error_message: Optional[str] = None
    ) -> None:
        """Update channel with last notification result."""
        with self.session_scope() as session:
            channel = session.query(NotificationChannel).filter(NotificationChannel.id == channel_id).first()
            if channel:
                now = datetime.now(timezone.utc)
                if success:
                    channel.last_success_at = now
                    channel.failure_count = 0
                else:
                    channel.last_failure_at = now
                    channel.failure_count = (channel.failure_count or 0) + 1

    def record_notification_history(
        self,
        channel_id: int,
        channel_type: str,
        severity: str,
        title: str,
        message: str,
        success: bool,
        context: Optional[Dict[str, Any]] = None,
        error_message: Optional[str] = None
    ) -> int:
        """Record a notification in history."""
        with self.session_scope() as session:
            history = NotificationHistory(
                channel_id=channel_id,
                channel_type=channel_type,
                severity=severity,
                title=title,
                message=message,
                context=context,
                success=success,
                error_message=error_message
            )
            session.add(history)
            session.flush()
            return history.id

    def get_notification_history(self, limit: int = 50, channel_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get recent notification history."""
        with self.session_scope() as session:
            query = session.query(NotificationHistory)
            if channel_id:
                query = query.filter(NotificationHistory.channel_id == channel_id)
            history = query.order_by(NotificationHistory.sent_at.desc()).limit(limit).all()
            return [{
                "id": h.id,
                "sent_at": h.sent_at.isoformat() if h.sent_at else None,
                "channel_id": h.channel_id,
                "channel_type": h.channel_type,
                "severity": h.severity,
                "title": h.title,
                "message": h.message,
                "context": h.context,
                "success": h.success,
                "error_message": h.error_message
            } for h in history]

    def _channel_to_dict(self, channel: NotificationChannel) -> Dict[str, Any]:
        """Convert NotificationChannel model to dictionary."""
        return {
            "id": channel.id,
            "created_at": channel.created_at.isoformat() if channel.created_at else None,
            "updated_at": channel.updated_at.isoformat() if channel.updated_at else None,
            "channel_type": channel.channel_type,
            "name": channel.name,
            "enabled": channel.enabled,
            "config": channel.config,
            "severity_filter": channel.severity_filter,
            "last_success_at": channel.last_success_at.isoformat() if channel.last_success_at else None,
            "last_failure_at": channel.last_failure_at.isoformat() if channel.last_failure_at else None,
            "failure_count": channel.failure_count
        }

    # ============================= Correlation Analysis (Phase 6) =================

    def record_metric_snapshot(
        self,
        metrics: Dict[str, Any],
        snapshot_type: str = 'health_check',
        investigation_id: Optional[int] = None
    ) -> int:
        """Record a metric snapshot for correlation analysis."""
        with self.session_scope() as session:
            snapshot = MetricSnapshot(
                host_id=self.host_id,
                investigation_id=investigation_id,
                snapshot_type=snapshot_type,
                metrics=metrics
            )
            session.add(snapshot)
            session.flush()
            return snapshot.id

    def get_metric_snapshots(
        self,
        hours: int = 24,
        snapshot_type: Optional[str] = None,
        investigation_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Get metric snapshots for a time window."""
        from datetime import timedelta
        with self.session_scope() as session:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
            query = session.query(MetricSnapshot).filter(
                MetricSnapshot.captured_at >= cutoff
            )
            if snapshot_type:
                query = query.filter(MetricSnapshot.snapshot_type == snapshot_type)
            if investigation_id:
                query = query.filter(MetricSnapshot.investigation_id == investigation_id)

            snapshots = query.order_by(MetricSnapshot.captured_at.desc()).all()
            return [{
                "id": s.id,
                "captured_at": s.captured_at.isoformat() if s.captured_at else None,
                "host_id": s.host_id,
                "investigation_id": s.investigation_id,
                "snapshot_type": s.snapshot_type,
                "metrics": s.metrics
            } for s in snapshots]

    def find_correlated_events(
        self,
        window_seconds: int = 300,
        hours: int = 24
    ) -> List[Dict[str, Any]]:
        """Pair investigations with drift events inside the window.

        Two investigations that merely started near each other are not a
        correlation (CFOP-149); that pairing used to be written down here.
        """
        from datetime import timedelta
        with self.session_scope() as session:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

            # Get investigations and drift events in the time range
            investigations = session.query(Investigation).filter(
                Investigation.started_at >= cutoff
            ).all()

            drift_events = session.query(DriftEvent).filter(
                DriftEvent.detected_at >= cutoff
            ).all()

            return correlate_events(investigations, drift_events, window_seconds)

    @staticmethod
    def _normalize_service_name(name: str) -> str:
        """Strip k8s pod hash suffixes to get the base service/deployment name.

        Method form of the module-level ``normalize_service_name``, kept
        because callers reach it off a KnowledgeBase instance.
        """
        return normalize_service_name(name)

    def get_dismissed_finding_keys(self, days: int = 30) -> set:
        """Finding ids + summaries the operator marked acknowledged/false_positive.

        Lets the sweep stop re-posting findings a human has already dismissed
        (they'd otherwise recur every cycle). Matched on both the stable id and
        the summary text, since the id isn't assigned until the report is stored.
        """
        from datetime import timedelta
        keys: set = set()
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        with self.session_scope() as session:
            reports = session.query(SweepReport).filter(SweepReport.swept_at >= cutoff).all()
            for report in reports:
                for f in (report.findings or []):
                    if not isinstance(f, dict):
                        continue
                    if f.get('status') in ('acknowledged', 'false_positive'):
                        if f.get('id'):
                            keys.add(str(f['id']))
                        if f.get('finding'):
                            keys.add(str(f['finding']).strip())
                            # Tier-3: count-insensitive signature so future
                            # variants (different restart counts, etc.) match too.
                            keys.add('sig::' + normalize_finding_signature(f['finding']))
        return keys

    def find_service_failure_patterns(self, days: int = 30) -> List[Dict[str, Any]]:
        """Find patterns of which services fail together or in sequence."""
        from datetime import timedelta

        with self.session_scope() as session:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            drift_events = session.query(DriftEvent).filter(
                DriftEvent.detected_at >= cutoff,
                DriftEvent.drift_type.in_(['container_stopped', 'state_change', 'service_unhealthy', 'container_change'])
            ).order_by(DriftEvent.detected_at).all()
            return service_failure_patterns(drift_events)

    def sync_service_correlations(self, patterns: List[Dict[str, Any]]) -> Dict[str, int]:
        """Make ``service_correlations`` hold what the failure window holds (CFOP-568).

        ``patterns`` is ``find_service_failure_patterns`` output, already
        filtered by the caller. A pair's count and average delta are set from
        the window, not added to: the sweep reads the same 30 days every
        cycle, so incrementing counted sweeps -- "246 occurrences" of a pair
        seen a handful of times. A pair the window no longer supports is
        deleted, which also clears CronJob pairs and the rollout pairs
        recorded before ``drift_failed_services``.
        """
        wanted: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for p in patterns or []:
            a, b = p.get('service_a'), p.get('service_b')
            if a and b:
                wanted[tuple(sorted((a, b)))] = p
        now = datetime.now(timezone.utc)
        counts = {'updated': 0, 'added': 0, 'deleted': 0}
        with self.session_scope() as session:
            for row in session.query(ServiceCorrelation).all():
                # pop: a second row for the same pair (other type or order) goes.
                p = wanted.pop(tuple(sorted((row.service_a, row.service_b))), None)
                if p is None:
                    session.delete(row)
                    counts['deleted'] += 1
                    continue
                row.correlation_type = p.get('correlation_type') or 'co_failure'
                row.occurrence_count = int(p.get('co_failure_count') or 0)
                row.avg_time_delta_seconds = p.get('avg_time_delta_seconds')
                row.correlation_details = {**(row.correlation_details or {}),
                                           'co_failure_count': row.occurrence_count}
                row.last_seen = now
                counts['updated'] += 1
            for (a, b), p in wanted.items():
                count = int(p.get('co_failure_count') or 0)
                session.add(ServiceCorrelation(
                    service_a=a,
                    service_b=b,
                    correlation_type=p.get('correlation_type') or 'co_failure',
                    occurrence_count=count,
                    avg_time_delta_seconds=p.get('avg_time_delta_seconds'),
                    correlation_details={'co_failure_count': count},
                ))
                counts['added'] += 1
        return counts

    def correlation_learning_subjects(self) -> set:
        """Subjects of every correlation learning stored, deprecated ones too (CFOP-568).

        The correlation pass skips an insight whose subject is here. Deprecated
        rows count on purpose: an operator who retired a subject has judged
        it, and the pass would otherwise write it straight back next sweep.
        """
        with self.session_scope() as session:
            rows = session.query(InvestigationLearning.services).filter(
                _jsonb_has_any(InvestigationLearning.tags, ['correlation'])
            ).all()
        subjects = set()
        for (services,) in rows:
            subject = correlation_insight_subject({'services': services})
            if subject:
                subjects.add(subject)
        return subjects

    def record_event_correlation(
        self,
        event_a_type: str,
        event_a_id: int,
        event_b_type: str,
        event_b_id: int,
        time_delta_seconds: float,
        correlation_window: int = 300,
        correlation_strength: Optional[float] = None,
        root_cause_candidate: Optional[str] = None,
        analysis_notes: Optional[str] = None
    ) -> Optional[int]:
        """Persist an event correlation to the database."""
        with self.session_scope() as session:
            # Avoid duplicate: same event pair already recorded
            existing = session.query(EventCorrelation).filter(
                EventCorrelation.event_a_type == event_a_type,
                EventCorrelation.event_a_id == event_a_id,
                EventCorrelation.event_b_type == event_b_type,
                EventCorrelation.event_b_id == event_b_id
            ).first()
            if existing:
                return existing.id

            # Compute strength from time delta if not provided
            if correlation_strength is None:
                # Closer in time = stronger correlation (linear decay within window)
                correlation_strength = max(0.0, 1.0 - (abs(time_delta_seconds) / correlation_window))

            ec = EventCorrelation(
                correlation_window_seconds=correlation_window,
                event_a_type=event_a_type,
                event_a_id=event_a_id,
                event_b_type=event_b_type,
                event_b_id=event_b_id,
                time_delta_seconds=time_delta_seconds,
                correlation_strength=round(correlation_strength, 3),
                root_cause_candidate=root_cause_candidate or 'unknown',
                analysis_notes=analysis_notes
            )
            session.add(ec)
            session.flush()
            return ec.id

    def get_service_correlations(self, min_count: int = 2) -> List[Dict[str, Any]]:
        """Get all learned service correlations above a threshold."""
        with self.session_scope() as session:
            correlations = session.query(ServiceCorrelation).filter(
                ServiceCorrelation.occurrence_count >= min_count
            ).order_by(ServiceCorrelation.occurrence_count.desc()).all()

            return [{
                "id": c.id,
                "first_seen": c.first_seen.isoformat() if c.first_seen else None,
                "last_seen": c.last_seen.isoformat() if c.last_seen else None,
                "service_a": c.service_a,
                "service_b": c.service_b,
                "correlation_type": c.correlation_type,
                "occurrence_count": c.occurrence_count,
                "avg_time_delta_seconds": c.avg_time_delta_seconds,
                "correlation_details": c.correlation_details
            } for c in correlations]

    def analyze_investigation_metrics(self, investigation_id: int) -> Dict[str, Any]:
        """Analyze metrics before and after an investigation to find anomalies."""
        with self.session_scope() as session:
            # Get the investigation
            inv = session.query(Investigation).filter_by(id=investigation_id).first()
            if not inv:
                return {"error": "Investigation not found"}

            # Get metric snapshots around this investigation
            from datetime import timedelta
            window_before = inv.started_at - timedelta(minutes=30)
            window_after = (inv.completed_at or inv.started_at) + timedelta(minutes=30)

            snapshots = session.query(MetricSnapshot).filter(
                MetricSnapshot.captured_at >= window_before,
                MetricSnapshot.captured_at <= window_after
            ).order_by(MetricSnapshot.captured_at).all()

            if not snapshots:
                return {
                    "investigation_id": investigation_id,
                    "trigger": inv.trigger,
                    "outcome": inv.outcome,
                    "snapshots_found": 0,
                    "analysis": "No metric snapshots available for correlation"
                }

            # Analyze metric changes
            before_inv = [s for s in snapshots if s.captured_at < inv.started_at]
            after_inv = [s for s in snapshots if s.captured_at > (inv.completed_at or inv.started_at)]

            analysis = {
                "investigation_id": investigation_id,
                "trigger": inv.trigger,
                "outcome": inv.outcome,
                "started_at": inv.started_at.isoformat(),
                "completed_at": inv.completed_at.isoformat() if inv.completed_at else None,
                "snapshots_found": len(snapshots),
                "before_count": len(before_inv),
                "after_count": len(after_inv),
                "metric_changes": []
            }

            # Compare metrics if we have before and after snapshots
            if before_inv and after_inv:
                before_metrics = before_inv[-1].metrics  # Latest before
                after_metrics = after_inv[0].metrics  # First after

                for key in set(before_metrics.keys()) | set(after_metrics.keys()):
                    before_val = before_metrics.get(key)
                    after_val = after_metrics.get(key)

                    if isinstance(before_val, (int, float)) and isinstance(after_val, (int, float)):
                        change = after_val - before_val
                        pct_change = (change / before_val * 100) if before_val != 0 else 0

                        if abs(pct_change) > 10:  # Significant change threshold
                            analysis["metric_changes"].append({
                                "metric": key,
                                "before": before_val,
                                "after": after_val,
                                "change": change,
                                "pct_change": round(pct_change, 1)
                            })

            return analysis

    def get_correlation_summary(self, hours: int = 24) -> Dict[str, Any]:
        """Get a summary of correlations found in the given time window."""
        correlated_events = self.find_correlated_events(window_seconds=300, hours=hours)
        service_patterns = self.find_service_failure_patterns(days=7)
        service_correlations = self.get_service_correlations(min_count=2)

        return {
            "time_window_hours": hours,
            "correlated_events": {
                "total": len(correlated_events),
                "likely_related": len([c for c in correlated_events if c.get("likely_related")]),
                "events": correlated_events[:20]  # Top 20
            },
            "service_failure_patterns": {
                "total": len(service_patterns),
                "patterns": service_patterns[:10]  # Top 10
            },
            "learned_correlations": {
                "total": len(service_correlations),
                "correlations": service_correlations[:10]  # Top 10
            }
        }


def _jsonb_has_any(column, values):
    """``column ?| values`` — does the JSONB array hold any of ``values``?

    The right-hand side of ``?|`` is ``text[]``, not ``jsonb``. Bound bare,
    a Python list takes the column's JSONB type and PostgreSQL rejects the
    whole statement (``operator does not exist: jsonb ?| jsonb``); every
    ``find_learnings(tags=...)`` call failed that way, and each failure was
    taken for an outage (CFOP-430). The explicit cast binds it as ``text[]``.
    """
    return column.op('?|')(cast(list(values), ARRAY(SQLText)))


def _replayed_completed_at(data: Dict[str, Any], event_timestamp: Optional[str]) -> Optional[datetime]:
    """The completed_at a replayed ``update_investigation`` should carry.

    The buffered payload carries the stamp the caller passed, as ISO 8601
    (CFOP-433). An event buffered before that key existed, or one whose
    caller passed None, falls back to the moment the event was buffered
    when the outcome is terminal: an investigation's final update is
    buffered as it finishes, so the event timestamp is the completion time
    to within milliseconds, and it beats a row that reads as never
    finished. An update that carries no outcome, or ``in_progress``, is not
    a completion and gets no stamp.
    """
    raw = data.get('completed_at')
    if raw:
        try:
            return datetime.fromisoformat(str(raw))
        except ValueError:
            _log("warn", "Buffered completed_at is not ISO 8601; using the event time",
                 value=str(raw)[:64])
    outcome = data.get('outcome')
    if not outcome or normalize_outcome(str(outcome)) == 'in_progress':
        return None
    if not event_timestamp:
        return None
    try:
        return datetime.fromisoformat(str(event_timestamp))
    except ValueError:
        return None


def _is_query_rejection(exc: BaseException) -> bool:
    """True when the database answered and said no; False when it could not be reached.

    ``ResilientKnowledgeBase`` falls back to the local outbox on failure,
    which is right for a connection that dropped and wrong for a statement
    the server rejected: a bad query fails again on replay, and marking
    the connection unhealthy sends every write of the next ten seconds
    into the outbox for no reason. A driver-level error that did not
    invalidate the connection (ProgrammingError, DataError, IntegrityError,
    ...) is a rejection. OperationalError, InterfaceError, an invalidated
    connection, and anything that is not a database error at all stay
    "outage": when in doubt, buffer.
    """
    if isinstance(exc, (OperationalError, InterfaceError)):
        return False
    if isinstance(exc, DBAPIError):
        return not exc.connection_invalidated
    return False


# ============================= Resilient Knowledge Base =======================

class ResilientKnowledgeBase:
    """
    Wrapper around KnowledgeBase that provides offline resilience.

    Behavior:
    - When PostgreSQL is healthy: Direct writes, no buffering
    - When PostgreSQL is down: Buffer events locally to JSON Lines files
    - Background thread syncs buffered events when connection restored

    Usage:
        # Use exactly like KnowledgeBase
        kb = ResilientKnowledgeBase()
        kb.initialize_schema()
        inv_id = kb.start_investigation("trigger")  # Works even when DB is down
    """

    def __init__(self, db_url: Optional[str] = None, host_id: Optional[str] = None):
        """Initialize resilient knowledge base with offline buffering."""
        # Initialize underlying KnowledgeBase
        self._kb = KnowledgeBase(db_url=db_url, host_id=host_id)
        self.host_id = self._kb.host_id

        # Health monitoring
        check_interval = int(os.getenv("SENTINEL_HEALTH_CHECK_INTERVAL", "10"))
        failure_threshold = int(os.getenv("SENTINEL_HEALTH_CHECK_FAILURES", "2"))
        self._health_monitor = ConnectionHealthMonitor(
            self._kb.engine,
            check_interval=check_interval,
            failure_threshold=failure_threshold
        )

        # Local buffer (import here to avoid circular dependency)
        from local_buffer import LocalEventBuffer
        buffer_dir = os.getenv("SENTINEL_BUFFER_DIR", "/data/buffer")
        self._buffer = LocalEventBuffer(
            host_id=self.host_id,
            buffer_dir=buffer_dir,
            max_file_size_mb=int(os.getenv("SENTINEL_BUFFER_FILE_SIZE_MB", "10")),
            max_total_size_mb=int(os.getenv("SENTINEL_BUFFER_TOTAL_SIZE_MB", "100"))
        )

        # Schema init state — schema creation is deferred and retried by the
        # sync loop if the database is unreachable at startup.
        self._schema_initialized = False
        self._schema_lock = threading.Lock()

        # Sync thread
        self._sync_thread = None
        self._stop_sync = threading.Event()
        self._start_sync_thread()

        # Track local investigation IDs (negative to avoid conflicts with DB IDs)
        self._local_inv_id_counter = -1
        self._local_id_lock = threading.Lock()
        self._local_to_db_id_map: Dict[int, int] = {}  # Maps local IDs to DB IDs after sync

        _log("info", "Resilient knowledge base initialized",
             host_id=self.host_id,
             buffer_dir=buffer_dir)

    def _start_sync_thread(self):
        """Start background sync thread."""
        self._sync_thread = threading.Thread(
            target=self._sync_loop,
            daemon=True,
            name="buffer-sync"
        )
        self._sync_thread.start()

    def initialize_schema(self):
        """Create the database schema, resiliently.

        If PostgreSQL is unreachable at startup this does NOT raise — it logs a
        warning and returns False. The agent then runs degraded (writes buffer
        to the local JSONL outbox) and the background sync loop retries schema
        creation once the database is healthy again. A transient DB outage must
        never crash agent startup — that is the whole point of this wrapper.

        A *soft* failure is handled differently from an unreachable database.
        When the schema is created but a DDL step could not be completed (the
        investigations.outcome CHECK could not be widened), the connection is
        fine and everything else writes normally, so the database is NOT marked
        unhealthy — degrading to the local outbox would be a larger outage than
        the defect. Instead the initialized flag simply stays false, which is
        enough for _sync_loop to retry the idempotent DDL on its next tick.
        """
        with self._schema_lock:
            if self._schema_initialized:
                return True
            try:
                # Only an explicit False is a failure signal; a None return
                # (older/stubbed KnowledgeBase) still counts as initialized.
                self._schema_initialized = self._kb.initialize_schema() is not False
                if not self._schema_initialized:
                    _log("warning",
                         "Schema init incomplete — database reachable but a DDL step "
                         "could not be ensured; will retry on the next sync tick")
                return self._schema_initialized
            except Exception as e:
                self._health_monitor.mark_unhealthy()
                _log("warning",
                     "Schema init deferred — database unreachable at startup; "
                     "running degraded (events buffer locally), will retry when DB recovers",
                     error=str(e))
                return False

    def _sync_loop(self):
        """Background loop that syncs buffered events when connection restored."""
        sync_interval = int(os.getenv("SENTINEL_SYNC_INTERVAL_SECONDS", "30"))

        while not self._stop_sync.is_set():
            try:
                # Retry schema creation if it was deferred (DB down at startup).
                self._sync_tick()
            except Exception as e:
                _log("error", "Sync loop error", error=str(e))

            self._stop_sync.wait(timeout=sync_interval)

    def _sync_tick(self):
        """One pass of the sync loop: finish schema init, then replay.

        Replay waits for the schema. _sync_buffered_events skips an event that
        fails and marks it synced, so replaying a buffered start into a table
        still missing investigations.alert_id would drop it for good; held
        back, it replays once the retry succeeds (CFOP-216).
        """
        # Retry schema creation if it was deferred (DB down at startup).
        if not self._schema_initialized and self._health_monitor.is_healthy():
            if self.initialize_schema():
                _log("info", "Schema init completed after database recovered")
        if not (self._health_monitor.is_healthy() and self._buffer.has_pending_events()):
            return
        if self._schema_initialized:
            self._sync_buffered_events()
            return
        # Held, not dropped — but a schema step that keeps failing would hold
        # replay indefinitely, so say so, at most every 10 minutes.
        now = time.monotonic()
        # Read from __dict__: __getattr__ delegates unknown names to the wrapped
        # KnowledgeBase, so getattr() with a default would ask the wrong object.
        if now - self.__dict__.get('_replay_held_logged_at', float('-inf')) >= 600:
            self._replay_held_logged_at = now
            _log("warning", "Buffered events held: schema init is incomplete, so replay "
                            "waits rather than risk dropping them; see the schema warnings above")

    def _sync_buffered_events(self):
        """Replay buffered events to PostgreSQL."""
        events = self._buffer.get_pending_events()
        if not events:
            return

        _log("info", "Syncing buffered events", count=len(events))

        synced_up_to = 0
        consecutive_failures = 0
        for event in events:
            try:
                self._replay_event(event)
                synced_up_to = event.sequence
                consecutive_failures = 0
            except Exception as e:
                consecutive_failures += 1
                _log("warning", "Failed to replay event, skipping",
                     event_type=event.event_type,
                     sequence=event.sequence,
                     error=str(e))
                # Still advance past this event so we don't retry it forever
                synced_up_to = event.sequence
                # Only mark unhealthy if multiple consecutive failures (actual DB outage)
                if consecutive_failures >= 3:
                    _log("error", "Multiple consecutive replay failures, marking unhealthy")
                    self._health_monitor.mark_unhealthy()
                    break

        if synced_up_to > 0:
            self._buffer.mark_synced(synced_up_to)
            _log("info", "Synced buffered events", synced_up_to=synced_up_to)

    def _replay_event(self, event):
        """Replay a single buffered event to the database."""
        from local_buffer import BufferedEvent
        data = event.data

        if event.event_type == 'start_investigation':
            db_id = self._kb.start_investigation(data['trigger'], alert_id=data.get('alert_id'))
            # Map local ID to DB ID for future reference
            if 'local_id' in data:
                self._local_to_db_id_map[data['local_id']] = db_id

        elif event.event_type == 'investigation_event':
            # Resolve investigation ID (may be local or already synced)
            inv_id = self._resolve_investigation_id(data['investigation_id'])
            if inv_id and inv_id > 0:  # Only replay if we have a valid DB ID
                self._kb.record_investigation_event(
                    investigation_id=inv_id,
                    event_type=data['event_type'],
                    tool_name=data.get('tool_name'),
                    tool_input=data.get('tool_input'),
                    tool_output=data.get('tool_output'),
                    duration_ms=data.get('duration_ms'),
                    success=data.get('success', True),
                    reasoning_text=data.get('reasoning_text'),
                    action_type=data.get('action_type'),
                    action_target=data.get('action_target'),
                    error_message=data.get('error_message')
                )

        elif event.event_type == 'update_investigation':
            inv_id = self._resolve_investigation_id(data['investigation_id'])
            if inv_id and inv_id > 0:
                self._kb.update_investigation(
                    investigation_id=inv_id,
                    completed_at=_replayed_completed_at(data, event.timestamp),
                    findings=data.get('findings'),
                    outcome=data.get('outcome'),
                    duration_seconds=data.get('duration_seconds'),
                    tool_calls_count=data.get('tool_calls_count')
                )

        elif event.event_type == 'record_drift':
            self._kb.record_drift_event(
                drift_type=data['drift_type'],
                description=data['description'],
                drift_details=data['drift_details']
            )

        elif event.event_type == 'update_baseline':
            self._kb.update_baseline(
                service_name=data['service_name'],
                expected_state=data['expected_state'],
                baseline_metrics=data.get('baseline_metrics', {})
            )

    def _resolve_investigation_id(self, id_value: int) -> Optional[int]:
        """Resolve investigation ID (local negative IDs map to DB IDs)."""
        if id_value >= 0:
            return id_value
        # Negative ID = local ID, look up mapping
        return self._local_to_db_id_map.get(id_value)

    def resolve_investigation_id(self, id_value: int) -> Optional[int]:
        """The database id behind an investigation id this process handed out.

        A positive id is itself. A negative one is the local placeholder
        ``start_investigation`` returns while the database is deemed
        unreachable (CFOP-216); it maps to the real row once the buffered
        start has been replayed, and is None until then. Callers that
        publish an id beyond this process (the remediation queue, CFOP-431)
        go through here rather than storing the placeholder.
        """
        return self._resolve_investigation_id(id_value)

    def _get_local_id(self) -> int:
        """Get a unique local investigation ID (negative to avoid conflicts)."""
        with self._local_id_lock:
            self._local_inv_id_counter -= 1
            return self._local_inv_id_counter

    def _db_failed(self, op: str, exc: BaseException) -> None:
        """A wrapped KnowledgeBase call raised: decide whether that means the database is down.

        Only an unreachable database marks the connection unhealthy (which
        routes the next ten seconds of writes to the local outbox). A
        statement the server rejected is a bug in the statement: it is
        logged as such and the connection's health is left alone — see
        _is_query_rejection and CFOP-430.
        """
        if _is_query_rejection(exc):
            _log("error", "Database rejected a statement (query bug, not an outage)",
                 op=op, error=str(exc)[:500])
            return
        self._health_monitor.mark_unhealthy()


    # ====================== Public API - Resilient Methods ======================

    def is_online(self) -> bool:
        """Check if database is reachable."""
        return self._health_monitor.is_healthy()

    def get_buffer_status(self) -> Dict[str, Any]:
        """Get status of local buffer and connection health."""
        return {
            "online": self.is_online(),
            "pending_events": self._buffer.pending_count(),
            "has_pending": self._buffer.has_pending_events(),
            "health": self._health_monitor.get_status()
        }

    def start_investigation(self, trigger: str, alert_id: Optional[str] = None) -> int:
        """Start investigation - buffers if offline.

        Offline, the id returned is a negative local placeholder that matches
        no row. Callers that publish the id beyond this process must check it
        is positive (CFOP-216).
        """
        if self._health_monitor.is_healthy():
            try:
                return self._kb.start_investigation(trigger, alert_id=alert_id)
            except Exception as e:
                self._db_failed("start_investigation", e)
                _log("warn", "start_investigation failed, buffering", error=str(e))

        # Offline - buffer and return local ID
        local_id = self._get_local_id()
        self._buffer.buffer_event('start_investigation', {
            'trigger': trigger,
            'alert_id': alert_id,
            'local_id': local_id
        })
        return local_id

    def record_investigation_event(
        self,
        investigation_id: int,
        event_type: str,
        tool_name: Optional[str] = None,
        tool_input: Optional[Dict[str, Any]] = None,
        tool_output: Optional[Any] = None,
        duration_ms: Optional[int] = None,
        success: bool = True,
        reasoning_text: Optional[str] = None,
        action_type: Optional[str] = None,
        action_target: Optional[str] = None,
        error_message: Optional[str] = None
    ) -> int:
        """Record investigation event - buffers if offline."""
        if self._health_monitor.is_healthy() and investigation_id > 0:
            try:
                return self._kb.record_investigation_event(
                    investigation_id=investigation_id,
                    event_type=event_type,
                    tool_name=tool_name,
                    tool_input=tool_input,
                    tool_output=tool_output,
                    duration_ms=duration_ms,
                    success=success,
                    reasoning_text=reasoning_text,
                    action_type=action_type,
                    action_target=action_target,
                    error_message=error_message
                )
            except Exception as e:
                self._db_failed("record_investigation_event", e)
                _log("warn", "record_investigation_event failed, buffering", error=str(e))

        # Offline or local investigation - buffer
        self._buffer.buffer_event('investigation_event', {
            'investigation_id': investigation_id,
            'event_type': event_type,
            'tool_name': tool_name,
            'tool_input': tool_input,
            'tool_output': tool_output,
            'duration_ms': duration_ms,
            'success': success,
            'reasoning_text': reasoning_text,
            'action_type': action_type,
            'action_target': action_target,
            'error_message': error_message
        })
        return -1  # Placeholder ID

    def update_investigation(
        self,
        investigation_id: int,
        completed_at: Optional[datetime] = None,
        findings: Optional[Dict[str, Any]] = None,
        outcome: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        tool_calls_count: Optional[int] = None
    ) -> bool:
        """Update investigation - buffers if offline."""
        if self._health_monitor.is_healthy() and investigation_id > 0:
            try:
                return self._kb.update_investigation(
                    investigation_id=investigation_id,
                    completed_at=completed_at,
                    findings=findings,
                    outcome=outcome,
                    duration_seconds=duration_seconds,
                    tool_calls_count=tool_calls_count
                )
            except Exception as e:
                self._db_failed("update_investigation", e)
                _log("warn", "update_investigation failed, buffering", error=str(e))

        # Offline or local investigation - buffer
        self._buffer.buffer_event('update_investigation', {
            'investigation_id': investigation_id,
            # ISO 8601 so the outbox line stays JSON; _replayed_completed_at
            # parses it back. Left out, a replayed investigation kept
            # completed_at NULL for good (CFOP-433).
            'completed_at': completed_at.isoformat() if completed_at else None,
            'findings': findings,
            'outcome': outcome,
            'duration_seconds': duration_seconds,
            'tool_calls_count': tool_calls_count
        })
        return True

    def record_drift_event(self, drift_type: str, description: str, drift_details: Dict[str, Any]) -> int:
        """Record drift event - buffers if offline."""
        if self._health_monitor.is_healthy():
            try:
                return self._kb.record_drift_event(drift_type, description, drift_details)
            except Exception as e:
                self._db_failed("record_drift_event", e)
                _log("warn", "record_drift_event failed, buffering", error=str(e))

        # Offline - buffer
        self._buffer.buffer_event('record_drift', {
            'drift_type': drift_type,
            'description': description,
            'drift_details': drift_details
        })
        return -1  # Placeholder ID

    def update_baseline(self, service_name: str, expected_state: str, baseline_metrics: Dict[str, Any]) -> int:
        """Update baseline - buffers if offline."""
        if self._health_monitor.is_healthy():
            try:
                return self._kb.update_baseline(service_name, expected_state, baseline_metrics)
            except Exception as e:
                self._db_failed("update_baseline", e)
                _log("warn", "update_baseline failed, buffering", error=str(e))

        # Offline - buffer
        self._buffer.buffer_event('update_baseline', {
            'service_name': service_name,
            'expected_state': expected_state,
            'baseline_metrics': baseline_metrics
        })
        return -1  # Placeholder ID

    # ====================== Read Operations - Graceful Degradation ==============

    def get_setting(self, key: str, default: Optional[str] = None,
                    *, strict: bool = False) -> Optional[str]:
        """Get a setting.

        By default this degrades to ``default`` when the database is
        unreachable, matching the rest of the read path. Callers that must
        not treat a blip as "unset" (the node-action allowlist is the
        specimen: ``''`` is the whole ceiling) pass ``strict=True`` and get
        the same raise ``set_setting`` already does when offline.
        """
        if self._health_monitor.is_healthy():
            try:
                return self._kb.get_setting(key, default)
            except Exception as e:
                self._db_failed("get_setting", e)
                if strict:
                    raise
        elif strict:
            raise ConnectionError("Database is offline")
        return default

    def set_setting(self, key: str, value: str) -> None:
        """Set setting - raises if offline so callers can report failure."""
        if not self._health_monitor.is_healthy():
            raise ConnectionError("Database is offline")
        try:
            self._kb.set_setting(key, value)
        except Exception as e:
            self._db_failed("set_setting", e)
            raise

    def get_next_queued_investigation(self) -> Optional[Dict[str, Any]]:
        """Get next queued investigation - returns None if offline."""
        if self._health_monitor.is_healthy():
            try:
                return self._kb.get_next_queued_investigation()
            except Exception as e:
                self._db_failed("get_next_queued_investigation", e)
        return None  # Can't process queue when offline

    def get_baseline(self, service_name: Optional[str] = None) -> Dict[str, Any]:
        """Get baseline - returns empty dict if offline."""
        if self._health_monitor.is_healthy():
            try:
                return self._kb.get_baseline(service_name)
            except Exception as e:
                self._db_failed("get_baseline", e)
        return {}

    def get_stats(self) -> Dict[str, Any]:
        """Get stats - includes buffer status."""
        stats = {"enabled": True, "db_type": "postgresql", "online": self.is_online()}
        if self._health_monitor.is_healthy():
            try:
                db_stats = self._kb.get_stats()
                stats.update(db_stats)
            except Exception as e:
                self._db_failed("get_stats", e)
        stats["buffer_pending"] = self._buffer.pending_count()
        return stats

    def find_learnings(self, **kwargs):
        """Find learnings - returns empty list if offline."""
        if self._health_monitor.is_healthy():
            try:
                return self._kb.find_learnings(**kwargs)
            except Exception as e:
                self._db_failed("find_learnings", e)
        return []

    def store_learning(self, learning_data):
        """Store learning - silently fails if offline."""
        if self._health_monitor.is_healthy():
            try:
                return self._kb.store_learning(learning_data)
            except Exception as e:
                self._db_failed("store_learning", e)
                _log("warn", "store_learning failed (DB down?)", error=str(e))
        return -1

    def get_learnings_since(self, since, limit=50):
        """Get learnings since timestamp - returns empty list if offline."""
        if self._health_monitor.is_healthy():
            try:
                return self._kb.get_learnings_since(since, limit)
            except Exception as e:
                self._db_failed("get_learnings_since", e)
        return []

    # ====================== Delegate Everything Else to Underlying KB ===========

    def __getattr__(self, name):
        """Delegate any other method calls to the underlying KnowledgeBase."""
        return getattr(self._kb, name)

    def close(self):
        """Cleanup resources."""
        self._stop_sync.set()
        if self._sync_thread:
            self._sync_thread.join(timeout=5)
        self._buffer.close()
