"""The console when its auth database answers after it started (CFOP-881).

Before this, the console decided once, at startup, whether it had a database.
A pod that came up 44 seconds early answered 503 on every route until somebody
restarted it, and said "console auth is not configured" while it did, which
sent the operator to look at secrets that were fine.

The first half drives the real ``WebServer.__init__`` wiring against a database
that is down and then comes up. The second half pins what the gate does on
either side of the hand-over.
"""

import importlib
import logging
import time
from unittest.mock import MagicMock

import pytest
from flask import Flask, jsonify
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from werkzeug.security import generate_password_hash

import web_auth
from auth import bootstrap
from auth.models import ROLE_ADMIN
from auth.routes import build_auth_blueprint
from auth.store import AuthStore
from repo_paths import REPO_ROOT

PASSWORD = "correct horse battery staple"
LEGACY_PASSWORD = "legacy-pw"
LEGACY_TOKEN = "legacy-shared-token-xyz"
UNAVAILABLE = "authentication backend unavailable"

ENV = {
    "CFOP_SESSION_SECRET": "test-session-secret",
    "CFOP_AUTH_DISABLED": "",
    "CFOP_AUTH_DB_DISABLED": "",
    "CFOP_UI_USERNAME": "",
    "CFOP_UI_PASSWORD_HASH": "",
    "CFOP_API_TOKEN": "",
}


def shared_engine():
    """One connection for every thread: the retry thread creates the tables
    and the test's requests read them, and per-thread in-memory SQLite would
    hand each an empty database of its own."""
    return create_engine("sqlite://", poolclass=StaticPool,
                         connect_args={"check_same_thread": False})


def set_env(monkeypatch, **overrides):
    for name, value in {**ENV, **overrides}.items():
        monkeypatch.setenv(name, value)


# ---- the assembled console: down at startup, then up ------------------


@pytest.fixture
def late_database(monkeypatch):
    """Every ``AuthStore()`` the console builds reaches one database that
    refuses to answer until ``state['down']`` is cleared."""
    state = {"down": True, "engine": shared_engine(), "threads": []}

    class Store(AuthStore):
        def __init__(self, *args, **kwargs):
            super().__init__(engine=state["engine"])

        def ensure_schema(self):
            if state["down"]:
                raise OSError("connection refused")
            super().ensure_schema()

    monkeypatch.setattr(bootstrap, "AuthStore", Store)

    import web_server

    def fast_retry(on_connect, **kwargs):
        thread = bootstrap.retry_auth_store(
            on_connect, first_delay=0.01, max_delay=0.02, **kwargs)
        state["threads"].append(thread)
        return thread

    monkeypatch.setattr(web_server, "retry_auth_store", fast_retry)
    return state


def build_console(monkeypatch, **env):
    set_env(monkeypatch, **env)
    from web_server import WebServer

    operator = MagicMock()
    operator.current_investigation = None
    operator.config = {}
    operator.start_time = time.time()
    return WebServer(operator, host="localhost", port=0)


def bring_up(state):
    state["down"] = False
    for thread in state["threads"]:
        if thread is not None:
            thread.join(timeout=5)
            assert not thread.is_alive(), "the retry never connected"


def test_a_console_that_started_before_its_database_recovers_without_a_restart(
        monkeypatch, late_database):
    """The incident, start to finish, on one process."""
    server = build_console(monkeypatch)
    client = server.app.test_client()

    # Down: closed, live for the kubelet, and honest about why.
    assert server.auth_store is None
    refused = client.get("/api/auth/me")
    assert refused.status_code == 503
    assert refused.get_json()["error"] == UNAVAILABLE
    assert client.get("/api/health").status_code == 200
    login = client.post("/login", json={"username": "root", "password": PASSWORD})
    assert login.status_code == 503 and login.get_json()["error"] == UNAVAILABLE

    bring_up(late_database)

    # Up: the same process, which has already served requests, now logs in.
    assert server.auth_store is not None
    server.auth_store.create_user("root", PASSWORD, role=ROLE_ADMIN)
    assert client.post("/login", json={"username": "root", "password": PASSWORD}).status_code == 200
    assert client.get("/api/auth/me").get_json()["role"] == ROLE_ADMIN

    # Flask takes no blueprint after its first request, so these routes only
    # exist now if they were registered while there was still no store.
    users = client.get("/api/auth/users")
    assert users.status_code == 200
    assert [u["username"] for u in users.get_json()["users"]] == ["root"]


def test_a_console_with_no_auth_database_starts_no_retry(monkeypatch, late_database):
    """``CFOP_AUTH_DB_DISABLED`` deploys keep exactly what they had: legacy
    mode, no ``/api/auth`` routes, nothing running in the background."""
    server = build_console(
        monkeypatch, CFOP_AUTH_DB_DISABLED="true", CFOP_UI_USERNAME="operator",
        CFOP_UI_PASSWORD_HASH=generate_password_hash(LEGACY_PASSWORD),
        CFOP_API_TOKEN=LEGACY_TOKEN)
    client = server.app.test_client()

    assert late_database["threads"] == []
    assert server.auth.store_pending is False
    bearer = {"Authorization": f"Bearer {LEGACY_TOKEN}"}
    assert client.get("/api/auth/me", headers=bearer).status_code == 200
    assert client.get("/api/auth/users", headers=bearer).status_code == 404


def test_a_database_that_was_there_at_startup_starts_no_retry(monkeypatch, late_database):
    late_database["down"] = False
    server = build_console(monkeypatch)

    assert server.auth_store is not None
    assert late_database["threads"] == []
    assert server.auth.store_pending is False


# ---- the gate on either side of the hand-over -------------------------


def build_app(monkeypatch, store=None, store_pending=False, **env):
    """The console's shape in miniature: an exempt probe, a protected route,
    and the ``/api/auth`` blueprint reading its store per request."""
    set_env(monkeypatch, **env)
    importlib.reload(web_auth)

    app = Flask(__name__, static_folder="ui", static_url_path="", root_path=str(REPO_ROOT))
    app.config["TESTING"] = True
    app.auth_store = store

    @app.route("/api/health")
    def health():
        return jsonify({"status": "ok"})

    @app.route("/api/investigations")
    def investigations():
        return jsonify({"investigations": []})

    app.register_blueprint(build_auth_blueprint(lambda: app.auth_store))
    app.auth = web_auth.install_auth(app, ui_dir="ui", store=store, store_pending=store_pending)
    return app


def attach(app):
    store = AuthStore(engine=shared_engine())
    store.ensure_schema()
    store.create_user("root", PASSWORD, role=ROLE_ADMIN)
    app.auth_store = store
    app.auth.attach_store(store)
    return store


LEGACY_ENV = {
    "CFOP_UI_USERNAME": "operator",
    "CFOP_UI_PASSWORD_HASH": generate_password_hash(LEGACY_PASSWORD),
    "CFOP_API_TOKEN": LEGACY_TOKEN,
}


def test_waiting_for_the_database_is_not_called_unconfigured(monkeypatch):
    """"Not configured" names the secrets, and on the day they were fine. The
    answer also carries no host and no driver error: it goes to callers who
    have not authenticated."""
    client = build_app(monkeypatch, store_pending=True).test_client()

    body = client.get("/api/investigations").get_json()

    assert body["error"] == UNAVAILABLE
    assert "retried" in body["detail"]
    assert "not configured" not in str(body)


def test_a_console_expecting_no_database_still_says_unconfigured(monkeypatch):
    """The other 503 keeps its own words: here the secrets are the problem."""
    client = build_app(monkeypatch, store_pending=False).test_client()

    r = client.get("/api/investigations")

    assert r.status_code == 503
    assert r.get_json()["error"] == "console auth is not configured"


def test_waiting_does_not_open_anything(monkeypatch):
    """Pending changes the wording, never the decision."""
    client = build_app(monkeypatch, store_pending=True).test_client()

    for headers in ({}, {"Authorization": f"Bearer {LEGACY_TOKEN}"}):
        assert client.get("/api/investigations", headers=headers).status_code == 503
        assert client.get("/api/auth/users", headers=headers).status_code == 503


@pytest.mark.filterwarnings("error::sqlalchemy.exc.SAWarning")
def test_legacy_credentials_bridge_the_wait_and_do_not_outlive_it(monkeypatch):
    """A deploy that kept its environment credentials can get in while the
    database is down. Once it answers, that session is not a database user and
    is sent to log in again: nothing checked against the environment carries
    over into database mode.

    SQLAlchemy's warnings are errors here because the legacy cookie has no
    user id, and looking up user None is something it warns "may raise an
    error in a future release". The gate turns any lookup error into a 503, so
    on that release this browser would be locked out until its cookie expired.
    """
    app = build_app(monkeypatch, store_pending=True, **LEGACY_ENV)
    client = app.test_client()

    assert client.post("/login", json={"username": "operator",
                                       "password": LEGACY_PASSWORD}).status_code == 200
    assert client.get("/api/investigations").status_code == 200

    attach(app)

    assert client.get("/api/investigations").status_code == 401
    assert client.post("/login", json={"username": "operator",
                                       "password": LEGACY_PASSWORD}).status_code == 401
    assert client.post("/login", json={"username": "root",
                                       "password": PASSWORD}).status_code == 200
    assert client.get("/api/investigations").status_code == 200


def test_user_and_token_routes_say_the_database_is_not_there_yet(monkeypatch, caplog):
    """In legacy mode an admin can reach ``/api/auth`` before there is a store
    behind it. That is refused as the wait it is, and it is not an error in
    the log: the Admin page asks for users and tokens every time it opens."""
    app = build_app(monkeypatch, store_pending=True, **LEGACY_ENV)
    client = app.test_client()
    bearer = {"Authorization": f"Bearer {LEGACY_TOKEN}"}

    with caplog.at_level(logging.ERROR):
        for path in ("/api/auth/users", "/api/auth/tokens", "/api/auth/audit"):
            r = client.get(path, headers=bearer)
            assert r.status_code == 503, path
            assert r.get_json()["error"] == UNAVAILABLE
            assert "not answered yet" in r.get_json()["detail"]
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []

    # ...and without credentials it is still the gate that answers.
    assert client.get("/api/auth/users").status_code == 401

    attach(app)
    assert client.get("/api/auth/users", headers=bearer).status_code == 200
