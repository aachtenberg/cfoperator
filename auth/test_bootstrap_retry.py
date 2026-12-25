"""A database that is not up when the process starts (CFOP-881).

On 2026-12-25 the console started 44 seconds before its database. The one
attempt ``init_auth_store`` makes failed, nothing made a second, and every
console route answered 503 for ten hours while the database sat there healthy.

These drive ``retry_auth_store`` against a real (SQLite) store whose database
refuses to answer until the test says so, on the real thread. A mocked store
would pass a retry that never created the tables.
"""

import logging
import threading
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from werkzeug.security import generate_password_hash

from auth import bootstrap
from auth.store import AuthStore

FAST = {"first_delay": 0.01, "max_delay": 0.02}


class Database:
    """One in-memory database that can be down. Stands in for PostgreSQL
    behind every ``AuthStore()`` the code under test builds."""

    def __init__(self):
        # One shared connection: the retry thread creates the tables and the
        # test thread reads them, and a per-thread in-memory SQLite would give
        # each its own empty database.
        self.engine = create_engine(
            "sqlite://", poolclass=StaticPool,
            connect_args={"check_same_thread": False})
        self.down = True
        self.error = "connection refused"
        self.stores_built = 0
        self.attempts = 0

    def store_class(self):
        db = self

        class Store(AuthStore):
            def __init__(self, *args, **kwargs):
                db.stores_built += 1
                super().__init__(engine=db.engine)

            def ensure_schema(self):
                db.attempts += 1
                if db.down:
                    raise OSError(db.error)
                super().ensure_schema()

        return Store


@pytest.fixture
def db(monkeypatch):
    database = Database()
    monkeypatch.setattr(bootstrap, "AuthStore", database.store_class())
    for name in ("CFOP_AUTH_DB_DISABLED", "CFOP_UI_USERNAME", "CFOP_UI_PASSWORD_HASH"):
        monkeypatch.setenv(name, "")
    return database


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return False


def test_the_first_attempt_is_still_one_attempt(db):
    """``init_auth_store`` stays inline and bounded: it is on the startup path,
    and the agent must start whether or not its database is there."""
    assert bootstrap.init_auth_store() is None
    assert db.attempts == 1


def test_a_database_that_answers_late_is_handed_over_ready(db, monkeypatch):
    """The whole fix: the store arrives without a restart, with its tables
    and its first admin, exactly as an inline connect would have left it."""
    monkeypatch.setenv("CFOP_UI_USERNAME", "operator")
    monkeypatch.setenv("CFOP_UI_PASSWORD_HASH", generate_password_hash("s3cret"))
    got = []

    thread = bootstrap.retry_auth_store(got.append, **FAST)
    assert wait_for(lambda: db.attempts >= 3), "the retry stopped trying"
    assert got == [], "a database that is down must not produce a store"

    db.down = False
    thread.join(timeout=5)
    assert not thread.is_alive()

    assert len(got) == 1
    store = got[0]
    assert store.verify_login("operator", "s3cret")["role"] == "admin"


def test_every_attempt_uses_the_same_store(db):
    """Each ``AuthStore()`` owns a connection pool. One per attempt, for a
    deploy that never gets a database, is a pool leaked every thirty seconds
    for the life of the process."""
    stop = threading.Event()
    thread = bootstrap.retry_auth_store(lambda store: None, stop=stop, **FAST)
    assert wait_for(lambda: db.attempts >= 5)
    stop.set()
    thread.join(timeout=5)
    assert db.stores_built == 1


def test_a_process_that_only_verifies_seeds_nothing(db, monkeypatch):
    """The MCP server passes ``seed_admin=False``. A sibling deployment
    creating an admin account because it won a race to the database would be
    the surprising side effect ``init_auth_store`` already refuses."""
    monkeypatch.setenv("CFOP_UI_USERNAME", "operator")
    monkeypatch.setenv("CFOP_UI_PASSWORD_HASH", generate_password_hash("s3cret"))
    db.down = False
    got = []

    bootstrap.retry_auth_store(got.append, seed_admin=False, **FAST).join(timeout=5)

    assert len(got) == 1
    assert got[0].count_users() == 0


def test_a_deploy_with_no_auth_database_is_not_retried(db, monkeypatch):
    """``CFOP_AUTH_DB_DISABLED`` is how a deploy says it runs on legacy
    credentials by choice. Nothing is started, so nothing is logged for ever."""
    monkeypatch.setenv("CFOP_AUTH_DB_DISABLED", "true")
    called = []

    assert bootstrap.retry_auth_store(called.append, **FAST) is None

    time.sleep(0.1)
    assert db.attempts == 0 and called == []


def test_an_unchanged_failure_is_logged_once_not_per_attempt(db, caplog):
    """It never gives up, so it must not log every time either: a compose
    install with no database would write a warning every thirty seconds."""
    stop = threading.Event()
    with caplog.at_level(logging.WARNING, logger="auth.bootstrap"):
        thread = bootstrap.retry_auth_store(lambda store: None, stop=stop, **FAST)
        assert wait_for(lambda: db.attempts >= 6)
        db.error = "no route to host"
        before = db.attempts
        assert wait_for(lambda: db.attempts >= before + 6)
        stop.set()
        thread.join(timeout=5)

    warnings = [r.getMessage() for r in caplog.records if "still not answering" in r.getMessage()]
    assert len(warnings) == 2, warnings
    assert "connection refused" in warnings[0] and "no route to host" in warnings[1]


def test_a_hand_over_that_fails_is_reported_not_swallowed(db, caplog):
    """The database is fine at this point, so retrying it would loop on a bug
    in the caller. Say so once and stop."""
    db.down = False

    def broken(store):
        raise RuntimeError("the console was not ready for it")

    with caplog.at_level(logging.ERROR, logger="auth.bootstrap"):
        thread = bootstrap.retry_auth_store(broken, **FAST)
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert any("could not be attached" in r.getMessage() for r in caplog.records)
    assert db.attempts == 1
