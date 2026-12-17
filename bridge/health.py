"""``/readyz``: has the bridge really got Slack? (CFOP-874)

The bridge was once deaf for 76 hours while its pod was Ready (CFOP-872): it
connected every 5 seconds and lost each connection at once, so "is it connected
now" was true whenever anyone looked at the right moment. Ready here means the
SAME session has lasted.
"""

import logging
import time

from aiohttp import web

logger = logging.getLogger(__name__)

# The SDK sends its first timed ping 5 s into a session and calls the session
# dead 20 s after the last answer, so one that never answers can count as
# connected for 25 s. Older than that, it has answered. Shorter than the probe's
# 30 s period, so a healthy reconnect costs one failed check, not two.
MIN_SESSION_AGE_S = 27.0


class SlackReadiness:
    def __init__(self, socket):
        self._socket = socket
        self._session = None
        self._since = 0.0

    async def problem(self):
        """Why the bridge is not ready, or None when it is."""
        session = self._socket.current_session
        if session is not self._session:
            # Age counts from the first check that saw this session. A session
            # that is replaced between checks therefore never gets old enough.
            self._session, self._since = session, time.monotonic()
        if not await self._socket.is_connected():
            return "not connected to Slack"
        age = time.monotonic() - self._since
        if age < MIN_SESSION_AGE_S:
            return (f"Slack session seen for {age:.0f}s, "
                    f"ready once it lasts {MIN_SESSION_AGE_S:.0f}s")
        return None


async def serve_readyz(readiness, port):
    """Serve on the running loop: the websocket's own, so if something blocks
    that loop this stops answering too."""
    async def readyz(_request):
        problem = await readiness.problem()
        return web.Response(status=503 if problem else 200, text=f"{problem or 'ok'}\n")

    app = web.Application()
    app.router.add_get("/readyz", readyz)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logger.info("Serving /readyz on port %s", port)
    return runner
