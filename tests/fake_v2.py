"""A FrameIT v2 server, as far as this integration uses one.

It listens on a real socket, so what the tests see is what goes over the wire:
the Authorization header, the absence of cookies, the paths and the bodies.
The answers have the shapes of FrameIT's own code (crates/frameit-server).
"""
from __future__ import annotations

import copy
import json

from aiohttp import web

API_TOKEN = "fit_test-token"
AGENT_VERSION = "0.1.0+aaaaaaa"
NEW_AGENT_VERSION = "0.1.0+bbbbbbb"

AGENT = {
    "connected": True,
    "version": AGENT_VERSION,
    "arch": "arm64",
    "hostname": "pi-hall",
    "os": "Debian GNU/Linux 13 (trixie)",
    "last_seen": "2026-12-24T08:00:00Z",
    "update_available": False,
}


def _frame(frame_id: int, name: str | None, agent: dict | None) -> dict:
    return {
        "id": frame_id,
        "name": name,
        "last_seen": None,
        "rotation": 0,
        "interval_seconds": 300,
        "content_mode": "pool",
        "pinned_type": None,
        "pinned_id": None,
        "show_now_playing": False,
        "agent": agent,
        "preview": None,
    }


# With an agent; with one that is offline; and one that has neither a name nor
# an agent, as after "Add frame" and before the installer has run.
FRAMES = [
    _frame(1, "Hall", AGENT),
    _frame(2, "Attic", {**AGENT, "connected": False}),
    _frame(3, None, None),
]

RESULTS = {
    "system.info": {
        "hostname": "pi-hall",
        "uptime_seconds": 60,
        "cpu_percent": 12.5,
        "ram_percent": 40.0,
        "disk_percent": 55.0,
        "cpu_temp": None,
        "version": AGENT_VERSION,
        "arch": "arm64",
        "os": "Debian GNU/Linux 13 (trixie)",
    },
    "system.services": {"frameit-agent": True, "frameit-ui": False},
    "display.status": {"on": True},
    "display.set": {"on": False},
    "system.reboot": {"message": "rebooting"},
    "system.service_restart": {"ok": True, "output": ""},
    "agent.update": {"message": "updated"},
}


class FakeV2Server:
    """Set ``frames``, ``results`` and so on to change what it answers."""

    def __init__(self) -> None:
        self.url = ""
        self.api = 2
        self.token = API_TOKEN
        self.frames = copy.deepcopy(FRAMES)
        self.results = copy.deepcopy(RESULTS)
        # Answers GET /api/frames instead of ``frames``, in the same form as
        # ``now_playing`` below
        self.frames_answer: dict | None = None
        # The answer to /api/now-playing, as arguments for web.Response
        self.now_playing: dict = {
            "body": b'{"ok": true}',
            "content_type": "application/json",
        }
        self.manifest_version = AGENT_VERSION
        # path -> where a request for it is redirected
        self.redirects: dict[str, str] = {}
        # (method, path, headers, parsed body or None) of every request
        self.requests: list[tuple[str, str, dict, object]] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        return app

    def sent(self, method: str, path: str) -> list[object]:
        """The bodies of the requests to one endpoint."""
        return [b for m, p, _, b in self.requests if (m, p) == (method, path)]

    async def _handle(self, request: web.Request) -> web.Response:
        raw = await request.read()
        is_json = request.content_type == "application/json" and raw
        body = json.loads(raw) if is_json else (raw or None)
        self.requests.append(
            (request.method, request.path, dict(request.headers), body)
        )
        response = self._answer(request.method, request.path, request.headers)
        # The integration must not pick this up.
        response.set_cookie("frameit_session", "do-not-send-me-back")
        return response

    def _answer(self, method: str, path: str, headers) -> web.Response:
        if path in self.redirects:
            return web.Response(status=301, headers={"Location": self.redirects[path]})
        if path == "/api/healthz":
            if self.api is None:
                return web.json_response({"error": "Not found"}, status=404)
            return web.json_response({"ok": True, "api": self.api, "version": "0.1.0"})
        if path == "/api/agents/releases/manifest":
            return web.json_response({"version": self.manifest_version, "files": {}})
        if not path.startswith("/api/"):
            # The admin app, for any path: also for v1's /admin/login.
            return web.Response(text="<!doctype html><div id=app></div>")
        if path == "/api/now-playing":
            return web.Response(**self.now_playing)
        if headers.get("Authorization") != f"Bearer {self.token}":
            return web.json_response({"detail": "not authenticated"}, status=401)

        parts = path.split("/")[2:]
        if (method, path) == ("GET", "/api/frames"):
            if self.frames_answer is not None:
                return web.Response(**self.frames_answer)
            return web.json_response(self.frames)
        if method == "PATCH" and parts[0] == "frames":
            return web.json_response(self.frames[0])
        if method == "POST" and parts[0] == "frames" and parts[2:] == ["command"]:
            return web.json_response({"ok": True})
        if method == "POST" and parts[0] == "frames" and parts[2] == "agent":
            return self._agent(int(parts[1]), parts[3])
        if (method, path) == ("POST", "/api/settings/now-playing-token"):
            return web.json_response({"token": "minted-by-v2"})
        if (method, path) == ("GET", "/api/settings"):
            return web.json_response({"now_playing_stale_seconds": 120})
        if method == "GET" and path in ("/api/posters", "/api/trailers"):
            return web.json_response([])
        return web.json_response({"detail": "not found"}, status=404)

    def _agent(self, frame_id: int, method: str) -> web.Response:
        frame = next(f for f in self.frames if f["id"] == frame_id)
        if not (frame["agent"] and frame["agent"]["connected"]):
            return web.json_response({"detail": "agent offline"}, status=503)
        if method not in self.results:
            return web.json_response(
                {"detail": "unknown method", "code": "unknown_method"}, status=404
            )
        return web.json_response({"result": self.results[method]})
