"""for Climate integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
import math
from time import monotonic
from typing import Any

from pywfrac import (
    AIRFLOW_UNKNOWN,
    EXTERNAL_TEMPERATURE_MAX,
    EXTERNAL_TEMPERATURE_MIN,
    Aircon,
    AirconCommands,
    HomeLeaveModeSetting,
    defrost_detected,
)

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import (
    ATTR_HVAC_MODE,
    FAN_AUTO,
    PRESET_AWAY,
    PRESET_NONE,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    MAJOR_VERSION,
    MINOR_VERSION,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from . import MitsubishiWfRacConfigEntry
from .const import (
    CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET,
    CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE,
    CONF_EXTERNAL_TEMPERATURE_SOURCE,
    CONF_INDOOR_OFFSET,
    CONF_PREDICTIVE_HEATING,
    CONF_PREDICTIVE_HEATING_MAX,
    DOMAIN,
    EXTERNAL_TEMPERATURE_SOURCE_FALLBACK,
    EXTERNAL_TEMPERATURE_SOURCE_MAIN,
    EXTERNAL_TEMPERATURE_SOURCE_NONE,
    FAN_MODE_TRANSLATION,
    HOME_LEAVE_SETPOINT_CEILING,
    HOME_LEAVE_TEMP_COOL,
    HOME_LEAVE_TEMP_HEAT,
    HVAC_TRANSLATION,
    NORMAL_RANGE_CEILING,
    NORMAL_TEMP,
    SUPPORT_FLAGS,
    SUPPORT_SWING_HORIZONTAL_MODES,
    SUPPORT_SWING_MODES,
    SUPPORTED_FAN_MODES,
    SUPPORTED_HVAC_MODES,
    SWING_3D_AUTO,
    SWING_HORIZONTAL_AUTO,
    SWING_HORIZONTAL_MODE_TRANSLATION,
    SWING_MODE_TRANSLATION,
    SWING_VERTICAL_AUTO,
)
from .coordinator import Device
from .entity import WfRacEntity
from .predictive_heating import (
    DEFAULT_MAX_PREDICTIVE_OFFSET,
    PREDICTIVE_REFRESH_SECONDS,
    PREDICTIVE_SOURCE_MAX_AGE,
    PredictiveHeating,
)

_LOGGER = logging.getLogger(__name__)
# Zero although this platform writes: the coordinator already serialises and
# spaces every request.
PARALLEL_UPDATES = 0

# The modes whose setpoint the unit actually regulates on. Off and fan-only
# have no setpoint of their own - see _setpoint_range_for_mode.
REGULATING_HVAC_MODES = (HVACMode.AUTO, HVACMode.COOL, HVACMode.HEAT, HVACMode.DRY)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MitsubishiWfRacConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the climate entity."""
    device: Device = entry.runtime_data.device
    _LOGGER.debug("Setup climate for: %s, %s", device.device_name, device.airco_id)
    async_add_entities([AircoClimate(device)])


@dataclass
class ExternalTemperatureOverrideData(ExtraStoredData):
    """The armed external temperature override, stored next to the entity state.

    Deliberately not carried by a state attribute: attributes are only merged
    into a state while the entity is available, and this module goes
    unreachable for about a minute every hour, so an override armed before that
    gap would quietly disappear from the restored state.
    """

    external_temperature_override: float | None
    # Whether a configured source put it there, rather than the action. Only
    # the latter is a standing intent worth restoring: a value a source left
    # behind belongs to a source that may since have been removed, and
    # re-arming it would leave the unit regulating on a reading nobody updates.
    #
    # Recorded when the value is armed, not when it is saved. Saving happens
    # while the entity is being removed, and removing the source is what
    # reloads the entry (OptionsFlowWithReload) - so by then the options no
    # longer name a source, and asking them would write False for exactly the
    # value this flag exists to catch.
    from_source: bool = False
    # The whole-degree setpoint the unit holds while the card shows it plus a
    # half degree (see ExternalTemperatureFeed.half_step).
    half_step: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Serialise for the restore-state store."""
        return {
            "external_temperature_override": self.external_temperature_override,
            "from_source": self.from_source,
            "half_step": self.half_step,
        }


def _without_3d_auto(modes: list[str]) -> list[str]:
    """The mode list a unit gets when it cannot hand both vanes to the unit."""
    return [mode for mode in modes if mode != SWING_3D_AUTO]


def _stored_external_temperature_is_set(stored: ExtraStoredData | None) -> bool:
    """Whether anything was armed when this entity was last taken down.

    Only its presence is asked for: what the value was does not matter to the
    caller, which is deciding whether the unit may still be holding one.
    """
    if stored is None:
        return False
    return stored.as_dict().get("external_temperature_override") is not None


# Home Assistant 2026.11 deprecates the unit/target/current temperature attrs
# in favour of their native_* twins and warns about the old names, even when
# a class merely defines one. Older releases only know the old names. Can go
# once hacs.json's minimum Home Assistant version reaches 2026.11.
_NATIVE_TEMPERATURE_ATTRS = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11)


class AircoClimate(WfRacEntity, ClimateEntity, RestoreEntity):
    """Representation of a climate entity."""

    _external_temperature_override: float | None = None
    # Provenance of the value above, kept for extra_restore_state_data - see
    # ExternalTemperatureOverrideData.from_source.
    _external_temperature_from_source: bool = False
    # Setpoint writes in flight that decide the half step (see
    # _reconcile_half_step): while one runs, the unit's reported setpoint is
    # not yet the one just sent and must not be read as a foreign change.
    _half_writes: int = 0
    # Previous half-degree setpoint still reported by the unit while a
    # new setpoint write is in flight, so state writes in that window keep
    # displaying the old half degree instead of dipping by 0.5.
    _inflight_half_step: float | None = None
    # False from a restart until the feed's own logic has spoken, while a
    # restored half step waits for a source that has not reported yet: "no
    # value yet" is not "feed stopped".
    _half_feed_settled: bool = True

    _attr_supported_features: ClimateEntityFeature = SUPPORT_FLAGS
    # Annotations only: no value, so nothing is defined on the class.
    _attr_native_target_temperature: float | None
    _attr_native_current_temperature: float | None
    if _NATIVE_TEMPERATURE_ATTRS:
        _attr_native_temperature_unit: str = UnitOfTemperature.CELSIUS
    else:
        _attr_temperature_unit: str = UnitOfTemperature.CELSIUS
    _attr_hvac_modes: list[HVACMode] = SUPPORTED_HVAC_MODES
    _attr_fan_modes: list[str] = SUPPORTED_FAN_MODES
    _attr_fan_mode: str | None = FAN_AUTO
    _attr_swing_mode: str | None = SWING_VERTICAL_AUTO
    _attr_swing_modes: list[str] | None = SUPPORT_SWING_MODES
    _attr_swing_horizontal_mode: str | None = SWING_HORIZONTAL_AUTO
    _attr_swing_horizontal_modes: list[str] | None = SUPPORT_SWING_HORIZONTAL_MODES
    # 0.5 K is what the wire format carries: the setpoint byte is
    # int(PresetTemp / 0.5), which truncates. Without declaring the step, HA
    # offers 0.1 K and the unit silently drops the remainder - 21.4 arrives as
    # 21.0. The unit itself works in whole degrees and rounds a half up, unless
    # a fed room temperature carries the half (see _reconcile_half_step). A
    # target_offset that isn't a multiple of 0.5 still shifts the
    # displayed target off the grid; that is the offset's job, and it stays
    # visible rather than the UI promising a resolution the device lacks.
    _attr_target_temperature_step: float = 0.5
    _attr_preset_modes: list[str] | None = None
    _attr_preset_mode: str | None = None
    _attr_translation_key = "mitsubishi_wf_rac"
    # The unit itself: it carries the device's name and adds nothing of its own.
    _attr_name: str | None = None

    def __init__(self, device: Device) -> None:
        """Initialize the climate entity."""
        super().__init__(device)
        maximum = device.options.get(
            CONF_PREDICTIVE_HEATING_MAX, DEFAULT_MAX_PREDICTIVE_OFFSET
        )
        self._prediction = (
            PredictiveHeating(float(maximum))
            if device.options.get(CONF_PREDICTIVE_HEATING) is True
            and isinstance(maximum, (int, float))
            and math.isfinite(maximum)
            and maximum >= 0.25
            else None
        )
        self._prediction_reading: tuple[State, float] | None = None
        self._cancel_prediction_timer: Callable[[], None] | None = None
        self._attr_unique_id = self.coordinator.airco_id_lower
        capabilities = device.airco.Capabilities
        features = SUPPORT_FLAGS
        # The away preset is the way into Home Leave; HomeLeaveModeSelect in
        # select.py is deprecated and only still there for installations that
        # have it enabled. Same capability gate as that select.
        if capabilities.vacant_property:
            features |= ClimateEntityFeature.PRESET_MODE
            self._attr_preset_modes = [PRESET_NONE, PRESET_AWAY]
        # The left/right vane and 3D auto belong to the model line: the
        # manufacturer's table has both off for the ceiling cassettes, which
        # have no horizontal vane to aim.
        if capabilities.wind_direction_lr:
            features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
        else:
            self._attr_swing_horizontal_mode = None
            self._attr_swing_horizontal_modes = None
        if not capabilities.entrust:
            self._attr_swing_modes = _without_3d_auto(SUPPORT_SWING_MODES)
            if self._attr_swing_horizontal_modes is not None:
                self._attr_swing_horizontal_modes = _without_3d_auto(
                    SUPPORT_SWING_HORIZONTAL_MODES
                )
        self._attr_supported_features = features
        self._apply_state()

    async def async_added_to_hass(self) -> None:
        """Register with the coordinator and publish the first state."""
        await super().async_added_to_hass()
        if self._prediction is not None:
            self.async_on_remove(self._clear_prediction)
        source = self._external_temperature_source
        stored = await self.async_get_last_extra_data()
        self._restore_half_step(stored)
        if source is None:
            self._restore_external_temperature_override(stored)
        else:
            # A source's current state is more authoritative than restore data:
            # the latter can be stale precisely when the source stopped reporting.
            self._set_external_temperature_from_sources()
            if (
                self._external_temperature_override is None
                and _stored_external_temperature_is_set(stored)
            ):
                # Something was armed before this reload and the source has
                # nothing usable to put in its place. The frames that fed the
                # unit went out in the previous life of the coordinator, so it
                # cannot know the unit is still holding that value - only this
                # entity's restored state says so.
                self.coordinator.request_external_temperature_release()
            watched = [source]
            fallback = self._external_temperature_fallback_source
            if fallback is not None:
                watched.append(fallback)
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, watched, self._handle_external_temperature_source_change
                )
            )
        # No async_write_ha_state() here: the platform writes the state itself
        # once this returns.
        self._apply_state()

    @property
    def _external_temperature_source(self) -> str | None:
        """Return the configured source, treating a legacy blank as unset."""
        source = self.coordinator.options.get(CONF_EXTERNAL_TEMPERATURE_SOURCE)
        return source if isinstance(source, str) and source else None

    @property
    def _external_temperature_fallback_source(self) -> str | None:
        """Return the fallback source, which only counts next to a main source."""
        if self._external_temperature_source is None:
            return None
        source = self.coordinator.options.get(CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE)
        return source if isinstance(source, str) and source else None

    def _external_temperature_from_source_state(
        self, state: State | None, offset: float = 0.0
    ) -> tuple[float, float] | None:
        """Return a usable reading before and after protocol rounding.

        The offset is added before snapping, so what is compared and sent is
        the corrected value.
        """
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            actual = (
                TemperatureConverter.convert(
                    float(state.state),
                    state.attributes.get(
                        ATTR_UNIT_OF_MEASUREMENT, UnitOfTemperature.CELSIUS
                    ),
                    UnitOfTemperature.CELSIUS,
                )
                + offset
            )
        except (TypeError, ValueError):
            # Returning None clears the override rather than holding the last
            # good value: a source producing garbage is a source that is not
            # measuring the room, which is the same situation as unavailable.
            _LOGGER.warning(
                "Clearing the external temperature override: source state %s is unusable",
                state.state,
            )
            return None

        # Compare protocol values, not raw sensor precision: otherwise tiny
        # changes which encode identically would keep waking the write carrier.
        # Reject extremes before multiplying to avoid overflow on bad readings.
        if not (
            EXTERNAL_TEMPERATURE_MIN - 0.125
            <= actual
            <= EXTERNAL_TEMPERATURE_MAX + 0.125
        ):
            _LOGGER.warning(
                "Clearing the external temperature override: source value %s °C is "
                "outside the encodable range of %s..%s °C",
                actual,
                EXTERNAL_TEMPERATURE_MIN,
                EXTERNAL_TEMPERATURE_MAX,
            )
            return None
        value = round(actual * 4) / 4
        if not EXTERNAL_TEMPERATURE_MIN <= value <= EXTERNAL_TEMPERATURE_MAX:
            return None
        return actual, value

    def _set_external_temperature_override(
        self, temperature: float | None, *, from_source: bool = False
    ) -> None:
        """Arm an override and immediately publish its integration-side state."""
        self._external_temperature_override = temperature
        self._external_temperature_from_source = from_source and temperature is not None
        self.coordinator.set_external_temperature_override(temperature)
        self._reconcile_half_step()
        self._apply_state()
        self._refresh_prediction()
        self.async_write_ha_state()

    def _set_external_temperature_from_sources(self, *, decided: bool = False) -> None:
        """Arm the main source's value, else the fallback's, else release.

        Both are read from the state machine rather than from the event that
        woke us: either one changing can change which of them is in use. Only
        a changed protocol value is armed, so a switch between sources that
        lands on the same value costs no frame.

        decided says a source reported, as opposed to the setup looking at a
        source that has not yet: only then does an unusable reading count as
        the feed having stopped for a restored half step.
        """
        main = self._external_temperature_source
        if main is None:
            return
        state = self.hass.states.get(main)
        reading = self._external_temperature_from_source_state(state)
        active = EXTERNAL_TEMPERATURE_SOURCE_MAIN
        fallback = self._external_temperature_fallback_source
        if reading is None and fallback is not None:
            offset = self.coordinator.options.get(
                CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET, 0.0
            )
            state = self.hass.states.get(fallback)
            reading = self._external_temperature_from_source_state(
                state,
                float(offset) if isinstance(offset, (int, float)) else 0.0,
            )
            active = EXTERNAL_TEMPERATURE_SOURCE_FALLBACK
        temperature = None if reading is None else reading[1]
        if reading is None:
            active = EXTERNAL_TEMPERATURE_SOURCE_NONE
        if self._prediction is not None:
            self._prediction_reading = (
                (state, reading[0])
                if state is not None and reading is not None
                else None
            )
        source_changed = active != self.coordinator.external_temperature_active_source
        if source_changed:
            self.coordinator.set_external_temperature_active_source(active)
        if decided:
            self._half_feed_settled = True
        if temperature != self._external_temperature_override:
            self._set_external_temperature_override(temperature, from_source=True)
        elif source_changed:
            self._apply_state()
            self._refresh_prediction()
            self.async_write_ha_state()
        elif self._prediction is not None:
            self._refresh_prediction()

    @callback
    def _clear_prediction(self) -> None:
        """Discard the correction and cancel pending aging on reset or removal."""
        if self._prediction is not None:
            self._prediction.reset()
            self.coordinator.external_temperature.set_predictive_offset(0.0)
        self._stop_prediction_timer()

    @callback
    def _stop_prediction_timer(self) -> None:
        """Cancel any aging callback that is still waiting to run."""
        if self._cancel_prediction_timer is not None:
            self._cancel_prediction_timer()
            self._cancel_prediction_timer = None

    @callback
    def _refresh_prediction(self) -> None:
        """Update the correction carried by the existing temperature feed."""
        prediction = self._prediction
        if prediction is None:
            return
        feed = self.coordinator.external_temperature
        reading = self._prediction_reading
        if (
            reading is None
            or self._attr_hvac_mode != HVACMode.HEAT
            or not self.available
            or feed.wire_value is None
            or (dt_util.utcnow() - reading[0].last_reported).total_seconds()
            > PREDICTIVE_SOURCE_MAX_AGE
        ):
            self._clear_prediction()
            return
        source, temperature = reading
        prediction.update(
            monotonic(),
            source.entity_id,
            temperature,
            self._displayed_target_temperature(HVACMode.HEAT),
            heating=self._attr_hvac_action == HVACAction.HEATING,
            defrosting=self._attr_hvac_action == HVACAction.DEFROSTING,
        )
        feed.set_predictive_offset(prediction.offset)
        if not prediction.offset:
            self._stop_prediction_timer()
        elif self._cancel_prediction_timer is None:
            self._cancel_prediction_timer = async_call_later(
                self.hass, PREDICTIVE_REFRESH_SECONDS, self._prediction_timer_elapsed
            )

    @callback
    def _prediction_timer_elapsed(self, _when: datetime) -> None:
        """Age the correction when an on-change sensor stops reporting."""
        self._cancel_prediction_timer = None
        self._refresh_prediction()

    @callback
    def _handle_external_temperature_source_change(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Keep the override tied to the sources' availability and values."""
        self._set_external_temperature_from_sources(decided=True)

    def _restore_external_temperature_override(
        self, stored: ExtraStoredData | None
    ) -> None:
        """Re-arm the override recorded before the last restart or reload.

        Restoring only arms it integration-side - the unit is not told anything
        here. The next outgoing frame carries the value, and until one has, the
        override counts as unapplied (Device.external_temperature_applied).
        """
        if stored is None:
            return
        as_dict = stored.as_dict()
        restored = as_dict.get("external_temperature_override")
        if restored is None:
            return
        if as_dict.get("from_source"):
            # Reached only when no source is configured now, so the source that
            # armed this is gone - taking it out of the options is how a user
            # hands control back to the unit, and re-arming here would ignore
            # that (#218).
            _LOGGER.debug(
                "Dropping the restored external temperature override: it came "
                "from a source entity that is no longer configured"
            )
            # Dropping it here only stops us sending it again. The unit was
            # last told that value and holds it until a frame says otherwise,
            # so the release has to be asked for.
            self.coordinator.request_external_temperature_release()
            return
        try:
            value = float(restored)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Ignoring unreadable stored external temperature override: %r", restored
            )
            return
        # Range-checked here rather than left to the encoder: a value outside
        # the encodable span raises on every frame it is put into, which would
        # take down the command path and the operation-data request with it -
        # and it would do so on every restart, with nothing pointing at the
        # stored value as the cause.
        if not EXTERNAL_TEMPERATURE_MIN <= value <= EXTERNAL_TEMPERATURE_MAX:
            _LOGGER.warning(
                "Ignoring stored external temperature override %s °C: outside the "
                "encodable range of %s..%s °C",
                value,
                EXTERNAL_TEMPERATURE_MIN,
                EXTERNAL_TEMPERATURE_MAX,
            )
            return
        self._external_temperature_override = value
        self.coordinator.set_external_temperature_override(value)

    def _restore_half_step(self, stored: ExtraStoredData | None) -> None:
        """Take the remembered half step back into the feed.

        Whether it still holds is decided against the unit's reported setpoint
        and the feed state by the first _reconcile_half_step().
        """
        if stored is None:
            return
        restored = stored.as_dict().get("half_step")
        if isinstance(restored, (int, float)) and not isinstance(restored, bool):
            self.coordinator.external_temperature.half_step = float(restored)
            self._half_feed_settled = self._external_temperature_source is None

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """What async_added_to_hass() reads back after a restart or reload."""
        return ExternalTemperatureOverrideData(
            self._external_temperature_override,
            self._external_temperature_from_source,
            self.coordinator.external_temperature.half_step,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the armed override, visible without calling the action.

        Display only - the value that survives a restart is the one in
        extra_restore_state_data above.
        """
        attrs = dict(super().extra_state_attributes or {})
        if self._external_temperature_override is not None:
            attrs["external_temperature_override"] = self._external_temperature_override
        return attrs

    def _min_temp_for_mode(self, hvac_mode: HVACMode) -> float:
        """Minimum setpoint depends on hvac_mode.

        The manufacturer's operable table ('21 SRK-T-324) gives 18-30C
        throughout, but cooling goes lower on every model. PresetTempRange2
        models go further per the app's own table: Auto/Cool/Dry to 16, Heat
        to 10 - that heating floor is unconfirmed on hardware. A unit with
        Home Leave takes a plain heating setpoint down to the Home Leave
        temperature as well and reports Home Leave by itself below 18C.
        """
        capabilities = self.coordinator.airco.Capabilities
        if hvac_mode == HVACMode.HEAT and (
            capabilities.vacant_property or capabilities.preset_temp_range_2
        ):
            return HOME_LEAVE_TEMP_HEAT
        if capabilities.preset_temp_range_2 and hvac_mode in (
            HVACMode.COOL,
            HVACMode.DRY,
            HVACMode.AUTO,
        ):
            return 16
        return 16 if hvac_mode == HVACMode.COOL else 18

    def _max_temp_for_mode(self, hvac_mode: HVACMode) -> float:
        """Return the highest setpoint this hvac_mode allows.

        Depends on hvac_mode for PresetTempRange2 models - see
        _min_temp_for_mode. A unit with Home Leave takes a plain cooling
        setpoint up to the Home Leave temperature, which it then reports as
        Home Leave by itself.
        """
        capabilities = self.coordinator.airco.Capabilities
        if capabilities.preset_temp_range_2 and hvac_mode in (
            HVACMode.COOL,
            HVACMode.DRY,
        ):
            return 33
        if capabilities.vacant_property and hvac_mode == HVACMode.COOL:
            return HOME_LEAVE_TEMP_COOL
        return 30

    def _setpoint_range_for_mode(
        self, hvac_mode: HVACMode | None
    ) -> tuple[float, float]:
        """The range a setpoint is held to before it is sent.

        A regulating mode is held to its own range; off, fan-only and an
        unreadable mode get the union, since the value applies to whichever
        mode comes next. The union is where the advertised range starts too,
        because climate validates against it before this entity sees hvac_mode.
        """
        if hvac_mode in REGULATING_HVAC_MODES:
            return (
                self._min_temp_for_mode(hvac_mode),
                self._max_temp_for_mode(hvac_mode),
            )
        return (
            min(self._min_temp_for_mode(mode) for mode in REGULATING_HVAC_MODES),
            max(self._max_temp_for_mode(mode) for mode in REGULATING_HVAC_MODES),
        )

    def _writing_mode(self, hvac_mode: HVACMode | None) -> HVACMode:
        """The mode a setpoint for this hvac_mode is actually written in.

        A call naming a regulating mode switches to it. Off leaves the unit on
        the mode it keeps underneath, and that is what the value lands in and
        what _update_state() reads it back with. That underlying mode can be
        fan-only itself, which has no setpoint range of its own.
        """
        if hvac_mode in REGULATING_HVAC_MODES:
            return hvac_mode
        return self._hvac_mode_from_operation

    def _offset_for_target(self, hvac_mode: HVACMode | None) -> float:
        """The target offset a setpoint for this mode is written with."""
        return self._resolve_target_offset(self._writing_mode(hvac_mode))

    def _displayed_setpoint_range(
        self, hvac_mode: HVACMode | None
    ) -> tuple[float, float]:
        """The setpoint range in the numbers the card shows.

        The device is held to _setpoint_range_for_mode(); what the user sets
        and reads back is that value plus the target offset, so the bounds have
        to move with it, or a setpoint at the edge passes validation and comes
        back one offset away from what was asked for.

        For a mode with no range of its own the shift happens per mode and the
        union comes after, because each mode carries its own offset. Home
        Assistant reads min_temp/max_temp and rejects on its own before the
        entity sees the call, so a union shifted by one mode's offset would
        reject a setpoint that is legal in the mode the call switches to, with
        no second chance to correct it.
        """
        if hvac_mode in REGULATING_HVAC_MODES:
            offset = self._resolve_target_offset(hvac_mode)
            return (
                self._min_temp_for_mode(hvac_mode) + offset,
                self._max_temp_for_mode(hvac_mode) + offset,
            )
        shifted = [
            (
                self._min_temp_for_mode(mode) + self._resolve_target_offset(mode),
                self._max_temp_for_mode(mode) + self._resolve_target_offset(mode),
            )
            for mode in REGULATING_HVAC_MODES
        ]
        return min(low for low, _ in shifted), max(high for _, high in shifted)

    def _advertised_range(self) -> tuple[float, float]:
        """The range HA validates against, and the one the slider offers.

        The union of every mode's own range, each carrying its target offset
        since that is the number the card shows. It is also the range a
        setpoint is accepted in: a value the current mode cannot hold goes to
        that mode's nearest limit instead of being refused.
        """
        return self._displayed_setpoint_range(None)

    @property
    def min_temp(self) -> float:
        """Return the lowest setpoint any of this unit's modes allows."""
        return self._advertised_range()[0]

    @property
    def max_temp(self) -> float:
        """Return the highest setpoint any of this unit's modes allows."""
        return self._advertised_range()[1]

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        set_temp = kwargs[ATTR_TEMPERATURE]

        # The service schema coerces hvac_mode to the enum without checking
        # it against the modes this entity offers.
        requested_hvac_mode: HVACMode | None = kwargs.get(ATTR_HVAC_MODE)
        if requested_hvac_mode is not None:
            self._valid_mode_or_raise("hvac", requested_hvac_mode, self.hvac_modes)

        target_hvac_mode = (
            requested_hvac_mode
            if requested_hvac_mode is not None
            else self._attr_hvac_mode
        )
        target_hvac_mode = (
            HVACMode.OFF if target_hvac_mode is None else target_hvac_mode
        )
        min_temp, max_temp = self._displayed_setpoint_range(target_hvac_mode)

        # min_temp/max_temp advertise the union over every mode, so the card
        # and clients that boost to max_temp offer values this mode cannot
        # hold: 31 in heating, 10 in cooling. Refusing them would leave the
        # unit on its previous setpoint, which may be a standby one, so a value
        # inside the advertised range goes to the mode's nearest limit. Only a
        # value outside it - which Home Assistant normally rejects before the
        # entity sees the call - is refused below.
        advertised_min, advertised_max = self._advertised_range()
        if advertised_min <= set_temp <= advertised_max:
            set_temp = max(min_temp, min(max_temp, set_temp))

        if set_temp < min_temp:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="temperature_below_minimum",
                translation_placeholders={
                    "temperature": str(set_temp),
                    "min_temp": str(min_temp),
                    "hvac_mode": str(target_hvac_mode),
                },
            )

        if set_temp > max_temp:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="temperature_above_maximum",
                translation_placeholders={
                    "temperature": str(set_temp),
                    "max_temp": str(max_temp),
                    "hvac_mode": str(target_hvac_mode),
                },
            )

        # The unit regulates against its own return-air reading, which is
        # biased against the room. The target offset compensates that on the
        # wire while the displayed target_temperature stays what was asked
        # for - CONF_INDOOR_OFFSET is a separate, display-only correction and
        # is not what is subtracted here. Resolved against the mode the value
        # lands in, since cooling and heating have opposite-sign bias.
        target_temp = set_temp - self._offset_for_target(target_hvac_mode)
        # Cannot bite when the call names a regulating mode: the bounds checked
        # above are then that mode's own, shifted by the same offset just
        # subtracted. It is here for off and fan-only, where the range
        # deliberately spans every regulating mode and the value can
        # land outside the range of the one it is written in.
        device_low, device_high = self._setpoint_range_for_mode(
            self._writing_mode(target_hvac_mode)
        )
        target_temp = max(device_low, min(device_high, target_temp))

        # Home Assistant validates the advertised range but not the step, so a
        # value between two halves arrives here intact - and the frame would
        # truncate it, turning 21.4 into 21.0 rather than the 21.5 it is
        # nearer to. Rounded rather than refused: the unit cannot hold it
        # either way, and an automation that has always sent tenths should not
        # start failing over it.
        wire_temp = round(target_temp * 2) / 2
        # The unit rounds a half-degree setpoint up. While a room temperature
        # is fed, the half is carried by that value instead: the whole degree
        # below goes out and the fed room is lowered by half a degree (see
        # ExternalTemperatureFeed.corrected).
        if (
            self._prediction is not None
            and self._attr_hvac_mode == HVACMode.HEAT
            and (
                target_hvac_mode != HVACMode.HEAT
                or set_temp != self._displayed_target_temperature(HVACMode.HEAT)
            )
        ):
            self._clear_prediction()
        feed = self.coordinator.external_temperature
        previous_half_step = feed.half_step
        if wire_temp % 1 and self._feed_regulates(target_hvac_mode):
            wire_temp = float(math.floor(wire_temp))
            feed.half_step = wire_temp
        else:
            feed.half_step = None
        opts: dict[AirconCommands, Any] = {AirconCommands.PresetTemp: wire_temp}

        if requested_hvac_mode is not None:
            opts.update(self._hvac_mode_params(target_hvac_mode))

        await self._queue_counted(opts, previous_half_step=previous_half_step)

    async def _queue_counted(
        self,
        params: dict[AirconCommands, Any],
        *,
        previous_half_step: float | None = None,
    ) -> None:
        """Send a command that decides the half step, shielding it from reconcile."""
        if self._half_writes == 0:
            self._inflight_half_step = previous_half_step
        self._half_writes += 1
        try:
            await self.coordinator.async_queue_command(params)
        finally:
            self._half_writes -= 1
            if self._half_writes == 0:
                inflight = self._inflight_half_step
                self._inflight_half_step = None
                if (
                    inflight is not None
                    and self.coordinator.external_temperature.half_step != inflight
                    and float(self.coordinator.airco.PresetTemp) == inflight
                ):
                    self._apply_state()
                    if self.hass is not None:
                        self.async_write_ha_state()

    async def _queue_with_half_step(
        self, params: dict[AirconCommands, Any], hvac_mode: HVACMode
    ) -> None:
        """Send a command that carries the setpoint a held half step needs.

        A command that is going out anyway - switching on, changing the mode -
        takes the setpoint with it, so no write of its own follows. Switching
        off carries nothing: a unit that is off does not regulate, and every
        write takes the unit's write lock.
        """
        if hvac_mode != self._attr_hvac_mode:
            self._clear_prediction()
        previous_half_step = self.coordinator.external_temperature.half_step
        if hvac_mode != HVACMode.OFF:
            params = {**params, **self._half_step_setpoint(hvac_mode)}
        await self._queue_counted(params, previous_half_step=previous_half_step)

    def _half_step_setpoint(self, hvac_mode: HVACMode) -> dict[AirconCommands, Any]:
        """The setpoint a command for this mode must carry, and the step it leaves."""
        feed = self.coordinator.external_temperature
        setpoint = float(self.coordinator.airco.PresetTemp)
        eligible = self._feed_regulates(hvac_mode)
        if feed.half_step is not None and setpoint == feed.half_step:
            if eligible:
                return {}
            feed.half_step = None
            return {AirconCommands.PresetTemp: setpoint + 0.5}
        if feed.half_step is None and eligible and setpoint % 1:
            feed.half_step = float(math.floor(setpoint))
            return {AirconCommands.PresetTemp: feed.half_step}
        return {}

    def _feed_regulates(self, hvac_mode: HVACMode) -> bool:
        """Whether the unit regulates on a room temperature we feed it in a mode."""
        return (
            hvac_mode in (HVACMode.COOL, HVACMode.HEAT, HVACMode.DRY)
            and self.coordinator.external_temperature.wire_value is not None
        )

    @callback
    def _reconcile_half_step(self) -> None:
        """Keep the remembered half step in line with the unit and the feed.

        The step only holds while the unit reports exactly the whole degree it
        was given: any other setpoint was set from the app or the remote, and
        is shown as it is. It also only holds while a room temperature is fed
        in cooling, heating or drying - when that stops, the half itself is
        written, so the setpoint stays what was asked for and the unit does
        its own rounding; and when it starts under a half-degree setpoint, the
        setpoint is rewritten as the whole degree below. Neither happens while
        the unit is off, and the first waits for the feed's own decision after
        a restart. Both go through the command queue like any other
        setpoint write, and are not repeated while one is in flight.
        """
        if self._half_writes:
            return
        feed = self.coordinator.external_temperature
        airco = self.coordinator.airco
        setpoint = float(airco.PresetTemp)
        if feed.half_step is not None and setpoint != feed.half_step:
            feed.half_step = None
        try:
            mode = self._hvac_mode_from_operation
        except IndexError:
            # A mode the entity cannot name; _apply_state() reports that.
            return
        if feed.wire_value is not None or feed.blocked or feed.ignored:
            self._half_feed_settled = True
        # Nothing is written to a unit that is off: it does not regulate, the
        # write would take its write lock, and the command that switches it on
        # carries the right setpoint (see _half_step_setpoint).
        if airco.Operation is False:
            return
        regulates = self._feed_regulates(mode)
        if feed.half_step is not None:
            if not regulates and self._half_feed_settled:
                self._write_half_step(setpoint + 0.5)
        elif regulates and setpoint % 1:
            feed.half_step = float(math.floor(setpoint))
            self._write_half_step(feed.half_step)

    def _write_half_step(self, setpoint: float) -> None:
        """Write the setpoint a half step change calls for, in the background."""
        self._half_writes += 1
        self.coordinator.config_entry.async_create_background_task(
            self.hass,
            self._async_write_half_step(setpoint),
            f"{DOMAIN} half step {self.coordinator.entry_id}",
        )

    async def _async_write_half_step(self, setpoint: float) -> None:
        try:
            await self.coordinator.async_queue_command(
                {AirconCommands.PresetTemp: setpoint}
            )
        except HomeAssistantError as ex:
            # A step that could not be written is dropped or retried by the
            # next reconcile, against what the unit reports then.
            _LOGGER.debug("Could not write the half step setpoint: %s", ex)
        finally:
            self._half_writes -= 1
            feed = self.coordinator.external_temperature
            if feed.half_step is not None and (
                float(self.coordinator.airco.PresetTemp) != feed.half_step
            ):
                feed.half_step = None
            self._apply_state()
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._reconcile_half_step()
        self._apply_state()
        self._refresh_prediction()
        self.async_write_ha_state()

    @staticmethod
    def _hvac_mode_params(hvac_mode: HVACMode) -> dict[AirconCommands, Any]:
        """Return the command parameters that put the unit into a mode."""
        if hvac_mode == HVACMode.OFF:
            # The block already carries the unit's mode; naming it again would
            # overwrite one another client set while a write-lock retry waited.
            return {AirconCommands.Operation: False}
        return {
            AirconCommands.OperationMode: HVAC_TRANSLATION[hvac_mode],
            AirconCommands.Operation: True,
        }

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set new target fan mode."""
        await self.coordinator.async_queue_command(
            {AirconCommands.AirFlow: FAN_MODE_TRANSLATION[fan_mode]}
        )

    async def async_turn_on(self) -> None:
        """Turn the entity on."""
        try:
            mode = self._hvac_mode_from_operation
        except IndexError:
            mode = HVACMode.OFF
        await self._queue_with_half_step({AirconCommands.Operation: True}, mode)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        params = self._hvac_mode_params(hvac_mode)
        if hvac_mode == HVACMode.OFF:
            params = {**params, **self._cancel_self_clean()}
        await self._queue_with_half_step(params, hvac_mode)

    def _cancel_self_clean(self) -> dict[AirconCommands, Any]:
        """The cancel bit, if the unit is drying its coil after a stop.

        Switching off a unit that is already off and running its self-clean
        ends the run: the official app sends this bit when its off button is
        pressed again while it shows the cleaning, and nothing else.
        """
        if self._self_clean_running(self.coordinator.airco):
            return {AirconCommands.IsSelfCleanReset: True}
        return {}

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set new target swing operation."""
        _swing_auto = swing_mode == SWING_3D_AUTO
        if _swing_auto:
            await self.coordinator.async_queue_command(
                {
                    AirconCommands.Entrust: _swing_auto,
                }
            )
        else:
            await self.coordinator.async_queue_command(
                {
                    AirconCommands.WindDirectionUD: SWING_MODE_TRANSLATION[swing_mode],
                    AirconCommands.Entrust: False,
                }
            )

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        """Set new target horizontal swing operation."""
        swing_mode = swing_horizontal_mode
        _swing_auto = swing_mode == SWING_3D_AUTO
        if _swing_auto:
            await self.coordinator.async_queue_command(
                {
                    AirconCommands.Entrust: _swing_auto,
                }
            )
        else:
            await self.coordinator.async_queue_command(
                {
                    AirconCommands.WindDirectionLR: SWING_HORIZONTAL_MODE_TRANSLATION[
                        swing_mode
                    ],
                    AirconCommands.Entrust: False,
                }
            )

    async def async_set_external_temperature(
        self, temperature: float | None = None
    ) -> None:
        """Arm an external room temperature override, or revert to the sensor.

        Reverting means the unit's own internal sensor; the valid range of an
        armed value is enforced by the service schema.

        Arming only: nothing is sent from here. The value rides along on the
        next frame that goes out anyway - the operation-data request once a
        cycle, or any command in between - and the same is true of clearing
        it, since a frame without an override carries 0xFF and puts the unit
        back on its own sensor. Clearing keeps the carrier up until such a
        frame has gone out (Device.set_external_temperature_override): the
        unit holds the last value it was given, so dropping the carrier the
        moment the override goes would leave nothing to tell it otherwise.

        A command frame of this action's own would cost more than the wait.
        Byte 5 has no set-bit, so it cannot be written on its own: the frame
        carrying it also re-asserts power, mode, fan speed, setpoint and both
        vane axes, which is what ends a running self-clean cycle. It would
        also take the unit's 60-second write lock, and a source sensor
        reporting every minute would hold that lock permanently, locking the
        official app out for as long as the override is in use.

        The frame it rides on is the operation-data request, which the
        coordinator starts asking for while an override is armed - the
        override subscribes to a segment itself, exactly like an enabled
        diagnostic sensor does (see ExternalTemperatureFeed._sync_carrier).
        """
        if temperature is not None and self._external_temperature_source is not None:
            # Two writers would make the service result immediately temporary
            # and leave users guessing which one controls the unit.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="external_temperature_source_configured",
            )
        self._half_feed_settled = True
        self._set_external_temperature_override(temperature)

    async def async_turn_off(self) -> None:
        """Turn the entity off, ending a self-clean run if one is going."""
        await self.coordinator.async_queue_command(
            {AirconCommands.Operation: False, **self._cancel_self_clean()}
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Enter or leave the unit's Home Leave mode.

        The unit has no single "away" command: it enters the mode on the away
        target of the direction it is running in, so the current hvac_mode
        decides. Auto, dry and fan-only have no such target - name the
        direction with set_temperature and a hvac_mode instead.
        """
        if preset_mode == PRESET_NONE:
            # A scene restoring "none" after its own setpoint must not
            # overwrite that setpoint when the unit is not in Home Leave.
            if self._attr_preset_mode != PRESET_AWAY:
                return
            # Offset-corrected like every other setpoint: NORMAL_TEMP is what
            # the card should read afterwards, not what goes on the wire - sent
            # raw, _update_state() would add the offset back and leave the card
            # showing 21 plus it. Held to the device's range too, which a
            # user's own request never is: this value is ours, and an offset
            # can push it under the mode's floor. Never below
            # HOME_LEAVE_SETPOINT_CEILING either, nor above
            # NORMAL_RANGE_CEILING: the unit reports Home Leave for any
            # setpoint under the one and from 31 on in cooling. An offset of
            # +3.5 or more reaches the floor in cooling and on a model whose
            # heating starts at 10; a negative one reaches the cooling top.
            low, high = self._setpoint_range_for_mode(
                self._writing_mode(self._attr_hvac_mode)
            )
            low = max(low, HOME_LEAVE_SETPOINT_CEILING)
            high = min(high, NORMAL_RANGE_CEILING)
            normal_temp = NORMAL_TEMP - self._offset_for_target(self._attr_hvac_mode)
            await self.coordinator.async_queue_command(
                {AirconCommands.PresetTemp: max(low, min(high, normal_temp))}
            )
            return

        if self._attr_hvac_mode == HVACMode.COOL:
            away_temp = HOME_LEAVE_TEMP_COOL
        elif self._attr_hvac_mode == HVACMode.HEAT:
            away_temp = self.coordinator.home_leave_heat_setpoint
        else:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="preset_away_needs_cool_or_heat",
                translation_placeholders={"hvac_mode": str(self._attr_hvac_mode)},
            )

        await self.coordinator.async_queue_command(
            {
                AirconCommands.Operation: True,
                AirconCommands.OperationMode: HVAC_TRANSLATION[self._attr_hvac_mode],
                AirconCommands.PresetTemp: away_temp,
            }
        )

    def _require_home_leave_mode_capability(self) -> None:
        if not self.coordinator.airco.Capabilities.home_leave_mode:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="home_leave_mode_not_supported",
            )

    async def async_request_home_leave_mode_status(self) -> None:
        """See Device.async_request_home_leave_mode_status.

        Verified live against the official app's own display.
        """
        self._require_home_leave_mode_capability()
        await self.coordinator.async_request_home_leave_mode_status()

    async def async_set_home_leave_mode(
        self,
        temp_rule_cooling: float,
        temp_setting_cooling: float,
        air_flow_cooling: int,
        temp_rule_heating: float,
        temp_setting_heating: float,
        air_flow_heating: int,
    ) -> None:
        """See Device.async_set_home_leave_mode - verified live."""
        self._require_home_leave_mode_capability()
        await self.coordinator.async_set_home_leave_mode(
            HomeLeaveModeSetting(
                TempRule=temp_rule_cooling,
                TempSetting=temp_setting_cooling,
                AirFlow=air_flow_cooling,
            ),
            HomeLeaveModeSetting(
                TempRule=temp_rule_heating,
                TempSetting=temp_setting_heating,
                AirFlow=air_flow_heating,
            ),
        )

    def _set_temperatures(
        self, *, target: float | None = None, current: float | None = None
    ) -> None:
        """Store the setpoint and room reading under the right attribute names."""
        if _NATIVE_TEMPERATURE_ATTRS:
            self._attr_native_target_temperature = target
            self._attr_native_current_temperature = current
        else:
            self._attr_target_temperature = target
            self._attr_current_temperature = current

    def _mark_state_unknown(self) -> None:
        # All of it, not just hvac_mode: _update_state() writes the setpoint
        # and the room reading before it reaches the fields that can fail, so
        # leaving the rest in place would show a freshly updated temperature
        # and a stale action next to a state the entity itself calls unknown.
        self._attr_hvac_mode = None
        self._attr_hvac_action = None
        self._set_temperatures()
        self._attr_fan_mode = None
        self._attr_swing_mode = None
        self._attr_swing_horizontal_mode = None
        self._attr_preset_mode = None

    def _displayed_target_temperature(self, mode: HVACMode) -> float:
        """Read the requested setpoint in Home Assistant's Celsius scale."""
        setpoint = self.coordinator.airco.PresetTemp
        target = setpoint + self._resolve_target_offset(mode)
        half_step = self.coordinator.external_temperature.half_step
        if (half_step is not None and setpoint == half_step) or (
            self._inflight_half_step is not None
            and setpoint == self._inflight_half_step
        ):
            target += 0.5
        return target

    def _update_state(self) -> None:
        """Private update attributes."""
        airco = self.coordinator.airco

        # Apply indoor offset
        indoor_offset = self.coordinator.options.get(CONF_INDOOR_OFFSET, 0.0)
        # Both the displayed hvac_mode and the target_offset resolution need
        # the underlying cool/heat mode, so it's computed once here and shared
        # between them.
        mode_from_operation = self._hvac_mode_from_operation
        # Mirror the subtraction in async_set_temperature() so the displayed
        # target_temperature agrees with what the user set - PresetTemp itself
        # holds the offset-lowered value that was actually sent to the device.
        target = self._displayed_target_temperature(mode_from_operation)
        # While the unit is regulating on a temperature someone supplied, that
        # value is the room and the card shows it - see
        # Device.external_temperature_room_value. What the unit reports back
        # is what it was handed, overshoot correction included, which is why
        # the Indoor Temperature sensor (still verbatim) and the card disagree
        # exactly then and only then - by the correction.
        # Otherwise the reading is the unit's, plus the calibration offset -
        # which is suspended while an override is in effect, because it
        # corrects the unit's own return-air sensor and that sensor is out of
        # the loop just then.
        room = self.coordinator.external_temperature_room_value
        if room is not None:
            current = room
        else:
            current = airco.IndoorTemp + (
                0.0 if self.coordinator.external_temperature_applied else indoor_offset
            )
        self._set_temperatures(target=target, current=current)
        # Named rather than left to index past the end of the list: the library
        # says so itself when it could not read the unit's fan step, and a sixth
        # fan mode here would otherwise turn that marker into a real one and
        # lose the unknown state without a sound.
        if airco.AirFlow == AIRFLOW_UNKNOWN:
            raise IndexError("the unit reported a fan step pywfrac cannot read")
        self._attr_fan_mode = list(FAN_MODE_TRANSLATION.keys())[airco.AirFlow]
        self._attr_swing_mode = (
            SWING_3D_AUTO
            if airco.Entrust
            else list(SWING_MODE_TRANSLATION.keys())[airco.WindDirectionUD]
        )
        self._attr_swing_horizontal_mode = (
            SWING_3D_AUTO
            if airco.Entrust
            else list(SWING_HORIZONTAL_MODE_TRANSLATION.keys())[airco.WindDirectionLR]
        )
        self._attr_hvac_mode = mode_from_operation

        if airco.Operation is False:
            self._attr_hvac_mode = HVACMode.OFF
            self._attr_hvac_action = (
                HVACAction.DRYING if self._self_clean_running(airco) else HVACAction.OFF
            )
        else:
            self._attr_hvac_action = self._determine_hvac_action(airco)

        # Read back from the same Vacant bit HomeLeaveModeSelect uses, so the
        # two never disagree - including when the mode was entered from the
        # official app or the IR remote.
        if self.supported_features & ClimateEntityFeature.PRESET_MODE:
            self._attr_preset_mode = PRESET_AWAY if airco.Vacant else PRESET_NONE

    @staticmethod
    def _self_clean_running(airco: Aircon) -> bool:
        """Whether a switched-off unit is drying its coil after a stop.

        Models that list self-clean go on running for a while after being
        switched off, to dry the indoor heat exchanger, and set a bit in the
        status block while they do. The official app only reads that bit on
        those models, so neither does this; on others it is never set.
        """
        return bool(
            airco.Capabilities.self_clean_operation and airco.IsSelfCleanOperation
        )

    def _determine_hvac_action(self, airco: Aircon) -> HVACAction | None:
        """Determine the current HVAC action from operation mode and state.

        CoolHotJudge reflects the unit's own AUTO logic and is inverted - the
        parser reads (content[8] & 8) == 0, so a true CoolHotJudge is HEATING.
        CompressorRunning separates "on" from "running", so a satisfied
        setpoint reports IDLE. Defrosting (the status byte bit, the indoor coil as
        fallback when the unit gives no status byte, see defrost_detected()) and the hot start (fan held back
        until the indoor coil is warm) can both happen with the
        compressor stopped, so they are checked before it. A missing value
        (None) falls through to the logic below.

        A unit with a reduced state block reports neither the compressor flag
        nor CoolHotJudge (#431), so the mode is all there is: heating and
        cooling follow it, and auto has no direction to name.
        """
        _mode = airco.OperationMode

        if _mode == 3:
            return HVACAction.FAN

        if _mode == 4:
            return HVACAction.DRYING

        if self.coordinator.reduced_status_block:
            if _mode == 2:
                return HVACAction.HEATING
            if _mode == 1:
                return HVACAction.COOLING
            return None

        # Both only exist in heating; a value carried over from before a switch
        # to cooling must not outlive it.
        heating = _mode == 2 or (_mode == 0 and airco.CoolHotJudge)

        if heating and defrost_detected(airco) is True:
            return HVACAction.DEFROSTING

        if heating and airco.HotStart:
            return HVACAction.PREHEATING

        if not airco.CompressorRunning:
            return HVACAction.IDLE

        # AUTO leaves the direction to the unit, so ask it what it picked.
        if _mode == 0:
            return HVACAction.HEATING if airco.CoolHotJudge else HVACAction.COOLING

        if _mode == 1:
            return HVACAction.COOLING

        return HVACAction.HEATING
