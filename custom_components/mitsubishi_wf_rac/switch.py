"""Silent operation, 3D auto, and registry cleanup for switches no longer created.

HACS only: core publishes no switch. Besides the silent operation and 3D auto
switches the platform drops two switches that earlier HACS releases created.
"""
# pylint: disable = too-few-public-methods

from __future__ import annotations

import logging

from pywfrac import SERVICE_DATA_CODE_BY_FIELD, AirconCommands

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MitsubishiWfRacConfigEntry
from .const import DOMAIN
from .coordinator import Device
from .entity import WfRacEntity

_LOGGER = logging.getLogger(__name__)
# Zero although this platform writes: the coordinator already serialises and
# spaces every request.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MitsubishiWfRacConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switch entries."""

    device: Device = entry.runtime_data.device

    entities: list[SwitchEntity] = []
    # Read and written through operation data, which a unit with a reduced
    # state block does not answer (#431).
    if not device.reduced_status_block:
        entities.append(SilentOperationSwitch(device))
    # Same Entrust capability gate as the 3d_auto swing modes in climate.py.
    if device.airco.Capabilities.entrust:
        entities.append(ThreeDAutoSwitch(device))

    _async_remove_self_clean_switch(hass, device)
    _async_remove_home_leave_mode_switch(hass, device)

    async_add_entities(entities)


class SilentOperationSwitch(WfRacEntity, SwitchEntity):
    """Silent operation, an outdoor-unit setting the unit keeps across power.

    The state is only ever what the unit reports in 0xDD: the IR remote can
    change it, and a state set there cannot always be cleared over the bus.
    Unavailable until the unit has answered, so a model without the code shows
    no switch rather than a guess.
    """

    _attr_translation_key = "silent_operation"
    _attr_entity_registry_enabled_default = False

    def __init__(self, device: Device) -> None:
        """Set up the switch and subscribe only while it is enabled."""
        super().__init__(device, context=SERVICE_DATA_CODE_BY_FIELD["SilentOperation"])
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-silent-operation"
        self._apply_state()

    @property
    def available(self) -> bool:
        """Wait for a real answer rather than guessing capability."""
        return super().available and self.coordinator.airco.SilentOperation is not None

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        self._attr_is_on = self.coordinator.airco.SilentOperation

    async def async_turn_on(self, **kwargs: object) -> None:
        """Switch silent operation on."""
        await self.coordinator.async_set_silent_operation(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Switch silent operation off."""
        await self.coordinator.async_set_silent_operation(False)


class ThreeDAutoSwitch(WfRacEntity, SwitchEntity):
    """3D auto on its own, the way the IR remote's 3D AUTO key toggles it.

    Only the Entrust flag is written. While it is set the unit keeps the vane
    positions it had before, and every command carries them from the last
    status, so clearing the flag alone brings both vanes back there. Picking a
    swing position on the climate entity leaves 3D auto as well, but has to
    name the new position. Verified on hardware for #461.
    """

    _attr_translation_key = "3d_auto"

    def __init__(self, device: Device) -> None:
        """Set up the switch."""
        super().__init__(device)
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-3d-auto"
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        self._attr_is_on = self.coordinator.airco.Entrust

    async def async_turn_on(self, **kwargs: object) -> None:
        """Start 3D auto."""
        await self.coordinator.async_queue_command({AirconCommands.Entrust: True})

    async def async_turn_off(self, **kwargs: object) -> None:
        """Leave 3D auto, back to the vane positions the unit kept."""
        await self.coordinator.async_queue_command({AirconCommands.Entrust: False})


def _async_remove_home_leave_mode_switch(hass: HomeAssistant, device: Device) -> None:
    """Drop the former Home Leave Mode switch from the entity registry.

    That switch only ever faked Home Leave mode by pushing the heat target
    below the unit's own threshold (Heat+10°C) - a one-directional guess with
    no way to express the unit's real Cool-side away target. Replaced by
    HomeLeaveModeSelect in select.py (off / away_cool / away_heat), backed by
    the same Vacant bit plus the now-live-verified Tag-248 HomeLeaveMode data.
    """
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "switch", DOMAIN, f"{DOMAIN}-{device.airco_id_lower}-home-leave-mode"
    )
    if entity_id:
        _LOGGER.debug("Removing obsolete home leave mode switch %s", entity_id)
        registry.async_remove(entity_id)


def _async_remove_self_clean_switch(hass: HomeAssistant, device: Device) -> None:
    """Drop the former Self Clean switch from the entity registry.

    The unit's real self-clean cycle can only be started locally via the IR
    remote - the WiFi module offers no way to trigger it, so the switch never
    did anything. Removing it here keeps it from lingering as an unavailable
    leftover in dashboards and automations.
    """
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "switch", DOMAIN, f"{DOMAIN}-{device.airco_id_lower}-self-clean"
    )
    if entity_id:
        _LOGGER.debug("Removing obsolete self clean switch %s", entity_id)
        registry.async_remove(entity_id)
