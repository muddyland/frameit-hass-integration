"""Config and options flows for FrameIT."""
from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .api import (
    FrameITApiClient,
    FrameITAuthError,
    FrameITClient,
    FrameITConnectionError,
    FrameITNeedsTokenError,
    FrameITNotV2Error,
    FrameITV2ApiClient,
)
from .const import (
    CONF_API_TOKEN,
    CONF_NOW_PLAYING_SOURCE,
    CONF_NOW_PLAYING_TOKEN,
    CONF_PASSWORD,
    CONF_URL,
    CONF_USERNAME,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_SECRET = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)

# One form for both versions, until FrameIT v1 is gone: the token is for v2,
# the username and password for v1.
STEP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): str,
        vol.Optional(CONF_API_TOKEN): _SECRET,
        vol.Optional(CONF_USERNAME): str,
        vol.Optional(CONF_PASSWORD): str,
    }
)

CONF_GENERATE_TOKEN = "generate_token"


async def _async_check_token(client: FrameITV2ApiClient) -> str | None:
    """Try an API token; the key of the error to show, or None if it works."""
    try:
        await client.login()
    except FrameITAuthError:
        return "invalid_token"
    except FrameITNotV2Error:
        return "not_v2"
    except FrameITConnectionError:
        return "cannot_connect"
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Unexpected error while checking the API token")
        return "unknown"
    return None


class FrameITConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for FrameIT."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,  # pylint: disable=unused-argument
    ) -> "FrameITOptionsFlow":
        # HA calls this positionally and the flow reads self.config_entry, so
        # the argument is part of the signature rather than something we use.
        return FrameITOptionsFlow()

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            url = user_input[CONF_URL]
            token = user_input.get(CONF_API_TOKEN, "").strip()
            if token:
                data = {CONF_URL: url, CONF_API_TOKEN: token}
                client = FrameITV2ApiClient(base_url=url, api_token=token)
                try:
                    error = await _async_check_token(client)
                finally:
                    await client.close()
            elif user_input.get(CONF_USERNAME) and user_input.get(CONF_PASSWORD):
                data = {
                    CONF_URL: url,
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
                error = await self._async_check_v1(data)
            else:
                error = "credentials_missing"

            if error:
                errors["base"] = error
            else:
                # Use the server URL as the unique ID so you can't add the
                # same server twice.
                await self.async_set_unique_id(url.rstrip("/"))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=url.rstrip("/"),
                    data=data,
                )

        return self.async_show_form(
            step_id="user",
            # Keeps what was typed when there is an error to correct.
            data_schema=self.add_suggested_values_to_schema(STEP_SCHEMA, user_input),
            errors=errors,
        )

    @staticmethod
    async def _async_check_v1(data: dict[str, str]) -> str | None:
        """Try a username and password; the error to show, or None."""
        client = FrameITApiClient(
            base_url=data[CONF_URL],
            username=data[CONF_USERNAME],
            password=data[CONF_PASSWORD],
        )
        try:
            await client.login()
        except FrameITAuthError:
            return "invalid_auth"
        except FrameITNeedsTokenError:
            return "token_required"
        except FrameITConnectionError:
            return "cannot_connect"
        except Exception:  # pylint: disable=broad-except
            return "unknown"
        finally:
            await client.close()
        return None


class FrameITOptionsFlow(config_entries.OptionsFlow):
    """Configure the API token, the now-playing source and its webhook token.

    Entering an API token is what moves an entry from FrameIT v1 to v2.

    These live in the config entry rather than in entities: the token is a
    credential, and a text entity would put it in plain sight on a dashboard
    and in the state machine's history.
    """

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        options = dict(self.config_entry.options)
        current_token = options.get(CONF_NOW_PLAYING_TOKEN, "")

        if user_input is not None:
            source = (user_input.get(CONF_NOW_PLAYING_SOURCE) or "").strip()
            token = (user_input.get(CONF_NOW_PLAYING_TOKEN) or "").strip()
            api_token = (user_input.get(CONF_API_TOKEN) or "").strip()

            client: FrameITClient | None = None
            if api_token:
                client = FrameITV2ApiClient(
                    base_url=self.config_entry.data[CONF_URL], api_token=api_token
                )
            try:
                if client and (error := await _async_check_token(client)):
                    errors["base"] = error
                elif user_input.get(CONF_GENERATE_TOKEN):
                    # Minting invalidates any token already issued, so only do
                    # it when the box is explicitly ticked, and last.
                    new_token = await self._async_mint_token(client)
                    if new_token is None:
                        errors["base"] = "token_failed"
                    else:
                        token = new_token
            finally:
                if client:
                    await client.close()

            if not errors:
                new_options = {
                    CONF_NOW_PLAYING_SOURCE: source,
                    CONF_NOW_PLAYING_TOKEN: token,
                }
                if api_token:
                    self._save_api_token(api_token, new_options)
                return self.async_create_entry(title="", data=new_options)
            current_token = token

        schema = vol.Schema(
            {
                # Suggested rather than defaulted: an EntitySelector will not
                # validate the empty string, so leaving it blank has to mean
                # "key absent" rather than "key set to nothing".
                vol.Optional(
                    CONF_NOW_PLAYING_SOURCE,
                    description={
                        "suggested_value": options.get(CONF_NOW_PLAYING_SOURCE, "")
                    },
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="media_player")
                ),
                vol.Optional(CONF_NOW_PLAYING_TOKEN, default=current_token): _SECRET,
                vol.Optional(CONF_GENERATE_TOKEN, default=False): bool,
                # Never filled in: blank means "leave it as it is".
                vol.Optional(CONF_API_TOKEN): _SECRET,
            }
        )

        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )

    @callback
    def _save_api_token(self, api_token: str, options: dict[str, str]) -> None:
        """Make this a v2 entry (or give it another token) and reload it.

        The v1 username and password go: v2 has no use for them, so there is
        no reason to keep an admin password around.
        """
        entry = self.config_entry
        # An entry that is set up reloads itself when it changes. One that
        # isn't has no listener, and is the usual case here: its server was
        # just upgraded. The options are saved in the same step, so that there
        # is one change and one reload.
        reloads_itself = bool(entry.update_listeners)
        self.hass.config_entries.async_update_entry(
            entry,
            data={CONF_URL: entry.data[CONF_URL], CONF_API_TOKEN: api_token},
            options=options,
        )
        if not reloads_itself:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)

    async def _async_mint_token(self, client: FrameITClient | None) -> str | None:
        """Ask the server for a fresh webhook token, or None if it could not.

        ``client`` is one with the API token just entered, if there is one: the
        entry's own can't sign in to a server that was upgraded.
        """
        if client is None:
            data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
            if not data:
                return None
            client = data["client"]
        try:
            return await client.create_now_playing_token()
        except Exception:  # pylint: disable=broad-except
            return None
