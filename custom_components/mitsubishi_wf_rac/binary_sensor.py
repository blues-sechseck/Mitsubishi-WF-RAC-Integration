"""for binary sensor integration."""
# pylint: disable = too-few-public-methods

from __future__ import annotations

from pywfrac import SERVICE_DATA_INDOOR_COIL_RAW, defrost_detected, describe_error_code

# HA 2026.10 keeps BinarySensorDeviceClass in binary_sensor.const without an
# explicit re-export; that module does not exist on the floor in hacs.json.
from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined]
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MitsubishiWfRacConfigEntry
from .const import DOMAIN
from .coordinator import Device
from .entity import WfRacEntity
from .outdoor import (
    OutdoorUnit,
    OutdoorUnitEntity,
    is_outdoor_unit_entry,
    membership_signal,
    waiting_for_outdoor_unit,
)

# Read-only as far as the device is concerned: the coordinator does the
# polling, and nothing on this platform sends a request of its own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MitsubishiWfRacConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensor entries."""

    if is_outdoor_unit_entry(entry):
        unit: OutdoorUnit = entry.runtime_data.unit  # type: ignore[attr-defined]
        async_add_entities([OutdoorUnitDefrostBinarySensor(unit)])
        return

    device: Device = entry.runtime_data.device

    entities: list[BinarySensorEntity] = [
        ProblemBinarySensor(device),
        ExternalControlBinarySensor(device),
    ]
    # The flags behind these three are zero on a unit with a reduced state
    # block and its operation data never arrives (#431).
    if not device.reduced_status_block:
        entities += [
            CompressorBinarySensor(device),
            ExternalTemperatureActiveBinarySensor(device),
            DefrostBinarySensor(device),
        ]
    # Occupancy ("vacant") detection is only reported by units whose capability
    # table has VacantProperty=true - includes ZT-2025 (raw=3), which the
    # wire-protocol ModelNr grouping alone would miss (see capabilities.py).
    if device.airco.Capabilities.vacant_property:
        entities.append(OccupancyBinarySensor(device))

    async_add_entities(entities)

    if not device.reduced_status_block:
        _add_waiting_sensor_once_shared(hass, entry, device, async_add_entities)


def _shares_outdoor_unit(device: Device) -> bool:
    """Whether the unit belongs to an outdoor unit with several indoor units."""
    unit = device.outdoor_unit
    return unit is not None and len(unit.members) >= 2


@callback
def _add_waiting_sensor_once_shared(
    hass: HomeAssistant,
    entry: MitsubishiWfRacConfigEntry,
    device: Device,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the waiting sensor as soon as the unit shares an outdoor unit.

    Units without one, or on a single-split, never get it. The outdoor unit
    attaches after the module's platforms are set up, and members can be
    added later, so this follows the membership signal until the entity
    exists. A later shrink is handled by the entity being unavailable.
    """
    unsub: CALLBACK_TYPE | None = None

    @callback
    def _check() -> None:
        nonlocal unsub
        if not _shares_outdoor_unit(device):
            return
        if unsub is not None:
            unsub()
            unsub = None
        async_add_entities([WaitingForOutdoorUnitBinarySensor(device)])

    if _shares_outdoor_unit(device):
        _check()
        return
    unsub = async_dispatcher_connect(hass, membership_signal(device.entry_id), _check)
    entry.async_on_unload(unsub)


class ProblemBinarySensor(WfRacEntity, BinarySensorEntity):
    """Reports whether the unit currently has an error code."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "problem"

    def __init__(self, device: Device) -> None:
        """Initialize the binary sensor."""
        super().__init__(device)
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-problem"
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None
        # The code goes with the state. Left behind it would keep answering
        # state_attr() with the last fault this entity read, while the entity
        # itself says it does not know.
        self._attr_extra_state_attributes = {}

    def _update_state(self) -> None:
        code = self.coordinator.airco.ErrorCode
        self._attr_is_on = code != "00"
        attrs: dict[str, str] = {"error_code": code}
        # No key at all, rather than a guessed or empty value, for codes
        # describe_error_code() does not recognize. An M<n> code reads as a
        # problem too, though it is a protective stop the unit recovered from:
        # narrowing that would change what existing automations see.
        description = describe_error_code(code)
        if description is not None:
            attrs["error_description"] = description
        self._attr_extra_state_attributes = attrs


class CompressorBinarySensor(WfRacEntity, BinarySensorEntity):
    """Reports whether *this* indoor unit is calling for the compressor.

    The flag is content[9] & 0x02, as opposed to just being powered on - see
    rac_parser.py. On a multi-split the shared compressor can keep running for
    a sibling unit while this reads off, so it is demand, not compressor state.
    """

    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_translation_key = "compressor"

    def __init__(self, device: Device) -> None:
        """Initialize the binary sensor."""
        super().__init__(device)
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-compressor"
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        self._attr_is_on = self.coordinator.airco.CompressorRunning


class WaitingForOutdoorUnitBinarySensor(WfRacEntity, BinarySensorEntity):
    """On while the shared outdoor unit runs the other way for a sibling.

    A multi-split serves one direction at a time. A unit set to the other
    direction is powered on but held back - its compressor-demand bit is off
    while the outdoor unit runs the opposite way (see waiting_for_outdoor_unit).
    Off without a conflict. Only created for a unit whose outdoor unit has two
    or more indoor units, and unavailable again if it drops below that.
    """

    _attr_translation_key = "waiting_for_outdoor_unit"

    def __init__(self, device: Device) -> None:
        """Initialize the binary sensor."""
        super().__init__(device)
        self._attr_unique_id = (
            f"{DOMAIN}-{device.airco_id_lower}-waiting-for-outdoor-unit"
        )
        self._unit_unsub: CALLBACK_TYPE | None = None
        self._apply_state()

    @property
    def available(self) -> bool:
        """Only an indoor unit that shares its outdoor unit can tell."""
        return super().available and _shares_outdoor_unit(self.coordinator)

    async def async_added_to_hass(self) -> None:
        """Re-read when a sibling changes the outdoor unit's direction."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                membership_signal(self.coordinator.entry_id),
                self._async_follow_outdoor_unit,
            )
        )
        self.async_on_remove(self._stop_following)
        if self.coordinator.outdoor_unit is not None:
            self._async_follow_outdoor_unit()

    @callback
    def _async_follow_outdoor_unit(self) -> None:
        self._stop_following()
        if (unit := self.coordinator.outdoor_unit) is not None:
            self._unit_unsub = unit.async_add_listener(self._handle_coordinator_update)
        self._handle_coordinator_update()

    @callback
    def _stop_following(self) -> None:
        if self._unit_unsub is not None:
            self._unit_unsub()
            self._unit_unsub = None

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        self._attr_is_on = waiting_for_outdoor_unit(self.coordinator)


class ExternalControlBinarySensor(WfRacEntity, BinarySensorEntity):
    """On while another client is using the unit and this integration holds back.

    The unit grants whoever wrote last 60 seconds of exclusive write access,
    so the operation-data request - itself a write - is paused while someone
    else is active (see Device.foreign_activity). Without this entity the
    only visible effect would be the operation-data sensors going unknown,
    with nothing to explain why.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "external_control"

    def __init__(self, device: Device) -> None:
        """Initialize the binary sensor."""
        super().__init__(device)
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-external-control"
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        self._attr_is_on = self.coordinator.foreign_activity


class ExternalTemperatureActiveBinarySensor(WfRacEntity, BinarySensorEntity):
    """Reports whether the unit is regulating on a temperature we supplied.

    Armed is not the same as in effect: nothing is written while the unit is
    off or in fan_only (see is_external_temperature_mode), and after a restart
    the value waits for the next outgoing frame.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "external_temperature_active"

    def __init__(self, device: Device) -> None:
        """Initialize the binary sensor."""
        super().__init__(device)
        self._attr_unique_id = (
            f"{DOMAIN}-{device.airco_id_lower}-external-temperature-active"
        )
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        self._attr_is_on = self.coordinator.external_temperature_applied
        # Which source the armed value comes from: main, fallback or none.
        self._attr_extra_state_attributes = {
            "source": self.coordinator.external_temperature_active_source
        }


class OccupancyBinarySensor(WfRacEntity, BinarySensorEntity):
    """Reports the occupancy state of the unit (VacantProperty-capable models only)."""

    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY
    _attr_translation_key = "occupancy"

    def __init__(self, device: Device) -> None:
        """Initialize the binary sensor."""
        super().__init__(device)
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-occupancy"
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        # Vacant == True means nobody is present.
        self._attr_is_on = not self.coordinator.airco.Vacant


class DefrostBinarySensor(WfRacEntity, BinarySensorEntity):
    """Whether the unit is in a reverse-cycle defrost.

    Judged while heating from the status byte bit that flags a defrost; the
    indoor coil thermistor is the fallback when the unit gives no status byte
    (see defrost_detected()). In a defrost the coil turns into the evaporator
    and its reading collapses, but 2-3 minutes after the bit and it stays cold
    for about a minute after the end. Unknown while the unit is off or neither
    signal is available. The coil code is the one this sensor requests.
    """

    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "defrost"

    def __init__(self, device: Device) -> None:
        """Initialize the binary sensor."""
        super().__init__(device, context=SERVICE_DATA_INDOOR_COIL_RAW)
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-defrost"
        self._apply_state()

    @property
    def available(self) -> bool:
        """Unavailable on a unit that does not answer operation data at all."""
        return super().available and self.coordinator.service_data_supported

    def _mark_state_unknown(self) -> None:
        self._attr_is_on = None

    def _update_state(self) -> None:
        self._attr_is_on = defrost_detected(self.coordinator.airco)


class OutdoorUnitDefrostBinarySensor(OutdoorUnitEntity, BinarySensorEntity):
    """Whether the shared outdoor unit is defrosting.

    A defrost is the outdoor unit's, and every indoor unit that is heating
    reports it; a unit that is off cannot tell. On as soon as one member says
    so, unknown while none of them can judge.
    """

    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "defrost"

    def __init__(self, unit: OutdoorUnit) -> None:
        """Initialize the binary sensor."""
        super().__init__(unit, "defrost")

    def _update_state(self) -> None:
        self._attr_is_on = self._unit.defrosting()
