"""Opening the auth store, and first-admin seeding from the legacy environment.

The console's credentials currently arrive as ``CFOP_UI_USERNAME`` and
``CFOP_UI_PASSWORD_HASH`` from a SealedSecret in k3s. If the auth tables shipped
empty, the first deploy carrying this code would have no way in: no user to log
in as, and user creation is itself an authenticated, admin-only operation.

So on every start, if there are no users at all, the legacy environment
credentials become the first admin. The hash is copied across verbatim — this
code never sees the password, and the operator's existing one keeps working.

Once a real admin exists the seeding is skipped, so removing the environment
variables later is a no-op rather than a lockout, and re-adding them cannot
resurrect or overwrite an account that was deliberately deactivated.

A database that is not up yet
-----------------------------
:func:`init_auth_store` makes one attempt, inline, and that used to be the only
one: a console that started 44 seconds before its database stayed in legacy
mode until somebody restarted the pod (CFOP-881). The agent does not wait for
its database, so this module must not need it to: when the first attempt fails,
:func:`retry_auth_store` keeps trying in the background and hands the store over
when the database answers.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable

from .models import ROLE_ADMIN, User, utcnow
from .store import AuthStore, default_db_url, describe_db_target

logger = logging.getLogger(__name__)


def bootstrap_admin(store: AuthStore) -> bool:
    """Seed the first admin if the user table is empty. Returns True if seeded."""
    username = os.getenv("CFOP_UI_USERNAME", "").strip()
    password_hash = os.getenv("CFOP_UI_PASSWORD_HASH", "").strip()

    if store.count_users() > 0:
        return False

    if not (username and password_hash):
        logger.error(
            "No console users exist and CFOP_UI_USERNAME / CFOP_UI_PASSWORD_HASH are "
            "unset — nobody can log in. Set them to seed the first admin, or create "
            "a user with scripts/create_admin.py."
        )
        return False

    # Written directly rather than through create_user(), which would hash the
    # value again — what the environment holds is already a werkzeug hash.
    session = store._session()
    try:
        session.add(
            User(
                username=username,
                password_hash=password_hash,
                role=ROLE_ADMIN,
                is_active=True,
                created_at=utcnow(),
            )
        )
        session.commit()
    finally:
        session.close()

    logger.warning(
        "Seeded first admin %r from CFOP_UI_USERNAME/CFOP_UI_PASSWORD_HASH. "
        "Create per-person accounts and then remove these variables from the "
        "sealed secret — they are only a bootstrap path.",
        username,
    )
    return True


def init_auth_store(seed_admin: bool = True) -> AuthStore | None:
    """Build the store, create its tables, and seed the first admin.

    ``seed_admin`` is False for processes that only *verify* credentials — the
    MCP server, for one. Seeding is the console's job; a sibling deployment
    quietly creating an admin account would be a surprising side effect of
    starting a read path.

    Returns None when no auth database is configured or reachable, which puts
    the console into legacy single-user mode rather than taking it down. That is
    the deliberate rollout order: this code can ship before the database exists,
    and every existing deploy keeps working on its environment credentials until
    one does.

    One attempt only. A caller that should pick the database up when it appears
    follows a None with :func:`retry_auth_store`.

    It is *not* a fall-open: legacy mode still demands the environment
    credentials, and if those are missing too the console returns 503 on every
    non-exempt route.
    """
    if not auth_db_enabled():
        logger.info("auth database explicitly disabled — using legacy console credentials")
        return None

    # Logged before connecting, and without credentials: when this fails, the
    # first question is always "which database did it even try?" — and the
    # answer is the whole diagnosis when the answer is localhost.
    target = describe_db_target(default_db_url())
    try:
        store = AuthStore()
        store.ensure_schema()
    except Exception as exc:
        logger.error(
            "Could not open the auth database at %s (%s) — falling back to legacy "
            "console credentials. Users and API tokens are unavailable until it "
            "answers. Set POSTGRES_HOST/PORT/DB/USER/PASSWORD, or CFOP_AUTH_DB_URL "
            "to point at it directly.",
            target, exc,
        )
        return None

    logger.info("auth database connected at %s", target)
    _seed(store, seed_admin)
    return store


def auth_db_enabled() -> bool:
    """False when ``CFOP_AUTH_DB_DISABLED`` says this deploy has no auth database.

    The one way to tell "no database here" from "database not up yet": the DSN
    cannot, because :func:`~auth.store.default_db_url` aims at the in-cluster
    service name when nothing is configured.
    """
    return os.getenv("CFOP_AUTH_DB_DISABLED", "").lower() not in ("1", "true", "yes")


def _seed(store: AuthStore, seed_admin: bool) -> None:
    if not seed_admin:
        return
    try:
        bootstrap_admin(store)
    except Exception as exc:
        logger.error("first-admin bootstrap failed: %s", exc)


# The first retry comes quickly because the usual cause is a database that is
# seconds behind the console after a node restart. The cap is what a deploy with
# no database at all pays for ever: one failed connect every half minute.
RETRY_FIRST_DELAY_SECONDS = 2.0
RETRY_MAX_DELAY_SECONDS = 30.0

# An unchanged failure is logged again this often, not on every attempt.
_RETRY_LOG_EVERY_SECONDS = 600.0


def retry_auth_store(
    on_connect: Callable[[AuthStore], None],
    seed_admin: bool = True,
    *,
    first_delay: float = RETRY_FIRST_DELAY_SECONDS,
    max_delay: float = RETRY_MAX_DELAY_SECONDS,
    stop: threading.Event | None = None,
) -> threading.Thread | None:
    """Keep trying the auth database in the background until it answers.

    For a caller whose :func:`init_auth_store` returned None. When the database
    answers, the store gets the same schema and first-admin steps as an inline
    connect and is handed to ``on_connect``, once, on the retry thread.

    Start it only after everything ``on_connect`` touches exists: the database
    can answer on the first retry.

    It does not give up. A database that comes back after an hour is the same
    case as one that comes back after a minute, and the cost of trying is one
    connect per ``max_delay``. Failures are logged when the error changes and
    every ten minutes otherwise, so a deploy that runs on legacy credentials by
    choice is not buried in them; ``CFOP_AUTH_DB_DISABLED`` is how such a deploy
    says so, and then nothing is started and None is returned.

    It runs on a thread and not on the request that needs the answer because a
    connect to an address that does not route can block for minutes, and the
    console's request gate must never wait on that.
    """
    if not auth_db_enabled():
        return None

    target = describe_db_target(default_db_url())
    stop = stop or threading.Event()

    def run() -> None:
        store = None
        delay = first_delay
        started = time.monotonic()
        attempts = 0
        last_error = None
        last_logged = 0.0
        while not stop.wait(delay):
            attempts += 1
            try:
                # One store for every attempt: building it does not connect,
                # and a new one per attempt would leave a pool behind each time.
                if store is None:
                    store = AuthStore()
                store.ensure_schema()
            except Exception as exc:
                delay = min(delay * 2, max_delay)
                error = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
                now = time.monotonic()
                if error != last_error or now - last_logged >= _RETRY_LOG_EVERY_SECONDS:
                    logger.warning(
                        "auth database at %s still not answering (retry %d: %s); "
                        "next attempt in %.0fs", target, attempts, error, delay,
                    )
                    last_error, last_logged = error, now
                continue

            logger.info(
                "auth database connected at %s, %.0fs after startup (retry %d)",
                target, time.monotonic() - started, attempts,
            )
            _seed(store, seed_admin)
            try:
                on_connect(store)
            except Exception:
                # Nothing to retry: the database is fine, the hand-over is not.
                logger.exception("the auth database answered but the store could not be attached")
            return

    logger.info(
        "retrying the auth database at %s in the background until it answers "
        "(set CFOP_AUTH_DB_DISABLED=true for a deploy that has none)", target,
    )
    thread = threading.Thread(target=run, name="auth-store-retry", daemon=True)
    thread.start()
    return thread
