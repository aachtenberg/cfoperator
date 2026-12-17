"""The bridge keeps answering Slack after its websocket dies (CFOP-872).

Runs the real slack_sdk client against a websocket server on loopback. Each
test makes the connection die in one of the ways it does in production, then
checks that the next Slack event is still acknowledged and handled. A stub
client would not do: the outage was in how the real one recovers.
"""

import asyncio
import json
import queue
import threading
import time

import pytest
from aiohttp import WSMsgType, web

from bridge.config import BridgeSettings
from bridge.slack_app import SlackBridge

PING_S = 0.2


class FakeSlack:
    """A Socket Mode endpoint: greets, answers pings, delivers events."""

    def __init__(self):
        self.sockets = []
        self.acks = queue.Queue()
        self.mute = set()
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self.url = self._run(self._start())

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(10)

    async def _start(self):
        app = web.Application()
        app.router.add_get("/link", self._serve)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        return f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/link"

    async def _serve(self, request):
        ws = web.WebSocketResponse(autoping=False)
        await ws.prepare(request)
        await ws.send_str(json.dumps({"type": "hello"}))
        self.sockets.append((ws, request.transport))
        async for msg in ws:
            if ws in self.mute:
                continue
            if msg.type == WSMsgType.PING:
                await ws.pong(msg.data)
            elif msg.type == WSMsgType.TEXT:
                self.acks.put(json.loads(msg.data))
        return ws

    def wait_for_connection(self, n, timeout=15):
        deadline = time.monotonic() + timeout
        while len(self.sockets) < n:
            assert time.monotonic() < deadline, (
                f"the bridge made {len(self.sockets)} connection(s), expected {n}")
            time.sleep(0.02)

    def send_event(self, n):
        ws, _ = self.sockets[-1]
        self._run(ws.send_str(json.dumps({
            "type": "events_api", "envelope_id": f"env-{n}",
            "payload": {"event_id": f"Ev{n}", "event": {
                "type": "app_mention", "channel": "C1", "ts": f"{n}.0",
                "text": f"<@U1> question {n}"}}})))

    def drop(self):
        """Cut the TCP connection with no closing handshake."""
        _, transport = self.sockets[-1]
        self._loop.call_soon_threadsafe(transport.abort)

    def go_silent(self):
        """Keep the connection open and never answer on it again."""
        self.mute.add(self.sockets[-1][0])

    def close(self):
        self._run(self._runner.cleanup())
        self._loop.call_soon_threadsafe(self._loop.stop)


class Connected:
    def __init__(self, monkeypatch):
        from slack_sdk.socket_mode.aiohttp import SocketModeClient

        self.slack = FakeSlack()
        self.handled = queue.Queue()

        async def fake_url(_client):
            return self.slack.url
        monkeypatch.setattr(SocketModeClient, "issue_new_wss_url", fake_url)
        original = SocketModeClient.__init__

        def fast_ping(client, *args, **kwargs):
            original(client, *args, **{**kwargs, "ping_interval": PING_S})
        monkeypatch.setattr(SocketModeClient, "__init__", fast_ping)

        self.bridge = SlackBridge(
            BridgeSettings(slack_bot_token="xoxb-t", slack_app_token="xapp-t"),
            runtime=None, web_client=object())
        self.bridge.process_event = lambda event: self.handled.put(event["text"])
        self.bridge._run_async(self.bridge._connect_socket())
        self.slack.wait_for_connection(1)

    def assert_answers(self, n):
        self.slack.send_event(n)
        assert self.slack.acks.get(timeout=5)["envelope_id"] == f"env-{n}"
        assert self.handled.get(timeout=5) == f"<@U1> question {n}"

    def close(self):
        self.bridge._run_async(self.bridge._socket.close())
        self.slack.close()


@pytest.fixture
def connected(monkeypatch):
    c = Connected(monkeypatch)
    yield c
    c.close()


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
