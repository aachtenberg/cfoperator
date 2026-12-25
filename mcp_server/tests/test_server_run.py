"""How ``run`` puts the bearer check in front of the MCP app (CFOP-881).

The check used to go in through ``add_middleware``, which builds the instance
where nothing can reach it. A database that answers after startup has to be
handed to the middleware that is serving, so ``run`` now wraps the app itself.
These pin the two things that change could break: the wrapped app still
serves MCP with its lifespan intact, and a late store reaches that instance.
"""

import pytest
import uvicorn
from sqlalchemy import create_engine
from starlette.testclient import TestClient

from auth.store import AuthStore
from mcp_server import server as server_module
from mcp_server.auth import BearerAuthMiddleware
from mcp_server.config import Settings

TOKEN = "shared-mvp-token"


@pytest.fixture
def served(monkeypatch):
    """Run ``run`` up to the point it would block, and keep what it built."""
    captured = {"retries": []}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: captured.update(app=app))
    monkeypatch.setattr(
        server_module, "retry_auth_store",
        lambda on_connect, **kwargs: captured["retries"].append((on_connect, kwargs)))

    def start(store):
        monkeypatch.setattr(server_module, "init_auth_store", lambda seed_admin=True: store)
        server_module.run(Settings(transport="streamable-http", token=TOKEN))
        return captured

    return start


def test_a_database_that_was_down_is_retried_into_the_serving_middleware(served):
    captured = served(None)
    app = captured["app"]

    assert isinstance(app, BearerAuthMiddleware) and app.store is None
    [(on_connect, kwargs)] = captured["retries"]
    # This process only verifies credentials; creating the first admin because
    # it reached the database before the console did is not its job.
    assert kwargs == {"seed_admin": False}

    store = AuthStore(engine=create_engine("sqlite://"))
    on_connect(store)

    assert app.store is store


def test_a_database_that_was_up_starts_no_retry(served):
    store = AuthStore(engine=create_engine("sqlite://"))
    captured = served(store)

    assert captured["app"].store is store
    assert captured["retries"] == []


def test_the_wrapped_app_still_serves_mcp_behind_the_check(served):
    """Wrapping moves the check outside Starlette. Lifespan events pass
    through it untouched (the MCP session manager starts in one), a request
    without the token never reaches MCP, and one with it does."""
    app = served(None)["app"]

    with TestClient(app) as client:
        assert client.post("/mcp").status_code == 401
        reached = client.post("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
        assert reached.status_code not in (401, 500, 503)
