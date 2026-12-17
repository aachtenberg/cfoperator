"""/readyz says ready only while the bridge can really hear Slack (CFOP-874).

The bridge was deaf for 76 hours with its pod Ready. Each way of losing Slack
is watched over many checks, because the failure being guarded against passes
a single check made at the right moment.
"""

import time
import urllib.error
import urllib.request

import pytest

from bridge.config import BridgeSettings
from bridge.tests.fake_slack import PING_S

# Against PING_S = 0.2 the SDK gives up on a silent session after about 1.2 s.
# Production's 27 s has the same margin over its 25 s.
MIN_AGE_S = 1.5


@pytest.fixture(autouse=True)
def short_minimum_age(monkeypatch):
    monkeypatch.setattr("bridge.health.MIN_SESSION_AGE_S", MIN_AGE_S)


def readyz(connected):
    url = f"http://127.0.0.1:{connected.bridge._settings.health_port}/readyz"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode().strip()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode().strip()


def wait_until_ready(connected, timeout=10):
    deadline = time.monotonic() + timeout
    while (answer := readyz(connected)) != (200, "ok"):
        assert time.monotonic() < deadline, f"never became ready: {answer}"
        time.sleep(0.05)


def watch(connected, seconds):
    end = time.monotonic() + seconds
    answers = []
    while time.monotonic() < end:
        answers.append(readyz(connected))
        time.sleep(0.02)
    return answers


def test_a_new_session_is_not_ready_until_it_has_lasted(connected):
    status, why = readyz(connected)
    assert status == 503 and "Slack session seen for 0s" in why
    wait_until_ready(connected)


def test_a_healthy_bridge_stays_ready(connected):
    wait_until_ready(connected)
    assert set(watch(connected, 3)) == {(200, "ok")}


def test_never_ready_while_every_connection_is_lost_at_once(connected):
    """CFOP-872: connected whenever you look at the right moment, and deaf."""
    wait_until_ready(connected)
    connected.slack.drop_every_connection()
    connected.slack.wait_for_connection(3)
    before = len(connected.slack.sockets)
    answers = watch(connected, MIN_AGE_S * 2)
    assert len(connected.slack.sockets) > before + 2, "the loop did not happen"
    assert {status for status, _ in answers} == {503}
    # The trap: some of those checks did land while it was connected.
    assert any("session seen" in why for _, why in answers)


def test_never_ready_while_slack_accepts_connections_but_never_answers(connected):
    wait_until_ready(connected)
    connected.slack.silence_every_connection()
    connected.slack.wait_for_connection(2)
    assert {status for status, _ in watch(connected, MIN_AGE_S * 3)} == {503}


def test_not_ready_while_slack_cannot_be_reached(connected):
    """The client keeps its last, dead session here, so age alone looks fine."""
    wait_until_ready(connected)
    connected.slack.go_away()
    time.sleep(PING_S * 2)
    assert set(watch(connected, MIN_AGE_S * 2)) == {(503, "not connected to Slack")}


def test_ready_again_after_one_dropped_connection(connected):
    wait_until_ready(connected)
    connected.slack.drop()
    connected.slack.wait_for_connection(2)
    assert readyz(connected)[0] == 503
    wait_until_ready(connected)
    assert len(connected.slack.sockets) == 2


def test_health_port_comes_from_the_environment():
    tokens = {"SLACK_BOT_TOKEN": "xoxb-t", "SLACK_APP_TOKEN": "xapp-t"}
    assert BridgeSettings.from_env(tokens).health_port == 8094
    assert BridgeSettings.from_env(
        {**tokens, "CFOP_BRIDGE_HEALTH_PORT": "9000"}).health_port == 9000
