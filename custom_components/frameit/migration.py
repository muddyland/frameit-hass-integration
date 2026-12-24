"""The repair issue for an entry that still has v1 credentials for a v2 server.

FrameIT v2 has no form login, so such an entry can't work until the user enters
an API token in the options.
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN


def _issue_id(entry: ConfigEntry) -> str:
    return f"v1_credentials_{entry.entry_id}"


@callback
def async_create_token_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The entry's server said that it is v2, and the entry has no API token."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="v1_credentials",
        translation_placeholders={"title": entry.title},
    )


@callback
def async_delete_token_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The entry works again (it was moved, or the server is back on v1) or is gone."""
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
