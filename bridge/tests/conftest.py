import pytest

from bridge.tests.fake_slack import Connected


@pytest.fixture
def connected(monkeypatch):
    c = Connected(monkeypatch)
    yield c
    c.close()
