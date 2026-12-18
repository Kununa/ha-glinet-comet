"""Switch platform for the GL.iNet Comet integration."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import parsers
from .data import CometConfigEntry
from .api import CometApiClient, CometError
from .coordinator import CometDataUpdateCoordinator
from .entity import CometEntity, CometGpioEntity
from .gpio import async_setup_gpio_entities


def _set_jiggler_on(data: dict[str, Any], value: bool) -> None:
    """Optimistically set ``hid.jiggler.active`` (switched on) in coordinator state."""
    hid = data.setdefault("hid", {})
    jiggler = hid.get("jiggler")
    if not isinstance(jiggler, dict):
        jiggler = {}
        hid["jiggler"] = jiggler
    jiggler["active"] = value


def _set_hid_connected(data: dict[str, Any], value: bool) -> None:
    """Optimistically set ``hid.connected`` in coordinator state."""
    data.setdefault("hid", {})["connected"] = value


@dataclass(frozen=True, kw_only=True)
class CometSwitchDescription(SwitchEntityDescription):
    """Describes a GL.iNet Comet switch."""

    value_fn: Callable[[dict[str, Any]], bool | None] = lambda data: None
    turn_on_fn: Callable[[CometApiClient], Coroutine[Any, Any, None]]
    turn_off_fn: Callable[[CometApiClient], Coroutine[Any, Any, None]]
    # Applied to coordinator.data right after a successful write, then pushed via
    # coordinator.push_partial (applied to an empty dict to build the patch) -- needed for state the device doesn't push back over
    # the WebSocket event stream.
    optimistic_fn: Callable[[dict[str, Any], bool], None] | None = None
    # Extra availability check on coordinator data (e.g. the feature is off).
    available_fn: Callable[[dict[str, Any]], bool] | None = None


SWITCHES: tuple[CometSwitchDescription, ...] = (
    CometSwitchDescription(
        key="hid_jiggler",
        translation_key="hid_jiggler",
        value_fn=parsers.jiggler_on,
        available_fn=lambda data: parsers.jiggler_enabled(data) is not False,
        turn_on_fn=lambda client: client.set_hid_jiggler(True),
        turn_off_fn=lambda client: client.set_hid_jiggler(False),
        optimistic_fn=_set_jiggler_on,
    ),
    CometSwitchDescription(
        key="hid_connected",
        translation_key="hid_connected",
        value_fn=parsers.hid_connected,
        turn_on_fn=lambda client: client.set_hid_connected(True),
        turn_off_fn=lambda client: client.set_hid_connected(False),
        optimistic_fn=_set_hid_connected,
    ),
)

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CometConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GL.iNet Comet switches."""
    coordinator: CometDataUpdateCoordinator = entry.runtime_data.coordinator
    entities: list[SwitchEntity] = [
        CometSwitch(coordinator, entry, desc) for desc in SWITCHES
    ]
    entities.append(CometMsdConnectedSwitch(coordinator, entry))

    async_add_entities(entities)

    def _gpio_switch_factory(channel: str, config: object) -> SwitchEntity | None:
        if not isinstance(config, dict) or config.get("switch") is not True:
            return None
        return CometGpioSwitch(coordinator, entry, channel)

    async_setup_gpio_entities(
        entry, coordinator, async_add_entities, "outputs", _gpio_switch_factory
    )


class CometSwitch(CometEntity, SwitchEntity):
    """A GL.iNet Comet switch driven by a ``CometSwitchDescription``."""

    entity_description: CometSwitchDescription

    def __init__(
        self,
        coordinator: CometDataUpdateCoordinator,
        entry: CometConfigEntry,
        description: CometSwitchDescription,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, entry)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"

    @property
    def available(self) -> bool:
        """Also require the description's ``available_fn``, if any."""
        if not super().available:
            return False
        fn = self.entity_description.available_fn
        return fn is None or fn(self.coordinator.data or {})

    @property
    def is_on(self) -> bool | None:
        """Return the switch state."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        await self._set(False)

    async def _set(self, value: bool) -> None:
        """Issue the write, then apply the optimistic update if one is defined."""
        fn = (
            self.entity_description.turn_on_fn
            if value
            else self.entity_description.turn_off_fn
        )
        try:
            await fn(self.coordinator.client)
        except CometError as err:
            raise HomeAssistantError(str(err)) from err
        optimistic_fn = self.entity_description.optimistic_fn
        if optimistic_fn is not None and self.coordinator.data is not None:
            patch: dict[str, Any] = {}
            optimistic_fn(patch, value)
            for subsystem, sub_patch in patch.items():
                self.coordinator.push_partial(subsystem, sub_patch)


class CometMsdConnectedSwitch(CometEntity, SwitchEntity):
    """Switch to connect/disconnect the virtual mass-storage device.

    Unavailable whenever no MSD image is currently selected (the ``MSD Image``
    select entity must be used first).
    """

    _attr_translation_key = "msd_connected"

    def __init__(
        self,
        coordinator: CometDataUpdateCoordinator,
        entry: CometConfigEntry,
    ) -> None:
        """Initialize the MSD connected switch."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_msd_connected"

    @property
    def is_on(self) -> bool | None:
        """Return whether the virtual drive is connected to the target host."""
        if self.coordinator.data is None:
            return None
        return parsers.msd_connected(self.coordinator.data)

    @property
    def available(self) -> bool:
        """Return True only if the coordinator is available and an image is set."""
        if not super().available or self.coordinator.data is None:
            return False
        return bool(parsers.msd_image(self.coordinator.data))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Connect the virtual drive; refuses if no image is selected."""
        data = self.coordinator.data or {}
        if not parsers.msd_image(data):
            raise HomeAssistantError("Select an MSD image first")
        try:
            await self.coordinator.client.set_msd_connected(True)
        except CometError as err:
            raise HomeAssistantError(str(err)) from err
        if self.coordinator.data is not None:
            self.coordinator.push_partial("msd", {"drive": {"connected": True}})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disconnect the virtual drive."""
        try:
            await self.coordinator.client.set_msd_connected(False)
        except CometError as err:
            raise HomeAssistantError(str(err)) from err
        if self.coordinator.data is not None:
            self.coordinator.push_partial("msd", {"drive": {"connected": False}})


class CometGpioSwitch(CometGpioEntity, SwitchEntity):
    """A GPIO output channel exposed as a switch.

    No optimistic update -- the device pushes ``gpio`` WebSocket frames.
    """

    _attr_icon = "mdi:electric-switch"
    _gpio_kind = "outputs"
    _gpio_id_kind = "out"

    @property
    def is_on(self) -> bool | None:
        """Return the GPIO output state."""
        return self._channel_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch the GPIO output on."""
        try:
            await self.coordinator.client.gpio_switch(self._channel, True)
        except CometError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch the GPIO output off."""
        try:
            await self.coordinator.client.gpio_switch(self._channel, False)
        except CometError as err:
            raise HomeAssistantError(str(err)) from err
