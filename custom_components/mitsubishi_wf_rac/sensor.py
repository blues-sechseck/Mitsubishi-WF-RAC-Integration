"""for sensor integration."""
# pylint: disable = too-few-public-methods

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import logging
from typing import Any, Self

from pywfrac import (
    SERVICE_DATA_CODE_BY_FIELD,
    SERVICE_DATA_INDOOR_COIL_RAW,
    setpoint_compensation,
)

from homeassistant.components.climate.const import HVACMode
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntity,
    SensorExtraStoredData,
)
from homeassistant.components.sensor.const import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    CONF_ERROR,
    CONF_HOST,
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.loader import async_get_integration

from . import MitsubishiWfRacConfigEntry
from .const import (
    ATTR_ACCOUNT_EXPIRES,
    ATTR_AUTO_HEATING,
    ATTR_COMPRESSOR_FREQUENCY,
    ATTR_COMPRESSOR_FREQUENCY_RAW,
    ATTR_CONNECTED_ACCOUNTS,
    ATTR_COOL_HOT_JUDGE,
    ATTR_DEVICE_ID,
    ATTR_DISCHARGE_SUPERHEAT_RAW,
    ATTR_EEV_POSITION,
    ATTR_EEV_PULSES,
    ATTR_HOT_GAS_TEMP,
    ATTR_HOT_GAS_TEMP_RAW,
    ATTR_INDOOR_COIL_OUTLET_RAW,
    ATTR_INDOOR_COIL_OUTLET_TEMP,
    ATTR_INDOOR_COIL_RAW,
    ATTR_INDOOR_COIL_TEMP,
    ATTR_INDOOR_HUMIDITY,
    ATTR_INSIDE_TEMPERATURE,
    ATTR_LED_STATUS,
    ATTR_MODEL_NR,
    ATTR_OPERATING_CURRENT,
    ATTR_OPERATING_CURRENT_RAW,
    ATTR_OUTDOOR_COIL_RAW,
    ATTR_OUTDOOR_COIL_TEMP,
    ATTR_OUTSIDE_TEMPERATURE,
    ATTR_PROTECTION_RAW,
    ATTR_SETPOINT_COMPENSATION,
    ATTR_TARGET_TEMPERATURE,
    ATTR_UPDATED_BY,
    CONF_AIRCO_ID,
    CONF_INDOOR_OFFSET,
    CONF_OPERATOR_ID,
    CONF_OUTDOOR_OFFSET,
    DOMAIN,
    HVAC_TRANSLATION,
    SIGNAL_SET_ENERGY_TOTAL,
)
from .coordinator import Device
from .deprecations import deprecated_entity_wanted
from .entity import WfRacEntity
from .outdoor import (
    MIRRORED_SENSOR_TYPES,
    OutdoorUnit,
    OutdoorUnitEntity,
    is_outdoor_unit_entry,
    membership_signal,
)
from .power_estimate import PowerEstimate
from .service_data import RESEARCH_CONTEXT

_LOGGER = logging.getLogger(__name__)
# Read-only as far as the device is concerned: the coordinator does the
# polling, and nothing on this platform sends a request of its own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MitsubishiWfRacConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensor entries."""

    if is_outdoor_unit_entry(entry):
        unit: OutdoorUnit = entry.runtime_data.unit  # type: ignore[attr-defined]
        estimate: PowerEstimate | None = entry.runtime_data.estimate  # type: ignore[attr-defined]
        estimated = _estimate_entities(hass, unit, estimate)
        _remove_stale_estimates(hass, entry.entry_id, estimated)
        async_add_entities(
            [
                *(
                    OutdoorUnitServiceDataSensor(unit, custom_type)
                    for custom_type in OutdoorUnitServiceDataSensor.FIELD_BY_TYPE
                ),
                OutdoorUnitTemperatureSensor(unit),
                OutdoorUnitCoolHotSensor(unit),
                OutdoorUnitEnergyTotalSensor(unit),
                *estimated,
            ]
        )
        return

    device: Device = entry.runtime_data.device

    _LOGGER.debug("Setup sensors for: %s, %s", device.device_name, device.airco_id)
    entities = [
        TemperatureSensor(device, ATTR_INSIDE_TEMPERATURE),
        TemperatureSensor(device, ATTR_OUTSIDE_TEMPERATURE),
        # The `enable` flag decides entity_registry_enabled_default: on for
        # readings that say something about the unit, off for the internal
        # plumbing (ids, session, addressing) that only matters when
        # diagnosing a connection problem. All of these come out of the
        # regular poll, so enabling one costs no extra request.
        DiagnosticsSensor(device, ATTR_CONNECTED_ACCOUNTS),
        DiagnosticsSensor(device, CONF_ERROR, True),
        DiagnosticsSensor(device, ATTR_UPDATED_BY, True),
        DiagnosticsSensor(device, ATTR_ACCOUNT_EXPIRES),
        # Off by default: mirrors the unit's own "LED ON" display-light
        # setting (see wf-rac-module-reference.md §2.8), which nobody has
        # switched off on either test unit - a constant 1 is the default,
        # not a broken read.
        DiagnosticsSensor(device, ATTR_LED_STATUS),
        DiagnosticsSensor(device, ATTR_AUTO_HEATING, True),
        DiagnosticsSensor(device, ATTR_MODEL_NR),
    ]
    # Deprecated: the target temperature repeats the climate entity's, the ids
    # and the host never change. Only for an installation that already has
    # them enabled (see deprecations.py).
    entities += [
        entity
        for entity in (
            TemperatureSensor(device, ATTR_TARGET_TEMPERATURE, False),
            DiagnosticsSensor(device, CONF_AIRCO_ID),
            DiagnosticsSensor(device, CONF_OPERATOR_ID),
            DiagnosticsSensor(device, ATTR_DEVICE_ID),
            DiagnosticsSensor(device, CONF_HOST),
        )
        if deprecated_entity_wanted(hass, entry.entry_id, "sensor", entity.unique_id)
    ]
    if device.airco.Electric is not None:
        entities.append(EnergySensor(device))
        entities.append(EnergyTotalSensor(device))
    # content[8] is always 0 in a reduced state block, cooling included, so the
    # sensor would read "heating" permanently (#427).
    if not device.reduced_status_block:
        entities += [
            DiagnosticsSensor(device, ATTR_COOL_HOT_JUDGE),
            PredictiveCompensationSensor(device),
        ]

    # Active operation-data entities register their segment code with Device,
    # which requests only the segments needed by enabled entities. None of
    # them on a unit with a reduced state block, which never answers (#431).
    if not device.reduced_status_block:
        entities += [
            DefrostStatisticsSensor(device, DEFROST_COUNT),
            DefrostStatisticsSensor(device, LAST_DEFROST_DURATION),
            DefrostStatisticsSensor(device, LAST_DEFROST),
            ServiceDataSensor(device, ATTR_COMPRESSOR_FREQUENCY),
            ServiceDataSensor(device, ATTR_COMPRESSOR_FREQUENCY_RAW),
            ServiceDataSensor(device, ATTR_OPERATING_CURRENT),
            ServiceDataSensor(device, ATTR_OPERATING_CURRENT_RAW),
            ServiceDataSensor(device, ATTR_HOT_GAS_TEMP),
            ServiceDataSensor(device, ATTR_HOT_GAS_TEMP_RAW),
            ServiceDataSensor(device, ATTR_EEV_PULSES),
            ServiceDataSensor(device, ATTR_EEV_POSITION),
            ServiceDataSensor(device, ATTR_INDOOR_COIL_TEMP),
            ServiceDataSensor(device, ATTR_INDOOR_COIL_OUTLET_TEMP),
            ServiceDataSensor(device, ATTR_INDOOR_COIL_RAW),
            ServiceDataSensor(device, ATTR_INDOOR_COIL_OUTLET_RAW),
            ServiceDataSensor(device, ATTR_OUTDOOR_COIL_TEMP),
            ServiceDataSensor(device, ATTR_OUTDOOR_COIL_RAW),
            ServiceDataSensor(device, ATTR_DISCHARGE_SUPERHEAT_RAW),
            ServiceDataSensor(device, ATTR_PROTECTION_RAW),
            ServiceDataSensor(device, ATTR_INDOOR_HUMIDITY),
            ServiceDataSensor(device, ATTR_SETPOINT_COMPENSATION),
        ]

        if await is_prerelease_build(hass):
            entities.append(ResearchDataSensor(device))
        else:
            _async_remove_research_data_sensor(hass, device)

    _async_remove_home_leave_mode_sensors(hass, device)

    async_add_entities(entities)


async def is_prerelease_build(hass: HomeAssistant) -> bool:
    """Return whether this installed integration is a beta or development build."""
    cache_key = f"{DOMAIN}_prerelease_build"
    if cache_key not in hass.data:
        integration = await async_get_integration(hass, DOMAIN)
        version = integration.manifest.get("version", "")
        hass.data[cache_key] = "-beta" in version or "-dev" in version
    return bool(hass.data[cache_key])


def _async_remove_research_data_sensor(hass: HomeAssistant, device: Device) -> None:
    """Drop the beta-only sensor when this is a final build."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{device.airco_id_lower}-research-data"
    )
    if entity_id:
        registry.async_remove(entity_id)


async def async_set_energy_total(entity: SensorEntity, call: ServiceCall) -> None:
    """Entity-service handler for SERVICE_SET_ENERGY_TOTAL.

    Registered in services.py.

    Registered as a callable rather than a method name so targeting any other
    sensor of this integration fails with a readable message instead of an
    AttributeError - entity services apply to every entity of the platform.
    """
    if not isinstance(entity, (EnergyTotalSensor, OutdoorUnitEnergyTotalSensor)):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entity_not_energy_total_sensor",
            translation_placeholders={"entity_id": entity.entity_id},
        )
    await entity.async_set_total(call.data["value"])


# HACS only: removes entities only earlier HACS releases ever created.
def _async_remove_home_leave_mode_sensors(hass: HomeAssistant, device: Device) -> None:
    """Drop the former Home Leave Mode diagnostic sensors from the registry.

    Replaced by writable entities on the Controls section of the device page:
    HomeLeaveModeNumber (TempRule/TempSetting) in number.py, the AirFlow
    selects in select.py - editable directly instead of only via the
    set_home_leave_mode action.
    """
    registry = er.async_get(hass)
    for mode in ("cooling", "heating"):
        for slug in ("temp_rule", "temp_setting", "air_flow"):
            entity_id = registry.async_get_entity_id(
                "sensor",
                DOMAIN,
                f"{DOMAIN}-{device.airco_id_lower}-home-leave-{mode}-{slug}-sensor",
            )
            if entity_id:
                _LOGGER.debug("Removing obsolete home leave mode sensor %s", entity_id)
                registry.async_remove(entity_id)


class DiagnosticsSensor(WfRacEntity, SensorEntity):
    # pylint: disable = too-many-instance-attributes
    """Representation of a Sensor."""

    _attr_entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC

    def __init__(self, device: Device, custom_type: str, enable: bool = False) -> None:
        """Initialize the sensor."""
        super().__init__(device)
        self._attr_entity_registry_enabled_default = enable
        self._custom_type = custom_type
        self._attr_unique_id = (
            f"{DOMAIN}-{self.coordinator.airco_id_lower}-{self._custom_type}-sensor"
        )
        self._attr_translation_key = custom_type
        if custom_type == ATTR_COOL_HOT_JUDGE:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["cooling", "heating"]
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        if self._custom_type == CONF_OPERATOR_ID:
            self._attr_native_value = self.coordinator.operator_id
        elif self._custom_type == CONF_AIRCO_ID:
            self._attr_native_value = self.coordinator.airco_id
        elif self._custom_type == CONF_HOST:
            self._attr_native_value = self.coordinator.host
        elif self._custom_type == ATTR_DEVICE_ID:
            self._attr_native_value = self.coordinator.device_id
        elif self._custom_type == ATTR_CONNECTED_ACCOUNTS:
            self._attr_native_value = self.coordinator.num_accounts
        elif self._custom_type == CONF_ERROR:
            self._attr_native_value = self.coordinator.airco.ErrorCode
        elif self._custom_type == ATTR_UPDATED_BY:
            self._attr_native_value = self.coordinator.updated_by
        elif self._custom_type == ATTR_ACCOUNT_EXPIRES:
            self._attr_native_value = self.coordinator.account_expires
        elif self._custom_type == ATTR_LED_STATUS:
            self._attr_native_value = self.coordinator.led_status
        elif self._custom_type == ATTR_AUTO_HEATING:
            self._attr_native_value = self.coordinator.auto_heating
        elif self._custom_type == ATTR_MODEL_NR:
            self._attr_native_value = self.coordinator.airco.ModelNrRaw
        elif self._custom_type == ATTR_COOL_HOT_JUDGE:
            airco = self.coordinator.airco
            if not airco.Operation or (
                airco.OperationMode == HVAC_TRANSLATION[HVACMode.FAN_ONLY]
            ):
                self._attr_native_value = None
            else:
                self._attr_native_value = "heating" if airco.CoolHotJudge else "cooling"


DEFROST_COUNT = "defrost_count"
LAST_DEFROST_DURATION = "last_defrost_duration"
LAST_DEFROST = "last_defrost"


class PredictiveCompensationSensor(WfRacEntity, SensorEntity):
    """The extra room-temperature correction selected for predictive heating."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = UnitOfTemperature.KELVIN
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "predictive_compensation"

    def __init__(self, device: Device) -> None:
        """Set up the diagnostic without subscribing to operation data."""
        super().__init__(device)
        self._attr_unique_id = (
            f"{DOMAIN}-{device.airco_id_lower}-predictive_compensation-sensor"
        )
        self._apply_state()

    async def async_added_to_hass(self) -> None:
        """Listen for corrections changed by a source update or decay timer."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                self.coordinator.external_temperature.predictive_offset_signal,
                self._handle_coordinator_update,
            )
        )
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        self._attr_native_value = (
            self.coordinator.external_temperature.predictive_offset
        )


class DefrostStatisticsSensor(WfRacEntity, SensorEntity):
    """What the defrost sensor has seen: how many, how long, and when last.

    Counted from the same episodes the defrost binary sensor shows (see
    DefrostTrace), so the two cannot disagree. Frames are handled by the
    coordinator whether or not an entity is enabled; the subscription here only
    makes sure the coil reading is requested for a unit that has no status
    byte to judge by.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, device: Device, kind: str) -> None:
        """Initialize the sensor."""
        super().__init__(device, context=SERVICE_DATA_INDOOR_COIL_RAW)
        self._kind = kind
        self._attr_translation_key = kind
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-{kind}-sensor"
        if kind == DEFROST_COUNT:
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        elif kind == LAST_DEFROST_DURATION:
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.MINUTES
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 1
        else:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        self._apply_state()

    @property
    def available(self) -> bool:
        """Unavailable on a unit that does not answer operation data at all."""
        return super().available and self.coordinator.service_data_supported

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        trace = self.coordinator.defrost_trace
        value: int | float | datetime | None
        if self._kind == DEFROST_COUNT:
            value = trace.defrost_count
        elif self._kind == LAST_DEFROST_DURATION:
            value = trace.last_defrost_duration
        else:
            value = trace.last_defrost_end
        self._attr_native_value = value


class TemperatureSensor(WfRacEntity, SensorEntity):
    """Representation of a Sensor."""

    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    _TRANSLATION_KEYS = {
        "inside_temperature": "indoor",
        "outside_temperature": "outdoor",
        "target_temperature": "target",
    }

    def __init__(self, device: Device, custom_type: str, enable: bool = True) -> None:
        """Initialize the sensor."""
        super().__init__(device)
        self._custom_type = custom_type
        self._attr_entity_registry_enabled_default = enable
        self._attr_unique_id = (
            f"{DOMAIN}-{self.coordinator.airco_id_lower}-{self._custom_type}-sensor"
        )
        self._attr_translation_key = self._TRANSLATION_KEYS[custom_type]
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        if self._custom_type == ATTR_INSIDE_TEMPERATURE:
            indoor_offset = self.coordinator.options.get(CONF_INDOOR_OFFSET, 0.0)
            # Same rule as the climate entity: the offset calibrates the unit's
            # own return-air sensor, so it is suspended while the unit is
            # regulating on an injected value instead (the unit reports that
            # value back here, see Device.external_temperature_applied).
            self._attr_native_value = self.coordinator.airco.IndoorTemp + (
                0.0 if self.coordinator.external_temperature_applied else indoor_offset
            )
        elif self._custom_type == ATTR_OUTSIDE_TEMPERATURE:
            outdoor_offset = self.coordinator.options.get(CONF_OUTDOOR_OFFSET, 0.0)
            self._attr_native_value = (
                self.coordinator.airco.OutdoorTemp + outdoor_offset
            )
        elif self._custom_type == ATTR_TARGET_TEMPERATURE:
            # Kept symmetric with climate.py's target_temperature by going
            # through the same resolver, per-mode overrides included - see
            # WfRacEntity._resolve_target_offset().
            target_offset = self._resolve_target_offset(self._hvac_mode_from_operation)
            self._attr_native_value = self.coordinator.airco.PresetTemp + target_offset


class EnergySensor(WfRacEntity, SensorEntity):
    """Representation of a Sensor."""

    _attr_translation_key = "energy_usage"
    _attr_native_unit_of_measurement: str | None = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class: SensorDeviceClass | None = SensorDeviceClass.ENERGY
    _attr_state_class: SensorStateClass | None = SensorStateClass.TOTAL_INCREASING

    def __init__(self, device: Device) -> None:
        """Initialize the sensor."""
        super().__init__(device)
        self._attr_unique_id = (
            f"{DOMAIN}-{self.coordinator.airco_id_lower}-energy-sensor"
        )
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        self._attr_native_value = self.coordinator.airco.Electric


@dataclass
class EnergyTotalExtraStoredData(SensorExtraStoredData):
    """Adds the raw reading the total was last derived from.

    Restoring the total alone is not enough: without knowing which raw value
    it already covers, the first poll after a restart would either re-add the
    whole current run or drop it.
    """

    last_raw: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the stored data as a dict."""
        return {**super().as_dict(), "last_raw": self.last_raw}

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> Self | None:
        """Restore the stored data from a dict."""
        if (base := SensorExtraStoredData.from_dict(restored)) is None:
            return None
        return cls(
            base.native_value,
            base.native_unit_of_measurement,
            restored.get("last_raw"),
        )


# HACS only: a resetting counter is expressed with TOTAL_INCREASING and the
# utility_meter helper in core; this accumulates it in the integration and
# takes a settable total, which core does not do.
class EnergyTotalSensor(WfRacEntity, RestoreSensor):
    """Lifetime energy total, accumulated from the unit's per-run counter.

    Aircon.Electric is cleared to 0 by the unit on every power-on, so it can
    never show a lifetime figure by itself (see EnergySensor). This sensor
    sums its upward steps instead - the same arithmetic utility_meter does for
    a resetting source - and restores its total across restarts.

    Energy consumed between two polls of the same run that is followed by a
    power-on before the next poll is lost. Home Assistant's own long-term
    statistics have that same gap, since they work off the identical state
    stream.
    """

    _attr_translation_key = "energy_usage_total"
    _attr_native_unit_of_measurement: str | None = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class: SensorDeviceClass | None = SensorDeviceClass.ENERGY
    _attr_state_class: SensorStateClass | None = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision: int | None = 2

    def __init__(self, device: Device) -> None:
        """Initialize the sensor."""
        super().__init__(device)
        self._attr_unique_id = (
            f"{DOMAIN}-{self.coordinator.airco_id_lower}-energy-total-sensor"
        )
        self._total = 0.0
        # Anchored to the current reading so a brand-new sensor starts at 0
        # instead of claiming whatever the running cycle already accumulated.
        self._last_raw: float | None = self.coordinator.airco.Electric
        self._attr_native_value = 0.0

    @property
    def extra_restore_state_data(self) -> EnergyTotalExtraStoredData:
        """Return the state data to restore after a restart."""
        # The running total, not native_value: an unreadable frame leaves the
        # displayed value None, and a restart in that window would restore a
        # lifetime meter of zero.
        return EnergyTotalExtraStoredData(
            self._total, self.native_unit_of_measurement, self._last_raw
        )

    async def async_added_to_hass(self) -> None:
        """Restore the accumulated total when the entity is added."""
        await super().async_added_to_hass()

        if (stored := await self.async_get_last_extra_data()) is not None:
            restored = EnergyTotalExtraStoredData.from_dict(stored.as_dict())
            # native_value's declared type also allows date/datetime, which
            # this sensor never stores but float() can't convert - restrict
            # to what a restored total can actually be instead of crashing
            # async_added_to_hass() on an unexpected stored type.
            if restored is not None and isinstance(
                restored.native_value, (int, float, str, Decimal)
            ):
                self._total = float(restored.native_value)
                self._last_raw = restored.last_raw
                self._attr_native_value = round(self._total, 2)

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_SET_ENERGY_TOTAL}_{self.coordinator.airco_id}",
                self.async_set_total,
            )
        )

        self._apply_state()
        self.async_write_ha_state()

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        raw = self.coordinator.airco.Electric
        if raw is None:
            return
        # Only upward steps count; a drop means the unit was switched on and
        # started a new run, and what came before is already in the total.
        if self._last_raw is not None and raw > self._last_raw:
            self._total += raw - self._last_raw
        self._last_raw = raw
        self._attr_native_value = round(self._total, 2)

    async def async_set_total(self, value: float) -> None:
        """Set the accumulated total, resetting it or carrying one over.

        Carrying over means a reading from a meter the user kept before.
        Re-anchors last_raw so the next poll does not re-add the delta that
        led up to the change.
        """
        self._total = float(value)
        self._last_raw = self.coordinator.airco.Electric
        self._attr_native_value = round(self._total, 2)
        self.async_write_ha_state()


class ServiceDataSensor(WfRacEntity, SensorEntity):
    """Operation-data sensors, including converted values and raw bytes.

    Active sensors register their segment code with Device, which requests
    only those segments.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    _FIELD_BY_TYPE = {
        ATTR_COMPRESSOR_FREQUENCY: "CompressorFrequency",
        ATTR_COMPRESSOR_FREQUENCY_RAW: "CompressorFrequencyRaw",
        ATTR_OPERATING_CURRENT: "OperatingCurrent",
        ATTR_OPERATING_CURRENT_RAW: "OperatingCurrentRaw",
        ATTR_HOT_GAS_TEMP: "HotGasTemp",
        ATTR_HOT_GAS_TEMP_RAW: "HotGasTempRaw",
        ATTR_EEV_PULSES: "EevPulses",
        ATTR_EEV_POSITION: "EevPosition",
        ATTR_INDOOR_COIL_TEMP: "IndoorCoilTemp",
        ATTR_INDOOR_COIL_OUTLET_TEMP: "IndoorCoilOutletTemp",
        ATTR_INDOOR_COIL_RAW: "IndoorCoilRaw",
        ATTR_INDOOR_COIL_OUTLET_RAW: "IndoorCoilOutletRaw",
        ATTR_OUTDOOR_COIL_TEMP: "OutdoorCoilTemp",
        ATTR_OUTDOOR_COIL_RAW: "OutdoorCoilRaw",
        ATTR_DISCHARGE_SUPERHEAT_RAW: "DischargeSuperheatRaw",
        ATTR_PROTECTION_RAW: "ProtectionRaw",
        ATTR_INDOOR_HUMIDITY: "IndoorHumidity",
        ATTR_SETPOINT_COMPENSATION: "InternalSetpoint",
    }

    def __init__(self, device: Device, custom_type: str) -> None:
        """Initialize the sensor."""
        self._custom_type = custom_type
        # A reading of the outdoor unit: read through it while this indoor
        # unit belongs to one (see _async_follow_outdoor_unit).
        self._mirrored = custom_type in MIRRORED_SENSOR_TYPES
        self._unit_unsub: CALLBACK_TYPE | None = None
        super().__init__(
            device, context=SERVICE_DATA_CODE_BY_FIELD[self._FIELD_BY_TYPE[custom_type]]
        )
        self._attr_unique_id = (
            f"{DOMAIN}-{self.coordinator.airco_id_lower}-{custom_type}-sensor"
        )
        self._attr_translation_key = custom_type
        if custom_type == ATTR_COMPRESSOR_FREQUENCY:
            self._attr_device_class = SensorDeviceClass.FREQUENCY
            self._attr_native_unit_of_measurement = UnitOfFrequency.HERTZ
        elif custom_type == ATTR_OPERATING_CURRENT:
            self._attr_device_class = SensorDeviceClass.CURRENT
            self._attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
        elif custom_type == ATTR_HOT_GAS_TEMP:
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        elif custom_type == ATTR_EEV_PULSES:
            self._attr_native_unit_of_measurement = "pulses"
        elif custom_type == ATTR_EEV_POSITION:
            self._attr_native_unit_of_measurement = PERCENTAGE
        elif custom_type in (
            ATTR_INDOOR_COIL_TEMP,
            ATTR_INDOOR_COIL_OUTLET_TEMP,
            ATTR_OUTDOOR_COIL_TEMP,
        ):
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        elif custom_type == ATTR_INDOOR_HUMIDITY:
            # A reading for the room, not plumbing, so it is not diagnostic.
            # Off by default because only some indoor units have the sensor
            # and a unit that does not know the code refuses the request.
            self._attr_device_class = SensorDeviceClass.HUMIDITY
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_entity_category = None
        elif custom_type == ATTR_SETPOINT_COMPENSATION:
            # A difference between two temperatures, so no temperature device
            # class: it would convert the offset as if it were an absolute value.
            self._attr_native_unit_of_measurement = UnitOfTemperature.KELVIN
        self._apply_state()

    @property
    def available(self) -> bool:
        """Unavailable on a unit that does not answer this channel at all.

        Distinct from the unknown these report when a reading is merely
        overdue: there, one is expected and late; here, none is coming. A copy
        read through an outdoor unit is available while the outdoor unit is.
        """
        if (unit := self._outdoor_unit()) is not None:
            return unit.available
        return super().available and self.coordinator.service_data_supported

    def _outdoor_unit(self) -> OutdoorUnit | None:
        """The outdoor unit this copy reads through, if it reads through one."""
        return self.coordinator.outdoor_unit if self._mirrored else None

    async def async_added_to_hass(self) -> None:
        """Follow the outdoor unit this indoor unit joins or leaves."""
        await super().async_added_to_hass()
        if not self._mirrored:
            return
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
        """Listen to the outdoor unit while there is one, and re-read.

        The listener carries this sensor's code, so the outdoor unit asks its
        source for it even when its own sensor for that reading is disabled.
        The code this sensor subscribed on its own coordinator stays, but the
        coordinator leaves it out while the unit belongs to an outdoor unit.
        """
        self._stop_following()
        if (unit := self.coordinator.outdoor_unit) is not None:
            self._unit_unsub = unit.async_add_listener(
                self._handle_coordinator_update,
                SERVICE_DATA_CODE_BY_FIELD[self._FIELD_BY_TYPE[self._custom_type]],
            )
        self._handle_coordinator_update()

    @callback
    def _stop_following(self) -> None:
        if self._unit_unsub is not None:
            self._unit_unsub()
            self._unit_unsub = None

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        if self._custom_type == ATTR_SETPOINT_COMPENSATION:
            self._attr_native_value = setpoint_compensation(self.coordinator.airco)
            return
        field = self._FIELD_BY_TYPE[self._custom_type]
        if (unit := self._outdoor_unit()) is not None:
            self._attr_native_value = unit.value(field)
            return
        self._attr_native_value = getattr(self.coordinator.airco, field)


class OutdoorUnitServiceDataSensor(OutdoorUnitEntity, SensorEntity):
    """An operation-data reading that belongs to the shared outdoor unit.

    Same fields, names and units as the ServiceDataSensor of an indoor unit,
    which reports them once per unit with the same value. On by default: an
    outdoor unit is only ever added by somebody who wants these.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    FIELD_BY_TYPE = {
        ATTR_COMPRESSOR_FREQUENCY: "CompressorFrequency",
        ATTR_OPERATING_CURRENT: "OperatingCurrent",
        ATTR_HOT_GAS_TEMP: "HotGasTemp",
        ATTR_OUTDOOR_COIL_TEMP: "OutdoorCoilTemp",
    }

    def __init__(self, unit: OutdoorUnit, custom_type: str) -> None:
        """Initialize the sensor."""
        self._field = self.FIELD_BY_TYPE[custom_type]
        self._code = SERVICE_DATA_CODE_BY_FIELD[self._field]
        self._attr_translation_key = custom_type
        if custom_type == ATTR_COMPRESSOR_FREQUENCY:
            self._attr_device_class = SensorDeviceClass.FREQUENCY
            self._attr_native_unit_of_measurement = UnitOfFrequency.HERTZ
        elif custom_type == ATTR_OPERATING_CURRENT:
            self._attr_device_class = SensorDeviceClass.CURRENT
            self._attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
        else:
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        super().__init__(unit, custom_type)

    def _update_state(self) -> None:
        self._attr_native_value = self._unit.value(self._field)


class OutdoorUnitTemperatureSensor(OutdoorUnitEntity, SensorEntity):
    """Outdoor air temperature, once for the outdoor unit.

    Arrives with every ordinary poll, so it needs no operation-data request.
    """

    _attr_translation_key = "outdoor"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, unit: OutdoorUnit) -> None:
        """Initialize the sensor."""
        super().__init__(unit, ATTR_OUTSIDE_TEMPERATURE)

    def _update_state(self) -> None:
        self._attr_native_value = self._unit.outdoor_temperature()


class OutdoorUnitCoolHotSensor(OutdoorUnitEntity, SensorEntity):
    """Whether the shared compressor is cooling or heating."""

    _attr_translation_key = ATTR_COOL_HOT_JUDGE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["cooling", "heating"]

    def __init__(self, unit: OutdoorUnit) -> None:
        """Initialize the sensor."""
        super().__init__(unit, ATTR_COOL_HOT_JUDGE)

    def _update_state(self) -> None:
        self._attr_native_value = self._unit.cool_hot_judge()


@dataclass
class OutdoorEnergyTotalExtraStoredData(SensorExtraStoredData):
    """Adds the raw reading and the member the total last counted from.

    Without the member, a restart whose first poll finds another member
    counting would treat that member's counter as a continuation and add a
    spurious step.
    """

    last_raw: float | None = None
    counting: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the stored data as a dict."""
        return {
            **super().as_dict(),
            "last_raw": self.last_raw,
            "counting": self.counting,
        }

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> Self | None:
        """Restore the stored data from a dict."""
        if (base := SensorExtraStoredData.from_dict(restored)) is None:
            return None
        return cls(
            base.native_value,
            base.native_unit_of_measurement,
            restored.get("last_raw"),
            restored.get("counting"),
        )


# HACS only: like EnergyTotalSensor, a settable accumulator that core's
# utility_meter cannot replace. It lives on the outdoor unit instead of a head.
class OutdoorUnitEnergyTotalSensor(OutdoorUnitEntity, RestoreSensor):
    """Lifetime energy total for the outdoor unit, counted from a running member.

    On a multi-split each indoor unit's Aircon.Electric reports the whole
    outdoor unit (#441), but only while that indoor unit runs: it stands still
    while the unit is off and drops to 0 when it is switched on. So the total
    is not read through the outdoor unit's source, which is picked for the
    operation-data codes and can be a member that is off. It adds the upward
    steps of one running member's counter instead - the counting member - the
    same arithmetic EnergyTotalSensor does for one indoor unit.

    The counting member is kept as long as it runs, so two running members
    never both count. When it stops or drops out, its last step is still added
    and the next running member takes over from its current reading: the
    energy before that was in the counter of the member that stopped. Members
    are polled at their own times, so a hand-over can count up to one poll
    interval twice or not at all. A drop of the counting member's reading is a
    power-on and re-anchors without adding. While no member runs nothing is
    counted, since no counter moves.

    Restored across restarts, and settable for a reset or a carried-over meter.
    """

    _attr_translation_key = "energy_usage_total"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 2

    def __init__(self, unit: OutdoorUnit) -> None:
        """Initialize the sensor."""
        self._total = 0.0
        self._last_raw: float | None = None
        # airco_id_lower of the member whose counter the total follows.
        self._counting: str | None = None
        self._attr_native_value = 0.0
        super().__init__(unit, "energy-total")

    @staticmethod
    def _reading(device: Device) -> float | None:
        """A member's per-run counter, or None while it has nothing to give."""
        if not device.last_update_success or device.airco is None:
            return None
        return device.airco.Electric

    @staticmethod
    def _runs(device: Device) -> bool:
        """Whether a member's counter is counting now."""
        return (
            device.last_update_success
            and device.airco is not None
            and bool(device.airco.Operation)
        )

    def _counting_member(self) -> Device | None:
        for device in self._unit.loaded_members():
            if device.airco_id_lower == self._counting:
                return device
        return None

    @property
    def extra_restore_state_data(self) -> OutdoorEnergyTotalExtraStoredData:
        """Return the state data to restore after a restart."""
        return OutdoorEnergyTotalExtraStoredData(
            self._total,
            self.native_unit_of_measurement,
            self._last_raw,
            self._counting,
        )

    async def async_added_to_hass(self) -> None:
        """Restore the total and listen for a reset, then follow the unit."""
        await super().async_added_to_hass()
        if (stored := await self.async_get_last_extra_data()) is not None:
            restored = OutdoorEnergyTotalExtraStoredData.from_dict(stored.as_dict())
            if restored is not None and isinstance(
                restored.native_value, (int, float, str, Decimal)
            ):
                self._total = float(restored.native_value)
                self._last_raw = restored.last_raw
                self._counting = restored.counting
                self._attr_native_value = round(self._total, 2)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_SET_ENERGY_TOTAL}_{self._unit.entry.entry_id}",
                self.async_set_total,
            )
        )
        self._update_state()
        self.async_write_ha_state()

    def _update_state(self) -> None:
        counting = self._counting_member()
        if counting is not None:
            self._add_step(self._reading(counting))
            if self._runs(counting):
                self._attr_native_value = round(self._total, 2)
                return
        # The counting member stopped or is gone: hand over to a running one,
        # from its current reading. Kept as it is while none runs.
        for device in self._unit.loaded_members():
            if self._runs(device) and (raw := self._reading(device)) is not None:
                self._counting = device.airco_id_lower
                self._last_raw = raw
                break
        self._attr_native_value = round(self._total, 2)

    def _add_step(self, raw: float | None) -> None:
        """Add an upward step of the counting member; a drop only re-anchors."""
        if raw is None:
            return
        if self._last_raw is not None and raw > self._last_raw:
            self._total += raw - self._last_raw
        self._last_raw = raw

    async def async_set_total(self, value: float) -> None:
        """Set the accumulated total, resetting it or carrying one over.

        Re-anchors last_raw on the counting member so the next poll does not
        re-add the delta that led up to the change.
        """
        self._total = float(value)
        counting = self._counting_member()
        self._last_raw = self._reading(counting) if counting is not None else None
        self._attr_native_value = round(self._total, 2)
        self.async_write_ha_state()


# Unique-id tails of the estimate's entities, so the ones nobody wants any more
# - the option turned off, a member taken out - can be found and removed.
_ESTIMATE_SUFFIXES = ("-estimated-power", "-estimated-energy", "-unassigned-power")


def _estimate_entities(
    hass: HomeAssistant, unit: OutdoorUnit, estimate: PowerEstimate | None
) -> list[SensorEntity]:
    """A power and an energy estimate per member, and the unassigned rest."""
    if estimate is None:
        return []
    entities: list[SensorEntity] = [OutdoorUnitUnassignedPowerSensor(estimate)]
    for entry_id in unit.members:
        member = hass.config_entries.async_get_entry(entry_id)
        if member is None:
            continue
        airco_id = str(member.data.get(CONF_AIRCO_ID, "")).lower()
        if not airco_id:
            continue
        entities.append(
            OutdoorUnitEstimatedPowerSensor(estimate, airco_id, member.title)
        )
        entities.append(
            OutdoorUnitEstimatedEnergySensor(estimate, airco_id, member.title)
        )
    return entities


def _remove_stale_estimates(
    hass: HomeAssistant, entry_id: str, entities: list[SensorEntity]
) -> None:
    """Remove estimate entities of this entry that are no longer set up.

    The registry keeps an entry for an entity that is simply not added again,
    so turning the option off or taking a member out would leave orphans.
    """
    registry = er.async_get(hass)
    wanted = {entity.unique_id for entity in entities}
    for registered in er.async_entries_for_config_entry(registry, entry_id):
        if (
            registered.domain == "sensor"
            and registered.unique_id.endswith(_ESTIMATE_SUFFIXES)
            and registered.unique_id not in wanted
        ):
            registry.async_remove(registered.entity_id)


class _OutdoorEstimateEntity(Entity):
    """Base for the estimate's entities on the outdoor unit's device.

    Follows the estimate rather than the outdoor unit: the estimate listens to
    the outdoor unit itself and recomputes first, so following both would
    write every state twice.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, estimate: PowerEstimate, key: str) -> None:
        """Tie the entity to the estimate and the outdoor unit's device."""
        self._estimate = estimate
        unit = estimate.unit
        self._attr_unique_id = f"{DOMAIN}-outdoor-{unit.entry.entry_id}-{key}"
        self._attr_device_info = unit.device_info
        self._update_state()

    def _update_state(self) -> None:
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        """Start following the estimate."""
        await super().async_added_to_hass()
        self.async_on_remove(self._estimate.async_add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self._update_state()
        self.async_write_ha_state()


class OutdoorUnitEstimatedPowerSensor(_OutdoorEstimateEntity, SensorEntity):
    """A member's estimated share of the outdoor unit's metered power."""

    _attr_translation_key = "estimated_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, estimate: PowerEstimate, airco_id: str, member: str) -> None:
        """Initialize the sensor."""
        self._key = airco_id
        self._attr_translation_placeholders = {"member": member}
        super().__init__(estimate, f"{airco_id}-estimated-power")

    @property
    def available(self) -> bool:
        """Unavailable while the meter has no reading or the member is not loaded."""
        return self._key in self._estimate.power

    def _update_state(self) -> None:
        value = self._estimate.power.get(self._key)
        self._attr_native_value = round(value, 1) if value is not None else None


class OutdoorUnitEstimatedEnergySensor(_OutdoorEstimateEntity, RestoreSensor):
    """A member's estimated share of the outdoor unit's energy, accumulated."""

    _attr_translation_key = "estimated_energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 2

    def __init__(self, estimate: PowerEstimate, airco_id: str, member: str) -> None:
        """Initialize the sensor."""
        self._key = airco_id
        self._attr_translation_placeholders = {"member": member}
        super().__init__(estimate, f"{airco_id}-estimated-energy")

    async def async_added_to_hass(self) -> None:
        """Carry the restored total into the estimate, then follow it."""
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(
            last.native_value, (int, float, str, Decimal)
        ):
            self._estimate.energy[self._key] = float(
                last.native_value
            ) + self._estimate.energy.get(self._key, 0.0)
        self._update_state()
        self.async_write_ha_state()

    def _update_state(self) -> None:
        self._attr_native_value = round(self._estimate.energy.get(self._key, 0.0), 3)


class OutdoorUnitUnassignedPowerSensor(_OutdoorEstimateEntity, SensorEntity):
    """The metered power no member was given: standby, compressor run-on."""

    _attr_translation_key = "unassigned_power"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, estimate: PowerEstimate) -> None:
        """Initialize the sensor."""
        super().__init__(estimate, "unassigned-power")

    @property
    def available(self) -> bool:
        """Unavailable while the meter has no reading."""
        return self._estimate.meter is not None

    def _update_state(self) -> None:
        value = self._estimate.unassigned
        self._attr_native_value = round(value, 1) if value is not None else None


class ResearchDataSensor(WfRacEntity, SensorEntity):
    """Expose raw, not-yet-understood operation-data answers to beta testers."""

    _attr_translation_key = "research_data"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, device: Device) -> None:
        """Subscribe the beta-only research request cycle."""
        super().__init__(device, context=RESEARCH_CONTEXT)
        self._attr_unique_id = f"{DOMAIN}-{device.airco_id_lower}-research-data"
        self._apply_state()

    def _mark_state_unknown(self) -> None:
        self._attr_native_value = None

    def _update_state(self) -> None:
        research = self.coordinator.research_data
        self._attr_native_value = len(research.values)
        attributes: dict[str, str] = {}
        for code, value in research.values.items():
            attributes[f"0x{code:02X}"] = " ".join(f"{byte:02X}" for byte in value)
            attributes[f"0x{code:02X}_seen"] = research.seen[code].isoformat()
        self._attr_extra_state_attributes = attributes
