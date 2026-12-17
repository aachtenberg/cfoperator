"""The bridge keeps answering Slack after its websocket dies (CFOP-872).

Each test makes the connection die in one of the ways it does in production,
then checks that the next Slack event is still acknowledged and handled.
"""

import asyncio
import time

import pytest

from bridge.config import BridgeSettings
from bridge.slack_app import SlackBridge
from bridge.tests.fake_slack import PING_S


def test_events_are_acknowledged_and_handled(connected):
    connected.assert_answers(1)


def test_bridge_answers_again_after_each_dropped_connection(connected):
    connected.assert_answers(1)
    for n in (2, 3, 4):
        connected.slack.drop()
        connected.slack.wait_for_connection(n)
        connected.assert_answers(n)
    # One new connection per drop. The outage was one every few seconds.
    time.sleep(PING_S * 6)
    assert len(connected.slack.sockets) == 4


def test_bridge_notices_a_connection_that_died_silently(connected):
    connected.assert_answers(1)
    connected.slack.go_silent()
    connected.slack.wait_for_connection(2)
    connected.assert_answers(2)


def test_bridge_does_not_use_the_client_that_gets_stuck(connected):
    """The endless loop needs real TLS on port 443 to reproduce, which a unit
    test cannot have. So name the client instead: neither the built-in default
    (loops for ever) nor websocket_client (misses a silent death)."""
    assert type(connected.bridge._socket).__module__ == "slack_sdk.socket_mode.aiohttp"


def test_a_rejected_app_token_stops_the_bridge_at_startup(monkeypatch):
    """connect() alone would retry it quietly for ever, with the pod Ready."""
    from slack_sdk.socket_mode.aiohttp import SocketModeClient

    async def rejected(_client):
        raise RuntimeError("invalid_auth")
    monkeypatch.setattr(SocketModeClient, "issue_new_wss_url", rejected)
    bridge = SlackBridge(
        BridgeSettings(slack_bot_token="xoxb-t", slack_app_token="xapp-bad"),
        runtime=None, web_client=object())
    with pytest.raises(RuntimeError, match="invalid_auth"):
        asyncio.run_coroutine_threadsafe(bridge._connect_socket(), bridge._loop).result(5)
    bridge._run_async(bridge._socket.close())
