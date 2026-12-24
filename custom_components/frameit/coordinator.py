"""DataUpdateCoordinator for FrameIT."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    FrameITAuthError,
    FrameITClient,
    FrameITConnectionError,
    FrameITNeedsTokenError,
)
from .const import DOMAIN, UPDATE_INTERVAL
from .frame import agent_connected
from .migration import async_create_token_issue, async_delete_token_issue

_LOGGER = logging.getLogger(__name__)


class FrameITCoordinator(DataUpdateCoordinator):
    """Polls the FrameIT server for all frame and agent data."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: FrameITClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        self.client = client

    async def _async_update_data(self) -> dict:
        try:
            frames = await self.client.get_frames()
        except FrameITAuthError as exc:
            raise UpdateFailed(str(exc)) from exc
        except FrameITConnectionError as exc:
            if isinstance(exc, FrameITNeedsTokenError):
                # Upgraded while Home Assistant was running.
                async_create_token_issue(self.hass, self.config_entry)
            raise UpdateFailed(f"Cannot connect to FrameIT: {exc}") from exc
        async_delete_token_issue(self.hass, self.config_entry)

        # Fetch agent info for all frames whose agent can be reached,
        # in parallel to keep the poll fast.
        agent_frames = [f for f in frames if agent_connected(f)]
        if agent_frames:
            results = await asyncio.gather(
                *[self._fetch_agent_info(f["id"]) for f in agent_frames],
                return_exceptions=True,
            )
            agent_info = {
                f["id"]: r
                for f, r in zip(agent_frames, results)
                if not isinstance(r, Exception)
            }
        else:
            agent_info = {}

        server_agent_version = await self.client.get_server_agent_version()

        try:
            posters = await self.client.get_posters()
            trailers = await self.client.get_trailers()
            settings = await self.client.get_settings()
        except Exception:  # pylint: disable=broad-except
            posters = []
            trailers = []
            settings = {}

        return {
            "frames": frames,
            "agent_info": agent_info,
            "server_agent_version": server_agent_version,
            "posters": posters,
            "trailers": trailers,
            "settings": settings,
        }

    async def _fetch_agent_info(self, frame_id: int) -> dict:
        system_info, display, services = await asyncio.gather(
            self.client.get_system_info(frame_id),
            self.client.get_display(frame_id),
            self.client.get_services(frame_id),
        )
        return {"system_info": system_info, "display": display, "services": services}
