"""Update platform for the GL.iNet Comet integration.

Reports the installed/latest version and release notes, and installs the
latest release: download (progress polled), flash (``upgrade/start``, keeps
config, device reboots), then a background wait for the version to change.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import parsers
from .api import CometApiError, CometConnectionError, CometError
from .data import CometConfigEntry
from .coordinator import CometDataUpdateCoordinator
from .entity import CometEntity

_RELEASE_URL = "https://dl.gl-inet.com/"

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

# Module-level so tests can patch them.
DOWNLOAD_POLL_INTERVAL = 2.0  # seconds between download_info polls
DOWNLOAD_STALL_TIMEOUT = 60.0  # no growth for this long -> abort (nothing flashed yet)
WATCH_POLL_INTERVAL = 5.0  # seconds between installed_version checks
WATCH_TIMEOUT = 900.0  # wait up to 15 min for the new version after flashing


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CometConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the GL.iNet Comet firmware update entity."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities([CometFirmwareUpdate(coordinator, entry)])


class CometFirmwareUpdate(CometEntity, UpdateEntity):
    """Reports the Comet's installed/available firmware version."""

    _attr_translation_key = "firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _ws_backed = False
    _attr_title = "GL.iNet Comet firmware"
    _attr_release_url = _RELEASE_URL
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )

    def __init__(
        self,
        coordinator: CometDataUpdateCoordinator,
        entry: CometConfigEntry,
    ) -> None:
        """Initialize the firmware update entity."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_firmware"
        self._installing = False
        self._watch_task: asyncio.Task | None = None

    @property
    def in_progress(self) -> bool:
        """Installing (own flag: HA resets ``_attr_in_progress`` after install returns)."""
        return self._installing

    @property
    def available(self) -> bool:
        """Stay available while installing so the reboot doesn't hide progress."""
        return self._installing or super().available

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the background version watcher."""
        if self._watch_task is not None:
            self._watch_task.cancel()
            self._watch_task = None

    def _finish(self) -> None:
        self._installing = False
        self._attr_update_percentage = None
        self.async_write_ha_state()

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Download and flash the latest release (keeps config, reboots)."""
        if self._installing:
            raise HomeAssistantError("A firmware install is already in progress")
        # Same values HA shows; upgrade_compare's local_version goes stale after a flash.
        before = self.installed_version
        if before is None or self.latest_version == before:
            raise HomeAssistantError("Firmware is already up to date")
        client = self.coordinator.client
        self._installing = True
        self._attr_update_percentage = None
        self.async_write_ha_state()
        started = False
        try:
            await self._download(client)
            self._attr_update_percentage = None
            self.async_write_ha_state()
            try:
                await client.upgrade_start()
            except CometConnectionError:
                pass  # ambiguous: the device may already be rebooting
            except CometApiError as err:
                if err.status not in (502, 504):
                    raise
            started = True
        except CometError as err:
            raise HomeAssistantError(f"Firmware install failed: {err}") from err
        finally:
            if not started:  # failure or cancellation in the foreground part
                self._finish()
        self._watch_task = self.hass.async_create_background_task(
            self._async_watch(before), f"{self.entity_id} firmware install"
        )

    async def _download(self, client: Any) -> None:
        """Start the download and poll until complete, updating the percentage."""
        fallback_total = await client.upgrade_download()
        loop = asyncio.get_running_loop()
        last, last_growth = -1, loop.time()
        while True:
            await asyncio.sleep(DOWNLOAD_POLL_INTERVAL)
            try:
                info = await client.get_upgrade_download_info()
            except CometConnectionError:
                info = {}  # tolerated; counts toward the stall timeout
            size, total = info.get("size"), info.get("total_size")
            if isinstance(size, int) and not isinstance(size, bool):
                if not (isinstance(total, int) and not isinstance(total, bool) and total > 0):
                    total = fallback_total
                if size > last:
                    last, last_growth = size, loop.time()
                self._attr_update_percentage = min(100, size * 100 // total)
                self.async_write_ha_state()
                if size >= total:
                    return
            if loop.time() - last_growth > DOWNLOAD_STALL_TIMEOUT:
                raise CometApiError("Firmware download stalled", status=None)

    async def _async_watch(self, before: str | None) -> None:
        """Wait for the installed version to change (coordinator state only)."""
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + WATCH_TIMEOUT
            while self.installed_version == before:
                if loop.time() >= deadline:
                    _LOGGER.warning(
                        "Firmware version still %s after install; check the device",
                        before,
                    )
                    break
                await asyncio.sleep(WATCH_POLL_INTERVAL)
        except asyncio.CancelledError:
            self._installing = False  # entity is going away; no state write
            self._attr_update_percentage = None
            raise
        except Exception:  # never leave the entity stuck "installing"
            _LOGGER.exception("Firmware install tracking failed")
        self._watch_task = None
        self._finish()

    @property
    def installed_version(self) -> str | None:
        """Return the currently installed firmware version."""
        return parsers.firmware_version(self.coordinator.data or {})

    @property
    def latest_version(self) -> str | None:
        """Return the latest known firmware version.

        ``parsers.firmware_latest_version`` already falls back to the
        installed version when the server hasn't reported a newer one, so
        this is never ``None`` while ``installed_version`` is set.
        """
        return parsers.firmware_latest_version(self.coordinator.data or {})

    @property
    def release_summary(self) -> str | None:
        """Return the release notes for the available update, if any."""
        return parsers.firmware_release_notes(self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the available beta firmware version, if any."""
        beta = parsers.firmware_beta_version(self.coordinator.data or {})
        if beta is None:
            return None
        return {"beta_version": beta}
