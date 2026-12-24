"""Which investigations are waiting on a human, asked of every row (CFOP-879).

On 2026-12-24 the Inbox said 0. 132 investigations, back to August, were
waiting: the rule ran in the browser over the 80 newest rows it had fetched,
and each of the 132 had left that window undecided. The rule is on the server
now and has no window, and these hold it there.

Against a real Postgres, because the query is the thing under test and it
leans on what sqlite does not have: it reads ``findings -> 'remediation_id'``
out of a JSONB column so that it need not load a findings document per
candidate. Needs ``CFOP_TEST_PG_DSN``. CI exports one (the postgres service
in tests.yml) and these FAIL there without it, rather than skipping into a
green run that tested nothing. Locally, without it, they skip.
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import knowledge_base as kb
from cfshared.db import sqlalchemy_url

DSN = os.getenv("CFOP_TEST_PG_DSN", "")

pytestmark = pytest.mark.skipif(not DSN and not os.getenv("CI"),
                                reason="set CFOP_TEST_PG_DSN to run the waiting-investigations tests")


def test_ci_provides_a_database():
    assert DSN, ("CFOP_TEST_PG_DSN is unset. CI must provide it (tests.yml postgres service); "
                 "without it the waiting query would pass having run against nothing.")


@pytest.fixture
def session():
    """The two real tables, in a schema of their own that is dropped after."""
    schema = f"t{uuid.uuid4().hex[:12]}"
    admin = create_engine(sqlalchemy_url(DSN))
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = admin.execution_options(schema_translate_map={None: schema})
    kb.Investigation.__table__.create(engine)
    kb.RemediationQueue.__table__.create(engine)
    s = sessionmaker(bind=engine)()
    try:
        yield s
    finally:
        s.close()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


_T0 = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)


def _inv(session, iid, outcome="needs_action", triage_action=None, minutes=0, **findings):
    session.add(kb.Investigation(
        id=iid, host_id="h", started_at=_T0 + timedelta(minutes=minutes),
        trigger=f"trigger {iid}", findings=findings, outcome=outcome,
        triage_action=triage_action))
    session.commit()


def _rem(session, rid, investigation_id, status, minutes=0):
    session.add(kb.RemediationQueue(
        id=rid, investigation_id=investigation_id, host_id="h", status=status,
        remediation_class="manual", created_at=_T0 + timedelta(minutes=minutes),
        payload={}))
    session.commit()


def _waiting(session, limit=None):
    rows, total = kb._waiting_investigations(session, limit)
    return [r["id"] for r in rows], total


# --- the bug -----------------------------------------------------------------

def test_a_waiting_row_is_found_however_many_newer_rows_there_are(session):
    """The regression itself. One undecided needs_action row, then more newer
    investigations than any window the console ever asked for. The recent list
    no longer reaches the old row; the waiting query must.

    The newer rows are needs_action rows whose remediation was resolved, which
    is what the real table is full of. So a window fails here wherever it is
    put: over the investigations, or over the candidates the query starts
    from."""
    _inv(session, 1)
    for n in range(2, 122):
        _inv(session, n, minutes=n)
        _rem(session, 1000 + n, n, "resolved", minutes=n)
    recent = session.query(kb.Investigation.id).order_by(
        kb.Investigation.started_at.desc()).limit(80).all()
    assert (1,) not in recent, "the fixture no longer pushes the row out of the old window"
    assert _waiting(session) == ([1], 1)


# --- the rule, arm by arm, as the query applies it ---------------------------

def test_only_an_undecided_needs_action_waits(session):
    _inv(session, 1)                                   # waits
    _inv(session, 2, triage_action="ack")              # an operator answered
    _inv(session, 3, triage_action="resolved")
    _inv(session, 4, outcome="resolved")               # never asked for anyone
    _inv(session, 5, outcome="monitoring")
    _inv(session, 6, triage_action="")                 # an empty verdict is no verdict
    assert _waiting(session) == ([6, 1], 2)


@pytest.mark.parametrize("status,waits", [
    ("resolved", False), ("rejected", False), ("filed", False),
    ("needs-human", True), ("queued", True), ("pr-open", True), ("failed", True),
])
def test_a_settled_remediation_is_the_decision(session, status, waits):
    """CFOP-709: a remediation that was resolved or rejected IS the decision
    on the recommendation, and a filed one is in the tracker. One that is
    still open leaves the investigation waiting."""
    _inv(session, 1)
    _rem(session, 10, 1, status)
    assert _waiting(session) == (([1], 1) if waits else ([], 0))


def test_the_newest_remediation_row_speaks_for_the_investigation(session):
    _inv(session, 1)
    _rem(session, 10, 1, "rejected", minutes=0)
    _rem(session, 11, 1, "needs-human", minutes=5)     # re-filed, open again
    _inv(session, 2)
    _rem(session, 12, 2, "needs-human", minutes=0)
    _rem(session, 13, 2, "resolved", minutes=5)
    assert _waiting(session) == ([1], 1)


def test_a_deduped_repeat_is_settled_through_the_id_on_its_findings(session):
    """A repeat that folded onto an existing row has no row of its own; only
    findings.remediation_id points at it. This is the read that has to come
    out of the JSONB document in SQL."""
    _inv(session, 1)
    _rem(session, 10, 1, "resolved")
    _inv(session, 2, minutes=1, remediation_id=10)     # folded onto a resolved row
    _rem(session, 11, 3, "needs-human")
    _inv(session, 3, minutes=2)
    _inv(session, 4, minutes=3, remediation_id=11)     # folded onto an open row
    _inv(session, 5, minutes=4, remediation_id=999)    # names no row at all
    assert _waiting(session) == ([5, 4, 3], 3)


def test_an_own_row_wins_over_the_id_on_the_findings(session):
    _rem(session, 10, 9, "resolved")
    _inv(session, 1, remediation_id=10)
    _rem(session, 11, 1, "needs-human", minutes=1)
    assert _waiting(session) == ([1], 1)


# --- the two answers cannot disagree -----------------------------------------

def _mixed(session):
    _rem(session, 10, 1, "resolved")
    _rem(session, 11, 2, "needs-human")
    _rem(session, 12, 3, "rejected", minutes=0)
    _rem(session, 13, 3, "queued", minutes=1)
    _rem(session, 14, 4, "filed")
    _inv(session, 1, minutes=1)
    _inv(session, 2, minutes=2)
    _inv(session, 3, minutes=3)
    _inv(session, 4, minutes=4)
    _inv(session, 5, minutes=5)
    _inv(session, 6, minutes=6, remediation_id=10)
    _inv(session, 7, minutes=7, remediation_id=11)
    _inv(session, 8, minutes=8, remediation_id="10")   # a string is not an id (see below)
    _inv(session, 9, minutes=9, triage_action="ack")
    _inv(session, 10, minutes=10, outcome="resolved", remediation_id=11)
    _inv(session, 11, minutes=11, outcome="escalated")
    _inv(session, 12, minutes=12, remediation_id=None)


def _flagged_in_the_recent_list(session):
    invs = session.query(kb.Investigation).order_by(kb.Investigation.started_at.desc()).all()
    status = kb._linked_remediation_statuses(session, invs)
    return [r["id"] for r in (kb._investigation_list_row(i, status.get(i.id)) for i in invs)
            if r["waiting"]]


def test_the_waiting_list_is_the_rows_the_recent_list_flags(session):
    """`waiting` on a row of the recent list and membership of the waiting list
    are one rule reached two ways: one links from loaded findings, the other
    from a key read in SQL. A findings.remediation_id that is a string is the
    case that tells them apart if they drift: the Python reader does not take
    it for an id, so neither may the query."""
    _mixed(session)
    ids, total = _waiting(session)
    assert ids == _flagged_in_the_recent_list(session) == [12, 8, 7, 5, 3, 2]
    assert total == 6


def test_asking_in_parts_changes_nothing(session, monkeypatch):
    """The candidates are every undecided needs_action row there has been, so
    the IN lists are sent in parts. Parts of two must link as one list does."""
    _mixed(session)
    whole = _waiting(session)
    monkeypatch.setattr(kb, "_IN_CHUNK", 2)
    assert _waiting(session) == whole
    assert kb._linked_remediation_statuses(
        session, session.query(kb.Investigation).all()) == {
            1: "resolved", 2: "needs-human", 3: "queued", 4: "filed",
            6: "resolved", 7: "needs-human", 10: "needs-human"}


# --- limit caps the rows, never the count ------------------------------------

def test_limit_caps_the_rows_and_not_the_total(session):
    for n in range(1, 8):
        _inv(session, n, minutes=n)
    assert _waiting(session, 3) == ([7, 6, 5], 7)
    assert _waiting(session, 0) == ([], 7), "the rail asks for the count alone"
    assert _waiting(session, -1) == ([], 7)
    assert _waiting(session, 50) == ([7, 6, 5, 4, 3, 2, 1], 7)


def test_a_waiting_row_is_a_list_row(session):
    """Same shape as the recent list, so the Inbox draws either with one
    template, and it says of itself that it waits."""
    _inv(session, 1, provider="ollama/gemma4:26b", remediation_id=10)
    _rem(session, 10, 9, "needs-human")
    rows, _ = kb._waiting_investigations(session)
    invs = session.query(kb.Investigation).all()
    recent = kb._investigation_list_row(invs[0], kb._linked_remediation_statuses(session, invs).get(1))
    assert rows == [recent]
    assert rows[0]["waiting"] is True
    assert rows[0]["remediation_status"] == "needs-human" and rows[0]["remediation_id"] == 10
    assert rows[0]["provider"] == "ollama/gemma4:26b"
    assert "findings" not in rows[0]
