"""Async API client for the FrameIT server."""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import aiohttp

from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)

# What a v2 server reports as "api" in /api/healthz.
API_V2 = 2

# FrameIT protects every state-changing endpoint that is not machine-to-machine
# with a per-session CSRF token. A browser picks it up by rendering a page; we
# have to scrape it out of the same HTML.
#
# Two places carry it: the login form's hidden field
# (`<input name="_csrf_token" value="...">`) and, once signed in, the admin
# layout's `<meta name="csrf-token" content="...">`. Both are needed, because
# the server's _sign_in() clears the session — the token that authorises the
# login POST is destroyed by the successful login itself.
_CSRF_FIELD = "_csrf_token"
_CSRF_HEADER = "X-CSRF-Token"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

_CSRF_TAG_RE = re.compile(r"<(?:input|meta)\b[^>]*>", re.IGNORECASE)
_CSRF_NAME_RE = re.compile(
    r"""name\s*=\s*["'](?:_csrf_token|csrf-token)["']""", re.IGNORECASE
)
_CSRF_VALUE_RE = re.compile(
    r"""(?:value|content)\s*=\s*["']([^"']*)["']""", re.IGNORECASE
)


def _extract_csrf_token(html: str | None) -> str | None:
    """Pull the CSRF token out of a FrameIT HTML page, or None if absent.

    Scans whole ``<input>``/``<meta>`` tags rather than matching a fixed
    attribute order, so a template tweak that reorders attributes does not
    silently break authentication.
    """
    if not html or not isinstance(html, str):
        return None
    for match in _CSRF_TAG_RE.finditer(html):
        tag = match.group(0)
        if not _CSRF_NAME_RE.search(tag):
            continue
        value = _CSRF_VALUE_RE.search(tag)
        if value and value.group(1):
            return value.group(1)
    return None


# HomeAssistantError, so that one raised by a button or a switch reaches the
# user as its message ("agent offline") rather than as "Unknown error".
class FrameITAuthError(HomeAssistantError):
    """Raised when authentication fails."""


class FrameITConnectionError(HomeAssistantError):
    """Raised when the server cannot be reached or refuses a request."""


class FrameITNotV2Error(FrameITConnectionError):
    """Raised when an API token is used on a server that isn't v2."""


class FrameITNeedsTokenError(FrameITConnectionError):
    """Raised when a username and password are used on a v2 server."""


def _reason(exc: Exception) -> str:
    """What went wrong, for a message that ends up in the log.

    Not repr(): that of aiohttp's ClientResponseError has the request's headers
    in it, and with them the API token. Some of the others have an empty str().
    """
    return str(exc) or type(exc).__name__


async def _is_v2_server(session: aiohttp.ClientSession, base_url: str) -> bool:
    """Whether the server at base_url (without a trailing slash) is FrameIT v2.

    v2 answers ``GET /api/healthz`` with ``"api": 2``, with a 503 too when its
    database is down, so the status is not looked at. v1 has no such path.
    No answer at all is a FrameITConnectionError: it says nothing about the
    version.
    """
    try:
        resp = await session.get(
            f"{base_url}/api/healthz",
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=10),
        )
        if 300 <= resp.status < 400:
            # Usually http:// where a proxy wants https://. Not followed, as
            # the requests with a token aren't either.
            raise FrameITConnectionError(
                f"{base_url} redirects to {resp.headers.get('Location')}"
            )
        health = json.loads(await resp.text())
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise FrameITConnectionError(f"Cannot reach {base_url}: {_reason(exc)}") from exc
    except ValueError:
        return False
    return isinstance(health, dict) and health.get("api") == API_V2


def _sniff_image(data: bytes) -> tuple[str, str]:
    """Return (extension, mime) for image bytes.

    The server sniffs magic bytes and ignores the filename, but sending a
    content type that matches the payload keeps the request honest and makes
    a rejected upload easy to read in a packet capture.
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    # Unknown: send it anyway and let the server's 400 be the authority.
    return "img", "application/octet-stream"


def _now_playing_form(
    state: str,
    *,
    title: str | None,
    artist: str | None,
    album: str | None,
    entity_id: str | None,
    image: bytes | None,
    clear_artwork: bool = False,
) -> aiohttp.FormData:
    """Build the multipart body for /api/now-playing.

    Empty metadata fields are omitted rather than sent blank, so the server
    stores None and a frame falls back to its own defaults.

    ``clear_artwork`` sends ``artwork=none``, which tells the server this
    update genuinely has no cover and the stored one should go. Omitting the
    field means "nothing to say about the artwork" — the server then leaves
    what it holds alone, which is what keeps a heartbeat from clearing art
    that is still valid.
    """
    form = aiohttp.FormData()
    form.add_field("state", state)
    if clear_artwork and not image:
        form.add_field("artwork", "none")
    for name, value in (
        ("title", title),
        ("artist", artist),
        ("album", album),
        ("entity_id", entity_id),
    ):
        if value:
            form.add_field(name, value)
    if image:
        ext, mime = _sniff_image(image)
        form.add_field("image", image, filename=f"cover.{ext}", content_type=mime)
    return form


class FrameITClient:
    """The endpoints FrameIT v1 and v2 have in common.

    The two differ in how a request is authenticated (``login``, ``_request``)
    and in how a frame's agent is reached; the subclasses add those. Dropping
    v1 after FrameIT's cutover means deleting :class:`FrameITApiClient`.
    """

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    def _cookie_jar(self) -> aiohttp.abc.AbstractCookieJar:
        raise NotImplementedError

    async def login(self) -> None:
        """Check the credentials, or raise."""
        raise NotImplementedError

    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> aiohttp.ClientResponse:
        raise NotImplementedError

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(cookie_jar=self._cookie_jar())
        return self._session

    async def close(self) -> None:
        """Close the underlying aiohttp session."""
        if self._session and not self._session.closed:
            await self._session.close()

    # ------------------------------------------------------------------
    # Frames
    # ------------------------------------------------------------------

    async def get_frames(self) -> list[dict]:
        resp = await self._request("GET", "/api/frames")
        try:
            return await resp.json()
        except (aiohttp.ClientError, ValueError) as exc:
            raise FrameITConnectionError(
                f"GET /api/frames did not answer with JSON: {_reason(exc)}"
            ) from exc

    async def update_frame(self, frame_id: int, data: dict) -> None:
        await self._request("PATCH", f"/api/frames/{frame_id}", json=data)

    async def send_command(self, frame_id: int, command: str) -> None:
        """Send a next/refresh command to a frame."""
        await self._request(
            "POST",
            f"/api/frames/{frame_id}/command",
            json={"command": command},
        )

    # ------------------------------------------------------------------
    # Library — posters and trailers
    # ------------------------------------------------------------------

    async def get_posters(self) -> list[dict]:
        resp = await self._request("GET", "/api/posters")
        return await resp.json()

    async def get_trailers(self) -> list[dict]:
        resp = await self._request("GET", "/api/trailers")
        return await resp.json()

    async def delete_poster(self, poster_id: int) -> None:
        await self._request("DELETE", f"/api/posters/{poster_id}")

    # ------------------------------------------------------------------
    # Global settings
    # ------------------------------------------------------------------

    async def get_settings(self) -> dict:
        """Return the global FrameIT settings dict."""
        resp = await self._request("GET", "/api/settings")
        return await resp.json()

    async def update_settings(self, data: dict) -> dict:
        """Patch global settings; returns the updated settings dict."""
        resp = await self._request("PATCH", "/api/settings", json=data)
        return await resp.json()

    # ------------------------------------------------------------------
    # Now playing
    # ------------------------------------------------------------------

    async def create_now_playing_token(self) -> str | None:
        """Mint a new webhook token. The server returns it exactly once.

        Minting invalidates whatever token was there before, so this is only
        called when the user explicitly asks for one in the options flow.
        """
        resp = await self._request("POST", "/api/settings/now-playing-token")
        if resp.status != 200:
            return None
        data = await resp.json()
        return data.get("token")

    async def post_now_playing(
        self,
        token: str,
        state: str,
        *,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        entity_id: str | None = None,
        image: bytes | None = None,
        clear_artwork: bool = False,
    ) -> dict:
        """POST the current media state to the now-playing webhook.

        ``title``/``artist``/``album`` are the server's field names. ``title``
        is what a frame shows in its top banner; the other two are stored but
        no longer drive any banner text, because the bottom banner is now a
        static "Now Playing" label. See :func:`now_playing._describe`.

        Pass ``clear_artwork=True`` only when this update genuinely has no
        cover *and* the item has changed — it erases whatever art the server
        holds. An ordinary update with no ``image`` says nothing about the
        artwork and leaves it in place.

        This endpoint authenticates with a bearer token rather than the admin
        session, so it deliberately bypasses ``_request``: a 401 here means a
        wrong token, and re-running the cookie login would neither fix it nor
        be worth the round trip.
        """
        session = self._ensure_session()
        form = _now_playing_form(
            state,
            title=title,
            artist=artist,
            album=album,
            entity_id=entity_id,
            image=image,
            clear_artwork=clear_artwork,
        )

        try:
            resp = await session.post(
                f"{self._base_url}/api/now-playing",
                data=form,
                headers={"Authorization": f"Bearer {token}"},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15),
            )
            # The timeout covers the body too, so it is read in here. The
            # calls below use what this has read.
            await resp.read()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise FrameITConnectionError(_reason(exc)) from exc

        if resp.status == 401:
            raise FrameITAuthError(
                "FrameIT rejected the now-playing token. Generate a new one in "
                "the integration options."
            )
        if resp.status != 200:
            # An error page can be in any encoding; the status is what matters.
            body = await resp.text(errors="replace")
            raise FrameITConnectionError(
                f"now-playing webhook returned HTTP {resp.status}: {body[:200]}"
            )
        try:
            return await resp.json()
        except (aiohttp.ClientError, ValueError) as exc:
            raise FrameITConnectionError(
                f"now-playing webhook did not answer with JSON: {_reason(exc)}"
            ) from exc


class FrameITApiClient(FrameITClient):
    """Async HTTP client for FrameIT v1.

    Authenticates via the admin session cookie (form login) and
    re-authenticates transparently when the session expires.
    """

    def __init__(self, base_url: str, username: str, password: str) -> None:
        super().__init__(base_url)
        self._username = username
        self._password = password
        # Minted by login(); replayed as X-CSRF-Token on every write.
        self._csrf_token: str | None = None

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def _cookie_jar(self) -> aiohttp.abc.AbstractCookieJar:
        return aiohttp.CookieJar(unsafe=True)

    async def login(self) -> None:
        """Sign in and obtain both a session cookie and a CSRF token.

        Three steps, and all three are load-bearing:

        1. GET /admin/login — the cookie jar picks up the session cookie and
           the page body carries the CSRF token that POST must echo back.
           Without this the POST is rejected with HTTP 400 before the
           credential check ever runs.
        2. POST the credentials plus the token, then verify against a
           protected endpoint.
        3. Re-read a CSRF token from the signed-in page. The server clears the
           session on successful login, so the token from step 1 is dead and
           subsequent writes need the new one.
        """
        session = self._ensure_session()
        self._csrf_token = None
        login_url = f"{self._base_url}/admin/login"

        try:
            page = await session.get(
                login_url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=10),
            )
            login_html = await page.text()
        except aiohttp.ClientError as exc:
            raise FrameITConnectionError(str(exc)) from exc

        token = _extract_csrf_token(login_html)
        if not token:
            # v2 answers with its admin app, which has no form to sign in to.
            if await _is_v2_server(session, self._base_url):
                raise FrameITNeedsTokenError(
                    f"{self._base_url} runs FrameIT v2, which needs an API token "
                    "instead of a username and password. Enter one in the "
                    "integration options."
                )
            raise FrameITConnectionError(
                f"No CSRF token found on the FrameIT login page at {login_url}. "
                "Check that the URL points at a FrameIT server and that it is "
                "up to date."
            )

        try:
            resp = await session.post(
                login_url,
                data={
                    "username": self._username,
                    "password": self._password,
                    _CSRF_FIELD: token,
                },
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=10),
            )
            landing_html = await resp.text()
            # Verify auth by hitting a protected endpoint
            resp = await session.get(
                f"{self._base_url}/api/frames",
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10),
            )
            if resp.status in (302, 401, 403):
                raise FrameITAuthError("Invalid credentials or server rejected login")
        except aiohttp.ClientError as exc:
            raise FrameITConnectionError(str(exc)) from exc

        # The login POST usually lands on the admin dashboard, which already
        # embeds a fresh token; only fetch the page again if it did not.
        self._csrf_token = _extract_csrf_token(landing_html)
        if not self._csrf_token:
            self._csrf_token = await self._fetch_csrf_token()
        if not self._csrf_token:
            _LOGGER.warning(
                "Signed in to FrameIT but found no CSRF token on the admin "
                "page; changes sent to the server may be rejected"
            )

    async def _fetch_csrf_token(self) -> str | None:
        """GET the admin dashboard and scrape its CSRF meta tag."""
        session = self._ensure_session()
        try:
            resp = await session.get(
                f"{self._base_url}/admin",
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=10),
            )
            return _extract_csrf_token(await resp.text())
        except aiohttp.ClientError as exc:
            raise FrameITConnectionError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Internal request helper
    # ------------------------------------------------------------------

    @staticmethod
    async def _is_csrf_rejection(resp: aiohttp.ClientResponse) -> bool:
        """True if this 400 is the server refusing a missing/stale CSRF token.

        A rejection is a 400, not a 401, so it does not trip the session-expiry
        path above; without this check a stale token would fail every write
        until Home Assistant restarted.
        """
        if resp.status != 400:
            return False
        try:
            body = await resp.text()
        except Exception:  # pylint: disable=broad-except
            return False
        return isinstance(body, str) and "csrf" in body.lower()

    async def _send(
        self,
        method: str,
        url: str,
        timeout: aiohttp.ClientTimeout,
        kwargs: dict[str, Any],
    ) -> aiohttp.ClientResponse:
        """One attempt, with the CSRF token attached if the method needs it."""
        session = self._ensure_session()
        call_kwargs = dict(kwargs)
        if method.upper() not in _SAFE_METHODS and self._csrf_token:
            headers = dict(call_kwargs.get("headers") or {})
            headers.setdefault(_CSRF_HEADER, self._csrf_token)
            call_kwargs["headers"] = headers
        return await session.request(
            method, url, allow_redirects=False, timeout=timeout, **call_kwargs
        )

    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> aiohttp.ClientResponse:
        """Make an authenticated request, re-logging in if the session expired.

        Writes carry a CSRF token: every state-changing FrameIT endpoint this
        client touches (PATCH /api/frames/<id>, PATCH /api/settings, POST
        /api/settings/now-playing-token, the agent proxy, DELETE /api/posters/
        <id>) is CSRF-protected. Only the frame/agent machine-to-machine
        endpoints are exempt, and this client does not call those.
        """
        url = f"{self._base_url}{path}"
        timeout = kwargs.pop("timeout", aiohttp.ClientTimeout(total=10))
        unsafe = method.upper() not in _SAFE_METHODS

        if unsafe and self._csrf_token is None:
            # Nothing to sign the write with yet — log in first rather than
            # spending a guaranteed 400 to find that out.
            await self.login()

        try:
            resp = await self._send(method, url, timeout, kwargs)
            if resp.status in (302, 401, 403):
                _LOGGER.debug("Session expired, re-authenticating")
                await self.login()
                resp = await self._send(method, url, timeout, kwargs)
            elif unsafe and await self._is_csrf_rejection(resp):
                _LOGGER.debug("CSRF token rejected, re-authenticating")
                await self.login()
                resp = await self._send(method, url, timeout, kwargs)
            return resp
        except aiohttp.ClientError as exc:
            raise FrameITConnectionError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Agent — system info & display
    # ------------------------------------------------------------------

    async def get_system_info(self, frame_id: int) -> dict | None:
        """Return agent system info, or None if the agent is unreachable."""
        try:
            resp = await self._request(
                "GET",
                f"/api/frames/{frame_id}/agent/system/info",
                timeout=aiohttp.ClientTimeout(total=5),
            )
            if resp.status == 200:
                return await resp.json()
        except Exception:  # pylint: disable=broad-except
            pass
        return None

    async def get_display(self, frame_id: int) -> dict | None:
        """Return display state {on: bool}, or None if agent is unreachable."""
        try:
            resp = await self._request(
                "GET",
                f"/api/frames/{frame_id}/agent/display",
                timeout=aiohttp.ClientTimeout(total=5),
            )
            if resp.status == 200:
                return await resp.json()
        except Exception:  # pylint: disable=broad-except
            pass
        return None

    async def set_display(self, frame_id: int, on: bool) -> None:
        action = "on" if on else "off"
        await self._request(
            "POST",
            f"/api/frames/{frame_id}/agent/display/{action}",
        )

    async def reboot(self, frame_id: int) -> None:
        await self._request("POST", f"/api/frames/{frame_id}/agent/system/reboot")

    async def trigger_agent_update(self, frame_id: int) -> None:
        """Tell the agent to download and apply the latest version."""
        await self._request(
            "POST", f"/api/frames/{frame_id}/agent/system/agent-update"
        )

    # ------------------------------------------------------------------
    # Services
    # ------------------------------------------------------------------

    async def get_services(self, frame_id: int) -> dict | None:
        """Return {frameit-agent: bool, frameit-ui: bool}, or None if unreachable."""
        try:
            resp = await self._request(
                "GET",
                f"/api/frames/{frame_id}/agent/system/services",
                timeout=aiohttp.ClientTimeout(total=5),
            )
            if resp.status == 200:
                return await resp.json()
        except Exception:  # pylint: disable=broad-except
            pass
        return None

    async def restart_service(self, frame_id: int, name: str) -> None:
        await self._request(
            "POST",
            f"/api/frames/{frame_id}/agent/system/services/{name}/restart",
        )

    # ------------------------------------------------------------------
    # Agent version
    # ------------------------------------------------------------------

    async def get_server_agent_version(self) -> str | None:
        """Return the server's current agent version hash, or None on error."""
        try:
            resp = await self._request("GET", "/api/agent/version")
            if resp.status == 200:
                data = await resp.json()
                return data.get("version")
        except Exception:  # pylint: disable=broad-except
            pass
        return None


# The server gives an agent 30 s to answer. Actions wait slightly longer than
# that, so the server's own error arrives instead of our timeout.
_AGENT_ACTION_TIMEOUT = aiohttp.ClientTimeout(total=35)
# Reads are part of every poll, where one stuck agent holds up all frames.
_AGENT_READ_TIMEOUT = aiohttp.ClientTimeout(total=10)


class FrameITV2ApiClient(FrameITClient):
    """Async HTTP client for FrameIT v2.

    Every request carries an API token as a bearer credential. There is no
    session, so no cookies, no CSRF token and nothing to renew: a 401 means
    the token is wrong or was revoked, and only the user can fix that.
    """

    def __init__(self, base_url: str, api_token: str) -> None:
        super().__init__(base_url)
        self._api_token = api_token

    def _cookie_jar(self) -> aiohttp.abc.AbstractCookieJar:
        # Leaving it out would give the session a real one.
        return aiohttp.DummyCookieJar()

    async def login(self) -> None:
        """Check that this is a v2 server and that it accepts the token."""
        if not await _is_v2_server(self._ensure_session(), self._base_url):
            # A v1 server would answer the next request with a 401, which
            # would blame the token.
            raise FrameITNotV2Error(f"{self._base_url} is not a FrameIT v2 server")
        await self.get_frames()

    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> aiohttp.ClientResponse:
        """Make a request; anything but a 2xx answer raises.

        Redirects are not followed: the token is for this server only.
        """
        kwargs.setdefault("timeout", aiohttp.ClientTimeout(total=10))
        try:
            resp = await self._ensure_session().request(
                method,
                f"{self._base_url}{path}",
                headers={"Authorization": f"Bearer {self._api_token}"},
                allow_redirects=False,
                **kwargs,
            )
            # Read here, so a connection lost halfway is caught here as well.
            body = await resp.read()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise FrameITConnectionError(
                f"{method} {path} failed: {_reason(exc)}"
            ) from exc

        if resp.status == 401:
            raise FrameITAuthError(
                "FrameIT rejected the API token. Create a new one on the server "
                "and enter it in the integration options."
            )
        if not 200 <= resp.status < 300:
            raise FrameITConnectionError(
                _error_detail(body) or f"{method} {path}: HTTP {resp.status}"
            )
        return resp

    # ------------------------------------------------------------------
    # Agent
    # ------------------------------------------------------------------

    async def _agent_call(
        self,
        frame_id: int,
        method: str,
        params: dict | None = None,
        timeout: aiohttp.ClientTimeout = _AGENT_ACTION_TIMEOUT,
    ) -> dict:
        """Run an agent method through the server and return its result."""
        kwargs: dict[str, Any] = {"timeout": timeout}
        if params is not None:
            kwargs["json"] = params
        resp = await self._request(
            "POST", f"/api/frames/{frame_id}/agent/{method}", **kwargs
        )
        return (await resp.json())["result"]

    async def _agent_read(self, frame_id: int, method: str) -> dict | None:
        """The result of an agent method, or None if the agent gave none."""
        try:
            return await self._agent_call(
                frame_id, method, timeout=_AGENT_READ_TIMEOUT
            )
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.debug("%s on frame %s: %s", method, frame_id, exc)
            return None

    async def get_system_info(self, frame_id: int) -> dict | None:
        """Return agent system info, or None if the agent is unreachable."""
        return await self._agent_read(frame_id, "system.info")

    async def get_display(self, frame_id: int) -> dict | None:
        """Return display state {on: bool}, or None if agent is unreachable."""
        return await self._agent_read(frame_id, "display.status")

    async def get_services(self, frame_id: int) -> dict | None:
        """Return {frameit-agent: bool, frameit-ui: bool}, or None if unreachable."""
        return await self._agent_read(frame_id, "system.services")

    async def set_display(self, frame_id: int, on: bool) -> None:
        await self._agent_call(frame_id, "display.set", {"on": on})

    async def reboot(self, frame_id: int) -> None:
        await self._agent_call(frame_id, "system.reboot")

    async def trigger_agent_update(self, frame_id: int) -> None:
        """Update the agent to the build this server carries.

        No params: the server fills in the build for the agent's architecture.
        """
        await self._agent_call(frame_id, "agent.update")

    async def restart_service(self, frame_id: int, name: str) -> None:
        result = await self._agent_call(
            frame_id, "system.service_restart", {"name": name}
        )
        # systemctl failing is a successful call with "ok": false.
        if not result.get("ok"):
            raise FrameITConnectionError(
                f"Could not restart {name}: {result.get('output') or 'no reason given'}"
            )

    async def get_server_agent_version(self) -> str | None:
        """Return the agent version this server offers, or None.

        A server without agent builds says "unknown", which must not show up
        as an update to a version of that name.
        """
        try:
            resp = await self._request("GET", "/api/agents/releases/manifest")
            version = (await resp.json()).get("version")
        except Exception:  # pylint: disable=broad-except
            return None
        return None if version == "unknown" else version


def _error_detail(body: bytes) -> str | None:
    """The message in a v2 error response, ``{"detail": "..."}``."""
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) else None
