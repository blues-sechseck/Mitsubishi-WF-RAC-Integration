"""for button integration."""
# pylint: disable = too-few-public-methods

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MitsubishiWfRacConfigEntry
from .const import DOMAIN, SIGNAL_SET_ENERGY_TOTAL
from .coordinator import Device
from .entity import WfRacEntity
from .outdoor import OutdoorUnit, OutdoorUnitEntity, is_outdoor_unit_entry

# Read-only as far as the device is concerned: the coordinator does the
# polling, and nothing on this platform sends a request of its own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MitsubishiWfRacConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up button entries."""

    if is_outdoor_unit_entry(entry):
        unit: OutdoorUnit = entry.runtime_data.unit  # type: ignore[attr-defined]
        async_add_entities([OutdoorUnitEnergyTotalResetButton(unit)])
        return

    device: Device = entry.runtime_data.device

    entities: list[ButtonEntity] = []
    if device.airco.Electric is not None:
        entities.append(EnergyTotalResetButton(device))

    async_add_entities(entities)


# HACS only: it resets EnergyTotalSensor, so it goes wherever that goes.
class EnergyTotalResetButton(WfRacEntity, ButtonEntity):
    """Resets the accumulated Energy Usage Total back to zero.

    The unit's own counter cannot be written, so this only clears what the
    integration has added up - see EnergyTotalSensor in sensor.py. Reaches the
    sensor over SIGNAL_SET_ENERGY_TOTAL rather than holding a reference to it,
    since the two live on separately set up platforms.
    """

    _attr_translation_key = "reset_energy_total"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, device: Device) -> None:
        """Initialize the button."""
        super().__init__(device)
        self._attr_unique_id = (
            f"{DOMAIN}-{self.coordinator.airco_id_lower}-reset-energy-total"
        )

    async def async_press(self) -> None:
        """Handle the button press."""
        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_SET_ENERGY_TOTAL}_{self.coordinator.airco_id}",
            0.0,
        )

    def _mark_state_unknown(self) -> None:
        """A button carries no state, so there is nothing to drop."""

    def _update_state(self) -> None:
        """No state to reflect - the button has none."""


# HACS only: resets OutdoorUnitEnergyTotalSensor, so it goes wherever that goes.
class OutdoorUnitEnergyTotalResetButton(OutdoorUnitEntity, ButtonEntity):
    """Resets the outdoor unit's accumulated Energy Usage Total back to zero.

    Reaches the sensor over SIGNAL_SET_ENERGY_TOTAL keyed by the outdoor unit's
    entry id, rather than holding a reference to it, since the two live on
    separately set up platforms.
    """

    _attr_translation_key = "reset_energy_total"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, unit: OutdoorUnit) -> None:
        """Initialize the button."""
        super().__init__(unit, "reset-energy-total")

    async def async_press(self) -> None:
        """Handle the button press."""
        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_SET_ENERGY_TOTAL}_{self._unit.entry.entry_id}",
            0.0,
        )

    def _update_state(self) -> None:
        """No state to reflect - the button has none."""
