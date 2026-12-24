"""FrameIT v2: the client, the config flow, moving an entry over, the entities."""
from __future__ import annotations

import copy
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.frameit.api import (
    FrameITApiClient,
    FrameITAuthError,
    FrameITConnectionError,
    FrameITNeedsTokenError,
    FrameITNotV2Error,
    FrameITV2ApiClient,
)
from custom_components.frameit.const import DOMAIN
from custom_components.frameit.now_playing import NowPlayingReporter
from tests.conftest import MOCK_PASSWORD, MOCK_USERNAME
from tests.fake_v2 import AGENT, API_TOKEN, NEW_AGENT_VERSION, FakeV2Server

ENTRY_ID = "v2_test_entry"
ISSUE = (DOMAIN, f"v1_credentials_{ENTRY_ID}")
OPTIONS = {"now_playing_source": "", "now_playing_token": "webhook-token"}


async def _start(aiohttp_server) -> FakeV2Server:
    fake = FakeV2Server()
    fake.url = str((await aiohttp_server(fake.app())).make_url("")).rstrip("/")
    return fake


@pytest.fixture
async def server(socket_enabled, aiohttp_server) -> FakeV2Server:
    return await _start(aiohttp_server)


@pytest.fixture
async def other_server(socket_enabled, aiohttp_server) -> FakeV2Server:
    return await _start(aiohttp_server)


@pytest.fixture
async def client(server):
    v2 = FrameITV2ApiClient(server.url, API_TOKEN)
    yield v2
    await v2.close()


def _v1_data(server) -> dict:
    return {"url": server.url, "username": MOCK_USERNAME, "password": MOCK_PASSWORD}


def _v2_data(server) -> dict:
    return {"url": server.url, "api_token": API_TOKEN}


async def _setup(hass: HomeAssistant, data: dict, **kwargs) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=data, entry_id=ENTRY_ID, title="FrameIT", **kwargs
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(ENTRY_ID)
    await hass.async_block_till_done()
    return entry


async def _poll(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done(wait_background_tasks=True)


def _issue(hass: HomeAssistant):
    return ir.async_get(hass).async_get_issue(*ISSUE)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


async def test_every_request_has_the_token_and_no_cookie_or_csrf(client, server):
    await client.login()
    await client.get_frames()
    await client.update_frame(1, {"rotation": 90})
    await client.set_display(1, on=False)

    api = [r for r in server.requests if r[1] != "/api/healthz"]
    assert len(api) == 4
    for _, path, headers, _ in api:
        assert headers["Authorization"] == f"Bearer {API_TOKEN}", path
        assert "Cookie" not in headers, path
        assert "X-CSRF-Token" not in headers, path


async def test_the_token_is_not_sent_to_healthz(client, server):
    """That one runs before we know what we are talking to."""
    await client.login()
    assert "Authorization" not in server.requests[0][2]


@pytest.mark.parametrize(
    ("call", "args", "method", "body", "result"),
    [
        ("get_system_info", (), "system.info", None, "system.info"),
        ("get_display", (), "display.status", None, "display.status"),
        ("get_services", (), "system.services", None, "system.services"),
        ("set_display", (True,), "display.set", {"on": True}, None),
        ("set_display", (False,), "display.set", {"on": False}, None),
        ("reboot", (), "system.reboot", None, None),
        ("trigger_agent_update", (), "agent.update", None, None),
        (
            "restart_service",
            ("frameit-ui",),
            "system.service_restart",
            {"name": "frameit-ui"},
            None,
        ),
    ],
)
async def test_agent_calls(client, server, call, args, method, body, result):
    got = await getattr(client, call)(1, *args)
    assert server.sent("POST", f"/api/frames/1/agent/{method}") == [body]
    assert len(server.requests) == 1
    assert got == (server.results[result] if result else None)


async def test_agent_version_comes_from_the_manifest(client, server):
    server.manifest_version = NEW_AGENT_VERSION
    assert await client.get_server_agent_version() == NEW_AGENT_VERSION


async def test_a_server_without_agent_builds_offers_no_version(client, server):
    server.manifest_version = "unknown"
    assert await client.get_server_agent_version() is None


async def test_reading_from_an_offline_agent_gives_none(client):
    assert await client.get_system_info(2) is None


async def test_an_action_on_an_offline_agent_raises_the_servers_reason(client):
    with pytest.raises(FrameITConnectionError, match="^agent offline$"):
        await client.reboot(2)


async def test_a_restart_that_failed_on_the_pi_raises(client, server):
    server.results["system.service_restart"] = {"ok": False, "output": "no such unit"}
    with pytest.raises(FrameITConnectionError, match="no such unit"):
        await client.restart_service(1, "frameit-ui")


async def test_a_rejected_token_raises(client, server):
    server.token = "another"
    with pytest.raises(FrameITAuthError):
        await client.login()


@pytest.mark.parametrize("api", [None, 1])
async def test_login_refuses_a_server_that_is_not_v2(client, server, api):
    server.api = api
    with pytest.raises(FrameITNotV2Error):
        await client.login()
    assert len(server.requests) == 1, "the token must not be sent"


@pytest.mark.parametrize("path", ["/api/healthz", "/api/frames"])
async def test_redirects_are_not_followed(client, server, other_server, path):
    """The token is for the configured server only.

    The target is a working v2 server: with one that can't be reached, following
    the redirect would end in a FrameITConnectionError too.
    """
    server.redirects[path] = f"{other_server.url}{path}"
    with pytest.raises(FrameITConnectionError):
        await client.login()
    assert server.requests[-1][1] == path, "failed before the redirect"
    assert other_server.requests == []


async def test_an_error_message_never_contains_the_token(client):
    """repr() of aiohttp's response errors includes the request headers."""
    request = aiohttp.RequestInfo(
        "http://x/", "GET", {"Authorization": f"Bearer {API_TOKEN}"}, "http://x/"
    )
    error = aiohttp.ClientResponseError(request, (), status=400, message="bad")
    assert API_TOKEN in repr(error)
    session = client._ensure_session()
    with (
        patch.object(session, "request", AsyncMock(side_effect=error)),
        pytest.raises(FrameITConnectionError) as raised,
    ):
        await client.get_frames()
    assert API_TOKEN not in str(raised.value)


async def test_a_timeout_is_a_connection_error(client):
    session = client._ensure_session()
    with (
        patch.object(session, "request", AsyncMock(side_effect=TimeoutError)),
        pytest.raises(FrameITConnectionError, match="TimeoutError"),
    ):
        await client.get_frames()


@pytest.mark.parametrize("call", ["get_system_info", "get_display", "get_services"])
async def test_reading_from_an_agent_gives_up_early(client, call):
    """Reads are part of every poll, where one stuck agent holds up all frames."""
    session = client._ensure_session()
    with patch.object(session, "request", wraps=session.request) as request:
        assert await getattr(client, call)(1) is not None
    assert request.call_args.kwargs["timeout"].total == 10


async def test_now_playing_uses_its_own_token(client, server):
    await client.post_now_playing("webhook-token", "playing", title="Alien")
    [(method, path, headers, body)] = server.requests
    assert (method, path) == ("POST", "/api/now-playing")
    assert headers["Authorization"] == "Bearer webhook-token"
    assert b"Alien" in body


def _now_playing_times_out(waiting_for: str):
    """Make the now-playing POST run into its timeout, and no other request.

    That timeout covers the whole exchange, so it can also strike when the
    status line is already there and the rest of the answer is not.
    """
    owner, name = {
        "answer": (aiohttp.ClientSession, "post"),
        "body": (aiohttp.ClientResponse, "read"),
    }[waiting_for]
    original = getattr(owner, name)

    async def _call(self, *args, **kwargs):
        url = args[0] if waiting_for == "answer" else self.url
        if str(url).endswith("/api/now-playing"):
            raise TimeoutError
        return await original(self, *args, **kwargs)

    return patch.object(owner, name, _call)


@pytest.mark.parametrize("waiting_for", ["answer", "body"])
async def test_a_now_playing_timeout_is_a_connection_error(client, waiting_for):
    with (
        _now_playing_times_out(waiting_for),
        pytest.raises(FrameITConnectionError, match="TimeoutError"),
    ):
        await client.post_now_playing("webhook-token", "playing")


async def test_now_playing_redirects_are_not_followed(client, server, other_server):
    path = "/api/now-playing"
    server.redirects[path] = f"{other_server.url}{path}"
    with pytest.raises(FrameITConnectionError, match="HTTP 301"):
        await client.post_now_playing("webhook-token", "playing", title="Alien")
    assert other_server.requests == []


async def test_the_v1_client_recognises_a_v2_server(server):
    v1 = FrameITApiClient(server.url, MOCK_USERNAME, MOCK_PASSWORD)
    try:
        with pytest.raises(FrameITNeedsTokenError):
            await v1.login()
    finally:
        await v1.close()
    assert "POST" not in {r[0] for r in server.requests}, "the password was sent"


# ---------------------------------------------------------------------------
# Config flow
# ---------------------------------------------------------------------------


async def _submit(hass: HomeAssistant, user_input: dict):
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], user_input)
    await hass.async_block_till_done()
    return result


async def test_config_flow_with_a_token(hass: HomeAssistant, server):
    result = await _submit(hass, {"url": server.url, "api_token": f" {API_TOKEN}\n"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"] == _v2_data(server)
    assert result["result"].state is ConfigEntryState.LOADED


async def test_config_flow_with_both_stores_only_the_token(hass: HomeAssistant, server):
    result = await _submit(hass, {**_v1_data(server), "api_token": API_TOKEN})
    assert result["data"] == _v2_data(server)


@pytest.mark.parametrize(
    ("server_has", "user_input", "error"),
    [
        ({"token": "another"}, {"api_token": API_TOKEN}, "invalid_token"),
        ({"api": None}, {"api_token": API_TOKEN}, "not_v2"),
        (
            {"redirects": {"/api/healthz": "https://x/"}},
            {"api_token": API_TOKEN},
            "cannot_connect",
        ),
        ({}, {"username": "admin", "password": "secret"}, "token_required"),
        ({}, {}, "credentials_missing"),
        ({}, {"username": "admin"}, "credentials_missing"),
    ],
)
async def test_config_flow_errors(
    hass: HomeAssistant, server, server_has, user_input, error
):
    for key, value in server_has.items():
        setattr(server, key, value)
    result = await _submit(hass, {"url": server.url, **user_input})
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_config_flow_with_a_token_and_no_server(hass: HomeAssistant, socket_enabled):
    result = await _submit(hass, {"url": "http://127.0.0.1:1", "api_token": API_TOKEN})
    assert result["errors"] == {"base": "cannot_connect"}


# ---------------------------------------------------------------------------
# The repair issue, and moving an entry from v1 to v2
# ---------------------------------------------------------------------------


async def _enter_token(hass: HomeAssistant, **user_input):
    flow = await hass.config_entries.options.async_init(ENTRY_ID)
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"api_token": API_TOKEN, **user_input}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def test_v1_entry_on_a_v2_server_raises_an_issue(hass: HomeAssistant, server):
    entry = await _setup(hass, _v1_data(server))
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = _issue(hass)
    assert issue.translation_key == "v1_credentials"
    assert issue.translation_placeholders == {"title": "FrameIT"}


async def test_an_unreachable_server_raises_no_issue(hass: HomeAssistant, socket_enabled):
    entry = await _setup(
        hass, {"url": "http://127.0.0.1:1", "username": "admin", "password": "x"}
    )
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _issue(hass) is None


async def test_a_server_upgraded_while_running_raises_the_issue(
    hass: HomeAssistant, mock_client
):
    with patch("custom_components.frameit.FrameITApiClient", return_value=mock_client):
        await _setup(hass, {"url": "http://x", "username": "admin", "password": "x"})
    assert _issue(hass) is None

    mock_client.get_frames.side_effect = FrameITNeedsTokenError("v2")
    await _poll(hass)
    assert _issue(hass) is not None

    # Rolled back to v1: nothing left to do for the user.
    mock_client.get_frames.side_effect = None
    await _poll(hass)
    assert _issue(hass) is None


async def test_entering_a_token_moves_the_entry_to_v2(hass: HomeAssistant, server):
    entry = await _setup(hass, _v1_data(server), options=OPTIONS)
    result = await _enter_token(hass, now_playing_token="webhook-token")

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == _v2_data(server), "the admin password must be gone"
    assert dict(entry.options) == OPTIONS
    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass) is None
    assert hass.states.get("sensor.hall_cpu").state == "12.5"


async def test_moving_a_loaded_entry_reloads_it_once(
    hass: HomeAssistant, server, mock_client
):
    """Between the server's upgrade and the restart the v1 entry is still loaded."""
    with patch("custom_components.frameit.FrameITApiClient", return_value=mock_client):
        entry = await _setup(hass, _v1_data(server))
    assert entry.state is ConfigEntryState.LOADED

    await _enter_token(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.data) == _v2_data(server)
    healthz = [r for r in server.requests if r[1] == "/api/healthz"]
    assert len(healthz) == 2, "one check in the form, one setup"


async def test_moving_and_minting_a_webhook_token_in_one_go(hass: HomeAssistant, server):
    entry = await _setup(hass, _v1_data(server))
    await _enter_token(hass, generate_token=True)
    assert entry.options["now_playing_token"] == "minted-by-v2"
    assert entry.state is ConfigEntryState.LOADED


async def test_a_wrong_token_changes_nothing(hass: HomeAssistant, server):
    entry = await _setup(hass, _v1_data(server))
    server.token = "another"
    result = await _enter_token(hass, generate_token=True)
    assert result["errors"] == {"base": "invalid_token"}
    assert dict(entry.data) == _v1_data(server)
    assert _issue(hass) is not None
    assert not server.sent("POST", "/api/settings/now-playing-token")


async def test_leaving_the_token_blank_keeps_it(hass: HomeAssistant, server):
    entry = await _setup(hass, _v2_data(server))
    flow = await hass.config_entries.options.async_init(ENTRY_ID)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"now_playing_token": "pasted"}
    )
    await hass.async_block_till_done()
    assert dict(entry.data) == _v2_data(server)
    assert entry.options["now_playing_token"] == "pasted"


async def test_removing_the_entry_removes_the_issue(hass: HomeAssistant, server):
    await _setup(hass, _v1_data(server))
    assert _issue(hass) is not None
    await hass.config_entries.async_remove(ENTRY_ID)
    assert _issue(hass) is None


async def test_moving_drops_the_ip_sensor_and_keeps_the_rest(
    hass: HomeAssistant, server
):
    entry = MockConfigEntry(domain=DOMAIN, data=_v2_data(server), entry_id=ENTRY_ID)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for key in ("ip", "cpu_percent"):
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{ENTRY_ID}_1_{key}",
            config_entry=entry,
            suggested_object_id=f"renamed_{key}",
        )
    await hass.config_entries.async_setup(ENTRY_ID)
    await hass.async_block_till_done()

    assert registry.async_get("sensor.renamed_ip") is None
    assert hass.states.get("sensor.renamed_cpu_percent").state == "12.5"


# ---------------------------------------------------------------------------
# Entities
# ---------------------------------------------------------------------------


async def test_entities_of_a_connected_frame(hass: HomeAssistant, server):
    await _setup(hass, _v2_data(server))
    assert hass.states.get("sensor.hall_ram").state == "40.0"
    assert hass.states.get("sensor.hall_cpu_temperature").state == "unknown"
    assert hass.states.get("switch.hall_display").state == "on"
    assert hass.states.get("switch.hall_ui_service").state == "off"
    assert hass.states.get("update.hall_agent").state == "off"
    assert hass.states.get("sensor.hall_ip_address") is None


async def test_a_frame_without_name_and_agent(hass: HomeAssistant, server):
    await _setup(hass, _v2_data(server))
    assert hass.states.get("button.frame_3_next").state == "unknown"
    assert hass.states.get("select.frame_3_content_mode").state == "pool"
    for entity_id in (
        "sensor.frame_3_cpu",
        "switch.frame_3_display",
        "button.frame_3_reboot",
        "update.frame_3_agent",
    ):
        assert hass.states.get(entity_id) is None, entity_id


async def test_a_nameless_frame_is_called_after_its_pi(hass: HomeAssistant, server):
    server.frames[0]["name"] = None
    await _setup(hass, _v2_data(server))
    assert hass.states.get("sensor.pi_hall_cpu") is not None


async def test_a_frame_whose_agent_is_offline(hass: HomeAssistant, server):
    await _setup(hass, _v2_data(server))
    for entity_id in (
        "sensor.attic_cpu",
        "switch.attic_display",
        "switch.attic_ui_service",
        "button.attic_reboot",
    ):
        assert hass.states.get(entity_id).state == "unavailable", entity_id
    assert hass.states.get("button.attic_next").state == "unknown"
    assert hass.states.get("sensor.frameit_server_online_agents").state == "1"
    assert not [r for r in server.requests if r[1].startswith("/api/frames/2/agent")]


async def test_update_between_two_builds_of_one_version(hass: HomeAssistant, server):
    """0.1.0+aaaaaaa and 0.1.0+bbbbbbb are equal to semver, but not to us."""
    server.manifest_version = NEW_AGENT_VERSION
    await _setup(hass, _v2_data(server))
    assert hass.states.get("update.hall_agent").state == "on"
    await hass.services.async_call(
        "update", "install", {"entity_id": "update.hall_agent"}, blocking=True
    )
    assert server.sent("POST", "/api/frames/1/agent/agent.update") == [None]


async def test_a_failed_action_tells_the_user_why(hass: HomeAssistant, server):
    await _setup(hass, _v2_data(server))
    server.frames[0]["agent"]["connected"] = False
    with pytest.raises(HomeAssistantError, match="agent offline"):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.hall_reboot"}, blocking=True
        )


async def test_entities_appear_when_an_agent_is_enrolled(hass: HomeAssistant, server):
    """After an upgrade to v2 no frame has one until the installer has run."""
    for frame in server.frames:
        frame["agent"] = None
    await _setup(hass, _v2_data(server))
    assert hass.states.get("switch.hall_display") is None

    server.frames[0]["agent"] = copy.deepcopy(AGENT)
    await _poll(hass)
    assert hass.states.get("switch.hall_display").state == "on"


async def test_an_agent_enrolled_during_the_setup_gets_its_entities(
    hass: HomeAssistant, server
):
    """The platforms are done by then, and only a reload adds entities."""
    for frame in server.frames:
        frame["agent"] = None
    original = NowPlayingReporter.async_start

    async def _start(self) -> None:
        await original(self)
        server.frames[0]["agent"] = copy.deepcopy(AGENT)
        await hass.data[DOMAIN][ENTRY_ID]["coordinator"].async_refresh()

    with patch.object(NowPlayingReporter, "async_start", _start):
        entry = await _setup(hass, _v2_data(server))
        await _poll(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("switch.hall_display") is not None
    healthz = [r for r in server.requests if r[1] == "/api/healthz"]
    assert len(healthz) == 2, "the setup and one reload"


async def test_an_agent_going_offline_does_not_reload(hass: HomeAssistant, server):
    await _setup(hass, _v2_data(server))
    server.frames[0]["agent"]["connected"] = False
    server.frames.pop()
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _poll(hass)
    assert hass.states.get("switch.hall_display").state == "unavailable"
    reload.assert_not_called()


async def test_a_revoked_token_makes_entities_unavailable(hass: HomeAssistant, server):
    entry = await _setup(hass, _v2_data(server))
    server.token = "another"
    await _poll(hass)
    assert hass.states.get("select.hall_content_mode").state == "unavailable"
    assert _issue(hass) is None, "that one is for v1 credentials"

    await hass.config_entries.async_reload(ENTRY_ID)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "API token" in entry.reason


@pytest.mark.parametrize("waiting_for", ["answer", "body"])
async def test_a_now_playing_timeout_does_not_fail_the_setup(
    hass: HomeAssistant, server, caplog, waiting_for
):
    """The first report is part of the setup, after the platforms are in place."""
    hass.states.async_set("media_player.x", "playing", {"media_title": "Alien"})
    options = {**OPTIONS, "now_playing_source": "media_player.x"}
    with _now_playing_times_out(waiting_for):
        entry = await _setup(hass, _v2_data(server), options=options)
    assert entry.state is ConfigEntryState.LOADED
    assert "Could not report now-playing to FrameIT: TimeoutError" in caplog.text

    # The next change on the player is reported as usual.
    server.requests.clear()
    hass.states.async_set("media_player.x", "playing", {"media_title": "Aliens"})
    await hass.async_block_till_done()
    [body] = server.sent("POST", "/api/now-playing")
    assert b"Aliens" in body


@pytest.mark.parametrize(
    ("status", "content_type", "body", "logged"),
    [
        (200, "text/html", b"<html>", "did not answer with JSON"),
        (200, "application/json", b"<html>", "did not answer with JSON"),
        (502, "text/html", b"err\xe9ur", "HTTP 502"),
    ],
)
async def test_an_undecodable_now_playing_answer_does_not_fail_the_setup(
    hass: HomeAssistant, server, caplog, status, content_type, body, logged
):
    """What a reverse proxy can send in FrameIT's place."""
    server.now_playing = {"status": status, "content_type": content_type, "body": body}
    hass.states.async_set("media_player.x", "playing", {"media_title": "Alien"})
    options = {**OPTIONS, "now_playing_source": "media_player.x"}
    entry = await _setup(hass, _v2_data(server), options=options)
    assert entry.state is ConfigEntryState.LOADED
    [warning] = [
        message
        for message in caplog.messages
        if "Could not report now-playing to FrameIT" in message
    ]
    assert logged in warning
    assert "webhook-token" not in caplog.text


@pytest.mark.parametrize("content_type", ["text/html", "application/json"])
async def test_an_undecodable_frames_answer_is_retried(
    hass: HomeAssistant, server, caplog, content_type
):
    """A reverse proxy that lets only the health check through."""
    server.frames_answer = {"body": b"<html>", "content_type": content_type}
    entry = await _setup(hass, _v2_data(server))
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "did not answer with JSON" in entry.reason
    assert API_TOKEN not in caplog.text
