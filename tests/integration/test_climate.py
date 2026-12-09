"""Tests for target_offset symmetry between the write path
(async_set_temperature) and the read-back path (_update_state). Without this,
a non-zero CONF_TARGET_OFFSET makes target_temperature permanently disagree
with what the user set, which trips automations' `state_attr(...) != desired`
guards into a set_temperature re-send loop. The "Target" temperature sensor
displays the same setpoint and is covered here too, since it has to resolve
the offset exactly like the climate entity. Needs the `hass` fixture (Device
is a DataUpdateCoordinator), hence tests/integration/ rather than tests/unit/.
"""

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import (
    AIRFLOW_UNKNOWN,
    SERVICE_DATA_INDOOR_COIL_RAW,
    AirconCommands,
    HomeLeaveModeSetting,
)

from custom_components.mitsubishi_wf_rac import climate as climate_module
from custom_components.mitsubishi_wf_rac.climate import AircoClimate
from custom_components.mitsubishi_wf_rac.const import (
    ATTR_TARGET_TEMPERATURE,
    CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET,
    CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE,
    CONF_EXTERNAL_TEMPERATURE_SOURCE,
    CONF_INDOOR_OFFSET,
    CONF_LIMIT_SETPOINT,
    CONF_OVERSHOOT_COOL,
    CONF_TARGET_OFFSET,
    CONF_TARGET_OFFSET_COOL,
    CONF_TARGET_OFFSET_HEAT,
    DOMAIN,
    FAN_MODE_TRANSLATION,
    HOME_LEAVE_SETPOINT_CEILING,
    HOME_LEAVE_TEMP_COOL,
    HOME_LEAVE_TEMP_HEAT,
    HVAC_TRANSLATION,
    NORMAL_TEMP,
)
from custom_components.mitsubishi_wf_rac.coordinator import Device
from custom_components.mitsubishi_wf_rac.sensor import TemperatureSensor
from homeassistant.components.climate.const import (
    PRESET_AWAY,
    PRESET_NONE,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.restore_state import RestoredExtraData


def _set_options(device: Device, options: dict[str, object]) -> None:
    # ConfigEntry.options is a read-only mappingproxy, so tests set the offsets
    # the same way the options flow does - through async_update_entry(), merged
    # onto whatever is already there.
    device.hass.config_entries.async_update_entry(
        device.config_entry,
        options={**device.config_entry.options, **options},
    )


@pytest.fixture
async def device(hass):
    # The climate paths use per-entry target offsets, so each test needs
    # options it can tailor without a full integration setup.
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.add_to_hass(hass)
    dev = Device(
        hass,
        entry,
        "Test AC",
        "127.0.0.1",
        51443,
        "device-id",
        "operator-id",
        "airco-id",
    )
    dev._api = AsyncMock()
    yield dev
    await dev.async_shutdown()


async def test_set_temperature_subtracts_target_offset(device):
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_temperature(temperature=23)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 22


async def test_update_state_re_adds_target_offset(device):
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    device.airco.PresetTemp = 22
    entity = AircoClimate(device)

    entity._update_state()

    assert entity.target_temperature == 23


async def test_target_offset_zero_is_identity(device):
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_temperature(temperature=23)
    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 23

    device.airco.PresetTemp = 23
    entity._update_state()
    assert entity.target_temperature == 23


#
# CONF_TARGET_OFFSET_COOL/_HEAT are optional per-mode overrides that must
# fall back to the single CONF_TARGET_OFFSET when unset (None, not 0.0),
# so that existing installs configuring only target_offset keep behaving
# identically across all hvac_modes.


@pytest.mark.parametrize(
    ("hvac_mode", "override_key"),
    [
        (HVACMode.COOL, CONF_TARGET_OFFSET_COOL),
        (HVACMode.DRY, CONF_TARGET_OFFSET_COOL),
        (HVACMode.HEAT, CONF_TARGET_OFFSET_HEAT),
    ],
)
async def test_resolve_target_offset_uses_override_when_set(
    device, hvac_mode, override_key
):
    _set_options(device, {CONF_TARGET_OFFSET: 1.0, override_key: 2.5})
    entity = AircoClimate(device)

    assert entity._resolve_target_offset(hvac_mode) == 2.5


@pytest.mark.parametrize(
    "hvac_mode",
    [HVACMode.COOL, HVACMode.DRY, HVACMode.HEAT],
)
async def test_resolve_target_offset_falls_back_when_override_unset(device, hvac_mode):
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    entity = AircoClimate(device)

    assert entity._resolve_target_offset(hvac_mode) == 1.0


@pytest.mark.parametrize(
    "hvac_mode",
    [HVACMode.AUTO, HVACMode.FAN_ONLY, HVACMode.OFF],
)
async def test_resolve_target_offset_ignores_overrides_for_other_modes(
    device, hvac_mode
):
    # AUTO/FAN_ONLY/OFF never had per-mode behaviour asked for them - they
    # must always use the global value even when both overrides are set.
    _set_options(
        device,
        {
            CONF_TARGET_OFFSET: 1.0,
            CONF_TARGET_OFFSET_COOL: 2.5,
            CONF_TARGET_OFFSET_HEAT: -2.5,
        },
    )
    entity = AircoClimate(device)

    assert entity._resolve_target_offset(hvac_mode) == 1.0


#
# Regression guard for the 2026.9.1-beta2 fix: the write path (subtract) and
# the read-back path (add) must resolve the *same* offset for the same mode,
# or target_temperature permanently disagrees with what was requested and
# automations re-send the command in a loop. This must hold per-mode now
# that the offset resolution depends on hvac_mode.


@pytest.mark.parametrize(
    ("hvac_mode", "override_key", "offset"),
    [
        (HVACMode.COOL, CONF_TARGET_OFFSET_COOL, 1.5),
        (HVACMode.DRY, CONF_TARGET_OFFSET_COOL, 1.5),
        (HVACMode.HEAT, CONF_TARGET_OFFSET_HEAT, -1.5),
        (HVACMode.AUTO, None, 0.5),
    ],
)
async def test_round_trip_symmetry_per_mode(device, hvac_mode, override_key, offset):
    if override_key is not None:
        _set_options(device, {override_key: offset})
    else:
        _set_options(device, {CONF_TARGET_OFFSET: offset})
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_temperature(temperature=23, hvac_mode=hvac_mode)

    sent = device.async_queue_command.call_args.args[0]
    device.airco.PresetTemp = sent[AirconCommands.PresetTemp]
    device.airco.OperationMode = HVAC_TRANSLATION[hvac_mode]
    entity._update_state()

    assert entity.target_temperature == 23


async def test_round_trip_symmetry_survives_unit_being_off(device):
    # airco.OperationMode still reports the underlying cool/heat mode while
    # airco.Operation is False (unit off) - the offset resolution must use
    # that underlying mode, not the OFF hvac_mode the entity reports.
    _set_options(
        device,
        {CONF_TARGET_OFFSET: 0.0, CONF_TARGET_OFFSET_HEAT: -2.0},
    )
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_temperature(temperature=21, hvac_mode=HVACMode.HEAT)
    sent = device.async_queue_command.call_args.args[0]

    device.airco.PresetTemp = sent[AirconCommands.PresetTemp]
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.HEAT]
    device.airco.Operation = False
    entity._update_state()

    assert entity.target_temperature == 21


#
# The target temperature sensor shows the same setpoint as the climate entity,
# derived from the same PresetTemp, so it has to resolve the offset the same
# way. Adding only the global CONF_TARGET_OFFSET there made the two disagree
# by the difference as soon as a per-mode override was configured.


@pytest.mark.parametrize(
    ("hvac_mode", "override_key", "offset"),
    [
        (HVACMode.COOL, CONF_TARGET_OFFSET_COOL, 1.5),
        (HVACMode.DRY, CONF_TARGET_OFFSET_COOL, 1.5),
        (HVACMode.HEAT, CONF_TARGET_OFFSET_HEAT, -1.5),
        (HVACMode.AUTO, None, 0.5),
    ],
)
async def test_target_sensor_matches_climate_entity(
    device, hvac_mode, override_key, offset
):
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    if override_key is not None:
        _set_options(device, {override_key: offset})
    else:
        _set_options(device, {CONF_TARGET_OFFSET: offset})
    device.airco.PresetTemp = 22
    device.airco.OperationMode = HVAC_TRANSLATION[hvac_mode]

    climate = AircoClimate(device)
    sensor = TemperatureSensor(device, ATTR_TARGET_TEMPERATURE, False)
    climate._update_state()
    sensor._update_state()

    assert sensor._attr_native_value == 22 + offset
    assert sensor._attr_native_value == climate.target_temperature


def _service_entity(device) -> AircoClimate:
    """A climate entity wired up enough to write its own state.

    The override actions refresh the entity right away rather than waiting for
    the next poll, so unlike the read-path tests these need hass and an
    entity_id on the entity.
    """
    entity = AircoClimate(device)
    entity.hass = device.hass
    entity.entity_id = "climate.test_ac"
    return entity


def _mark_reached_the_unit(device, temperature: float) -> None:
    """Put the device in the state that follows a frame carrying the override:
    the frame recorded what it wrote, byte 5 echoes it back, and the pushed
    indoor-temperature segment decodes that same byte."""
    raw = round(temperature * 4) + 59
    device.external_temperature._written.append(raw)
    device.airco.ControllerRoomTempRaw = raw
    device.airco.IndoorTemp = temperature


async def test_set_external_temperature_arms_without_sending_anything(device):
    # The action never sends a frame of its own, not even in a mode that could
    # use the value right away: byte 5 cannot be written on its own, so the
    # frame would re-assert every other setting and take the write lock for a
    # minute. It rides along on the next frame instead.
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=18.7)

    assert entity._external_temperature_override == 18.7
    assert device.external_temperature_override == 18.7
    device.async_queue_command.assert_not_awaited()


async def test_arming_an_override_switches_the_operation_data_request_on(device):
    # No diagnostic sensor is enabled here: the override subscribes on its own
    # behalf, so the request that carries it starts going out.
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=18.7)

    assert SERVICE_DATA_INDOOR_COIL_RAW in set(device.async_contexts())

    await entity.async_set_external_temperature(temperature=None)

    assert SERVICE_DATA_INDOOR_COIL_RAW not in set(device.async_contexts())


async def test_update_state_uses_indoor_temp_without_override(device):
    _set_options(device, {CONF_INDOOR_OFFSET: 1.5})
    device.airco.IndoorTemp = 22.0
    entity = AircoClimate(device)

    entity._update_state()

    assert entity.current_temperature == 23.5


async def test_update_state_shows_the_value_the_unit_is_being_fed(device):
    # Whoever supplied the value has said what the room is, so that is what the
    # card shows - not the unit's echo of it, which carries the overshoot
    # correction rather than the room. The calibration offset drops out too: it
    # corrects the unit's own sensor, which is not what the unit is regulating
    # on any more.
    _set_options(device, {CONF_INDOOR_OFFSET: 1.5})
    device.airco.IndoorTemp = 22.0
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=20.0)
    _mark_reached_the_unit(device, 20.0)
    entity._update_state()

    assert entity.current_temperature == 20.0


async def test_update_state_keeps_indoor_temp_until_the_override_is_sent(device):
    # Armed but not yet carried by any frame - the case after a restart. The
    # unit is still regulating on its own sensor, so that is what is shown.
    _set_options(device, {CONF_INDOOR_OFFSET: 1.5})
    device.airco.IndoorTemp = 22.0
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=20.0)
    entity._update_state()

    assert entity.current_temperature == 23.5


async def test_update_state_shows_a_source_even_before_the_unit_uses_it(device):
    # Deciding whether to switch the unit on is exactly when someone reads the
    # room temperature off the card, and that is a moment when the unit is not
    # using the supplied value - nothing writes byte 5 while it is off. A
    # source keeps measuring the room regardless, so it is shown anyway; the
    # unit's own sensor means least just then, with no air moving past it.
    _set_options(device, {CONF_INDOOR_OFFSET: 1.5})
    _with_external_temperature_source(device)
    device.airco.IndoorTemp = 22.0
    device.airco.Operation = False
    entity = _service_entity(device)

    device.set_external_temperature_override(20.0)
    entity._update_state()

    assert entity.current_temperature == 20.0
    # The override is still correctly reported as not in effect.
    assert device.external_temperature_applied is False


async def test_update_state_follows_the_newest_value_while_one_is_in_flight(device):
    # A source sensor feeding the action reports a new value every cycle, and
    # the unit only picks it up on the next frame. The card is showing the
    # room, not the unit's progress towards it, so it follows the newest value
    # rather than waiting a cycle - and the calibration offset stays out of it
    # throughout, because the unit's own sensor is out of the loop.
    _set_options(device, {CONF_INDOOR_OFFSET: 1.5})
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=20.0)
    _mark_reached_the_unit(device, 20.0)
    await entity.async_set_external_temperature(temperature=20.25)
    entity._update_state()

    assert entity.current_temperature == 20.25

    _mark_reached_the_unit(device, 20.25)
    entity._update_state()

    assert entity.current_temperature == 20.25


async def test_update_state_keeps_the_offset_while_the_unit_is_off_or_fan_only(device):
    # Nothing writes byte 5 in those modes, so the unit is on its own sensor
    # however the override is armed - and its own sensor is what the offset
    # calibrates.
    _set_options(device, {CONF_INDOOR_OFFSET: 1.5})
    device.airco.IndoorTemp = 22.0
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=20.0)

    for operation, mode in (
        (False, HVAC_TRANSLATION[HVACMode.COOL]),
        (True, HVAC_TRANSLATION[HVACMode.FAN_ONLY]),
    ):
        device.airco.Operation = operation
        device.airco.OperationMode = mode
        entity._update_state()

        assert entity.current_temperature == 23.5


async def test_set_external_temperature_none_clears_override(device):
    # Clearing needs no frame of its own either: the next one to go out
    # carries 0xFF, which is what puts the unit back on its own sensor.
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=20.0)
    await entity.async_set_external_temperature(temperature=None)

    assert entity._external_temperature_override is None
    assert device.external_temperature_override is None
    device.async_queue_command.assert_not_awaited()


async def test_set_external_temperature_arms_while_the_unit_is_off(device):
    # Nothing to defer: the value sits armed and goes out with whatever frame
    # comes next, whether or not the unit can use it yet.
    device.airco.Operation = False
    device.async_queue_command = AsyncMock()
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=20.0)

    assert entity._external_temperature_override == 20.0
    device.async_queue_command.assert_not_awaited()


async def test_current_temperature_shows_the_room_not_the_bent_value(device):
    # With an overshoot configured the unit is handed a value that is
    # deliberately not the room, and it reports that value back. The card has
    # to show the room the user supplied instead - otherwise the correction
    # would look like the room got colder.
    _set_options(device, {CONF_OVERSHOOT_COOL: 1.0})
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=22.0)
    # What a frame carrying the bent value leaves behind.
    _mark_reached_the_unit(device, 21.0)
    entity._update_state()

    assert entity.current_temperature == 22.0


@pytest.mark.parametrize("overshoot", [0.0, 1.0])
async def test_current_temperature_does_not_move_with_the_overshoot(device, overshoot):
    # The reading used to switch source depending on whether an overshoot was
    # set, which moved the displayed room temperature by the correction when an
    # unrelated option changed - and every automation comparing it against a
    # threshold inherited that silently.
    _set_options(device, {CONF_OVERSHOOT_COOL: overshoot})
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    entity = _service_entity(device)

    await entity.async_set_external_temperature(temperature=22.0)
    # What a frame carrying the value - bent or not - leaves behind.
    _mark_reached_the_unit(device, 22.0 - overshoot)
    entity._update_state()

    assert entity.current_temperature == 22.0


def _with_external_temperature_source(device: Device) -> str:
    source = "sensor.living_room_temperature"
    _set_options(device, {CONF_EXTERNAL_TEMPERATURE_SOURCE: source})
    return source


async def test_external_temperature_source_arms_from_its_current_state(device):
    source = _with_external_temperature_source(device)
    device.hass.states.async_set(
        source, "68", {ATTR_UNIT_OF_MEASUREMENT: UnitOfTemperature.FAHRENHEIT}
    )
    entity = _service_entity(device)
    entity.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData({"external_temperature_override": 19.25})
    )

    await _add_and_remove(entity)

    # Source state wins over stored service data, including across reloads.
    assert entity._external_temperature_override == 20.0
    assert device.external_temperature_override == 20.0


@pytest.mark.parametrize("missing_state", [STATE_UNAVAILABLE, STATE_UNKNOWN])
async def test_external_temperature_source_fails_safe_for_unusable_states(
    device, missing_state
):
    source = _with_external_temperature_source(device)
    device.hass.states.async_set(source, "20.12", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()

    device.hass.states.async_set(source, missing_state)
    await device.hass.async_block_till_done()

    assert entity._external_temperature_override is None
    assert device.external_temperature_override is None
    entity._call_on_remove_callbacks()


async def test_external_temperature_source_fails_safe_when_entity_disappears(device):
    source = _with_external_temperature_source(device)
    device.hass.states.async_set(source, "20", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()

    device.hass.states.async_remove(source)
    await device.hass.async_block_till_done()

    assert entity._external_temperature_override is None
    entity._call_on_remove_callbacks()


async def test_external_temperature_source_follows_state_changes(device):
    source = _with_external_temperature_source(device)
    device.hass.states.async_set(source, "20", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()

    device.hass.states.async_set(source, "20.3", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await device.hass.async_block_till_done()

    assert entity._external_temperature_override == 20.25
    entity._call_on_remove_callbacks()


async def test_external_temperature_source_ignores_a_repeated_protocol_value(device):
    source = _with_external_temperature_source(device)
    device.hass.states.async_set(source, "20.12", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    set_override = MagicMock(wraps=device.set_external_temperature_override)
    device.set_external_temperature_override = set_override
    await entity.async_added_to_hass()

    device.hass.states.async_set(source, "20.10", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await device.hass.async_block_till_done()

    assert entity._external_temperature_override == 20.0
    set_override.assert_called_once_with(20.0)
    entity._call_on_remove_callbacks()


@pytest.mark.parametrize(
    "bad_state",
    [
        "not a number",
        # Encodable range is -15.25..48.25 °C; anything else raises in the
        # encoder on every frame it would go into.
        "120",
    ],
)
async def test_external_temperature_source_clears_on_an_unusable_value(
    device, bad_state
):
    # Deliberately the same outcome as unavailable: a source producing garbage
    # is not measuring the room either, and holding the last good value would
    # leave the unit regulating on a reading nothing stands behind.
    source = _with_external_temperature_source(device)
    device.hass.states.async_set(source, "20", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()
    assert entity._external_temperature_override == 20.0

    device.hass.states.async_set(source, bad_state, {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await device.hass.async_block_till_done()

    assert entity._external_temperature_override is None
    assert device.external_temperature_override is None
    entity._call_on_remove_callbacks()


def _with_fallback(device: Device, offset: float | None = None) -> tuple[str, str]:
    main = "sensor.living_room_temperature"
    fallback = "sensor.hallway_temperature"
    options: dict = {
        CONF_EXTERNAL_TEMPERATURE_SOURCE: main,
        CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE: fallback,
    }
    if offset is not None:
        options[CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET] = offset
    _set_options(device, options)
    return main, fallback


async def test_fallback_source_takes_over_and_hands_back(device):
    main, fallback = _with_fallback(device, offset=-1.0)
    states = device.hass.states
    states.async_set(main, "21", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    states.async_set(fallback, "23", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()
    assert entity._external_temperature_override == 21.0
    assert device.external_temperature_active_source == "main"

    # Main gone: the fallback reading plus its offset is what gets armed.
    states.async_set(main, STATE_UNAVAILABLE)
    await device.hass.async_block_till_done()
    assert entity._external_temperature_override == 22.0
    assert device.external_temperature_override == 22.0
    assert device.external_temperature_active_source == "fallback"

    # The fallback follows its own changes while it is in use.
    states.async_set(fallback, "23.5", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await device.hass.async_block_till_done()
    assert entity._external_temperature_override == 22.5

    # Main back: it wins again.
    states.async_set(main, "20", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    await device.hass.async_block_till_done()
    assert entity._external_temperature_override == 20.0
    assert device.external_temperature_active_source == "main"
    entity._call_on_remove_callbacks()


async def test_both_sources_unusable_releases_the_unit(device):
    main, fallback = _with_fallback(device)
    states = device.hass.states
    states.async_set(main, STATE_UNKNOWN)
    states.async_set(fallback, "22", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()
    assert entity._external_temperature_override == 22.0
    assert device.external_temperature_active_source == "fallback"

    states.async_set(fallback, STATE_UNAVAILABLE)
    await device.hass.async_block_till_done()

    assert entity._external_temperature_override is None
    assert device.external_temperature_override is None
    assert device.external_temperature_active_source == "none"
    entity._call_on_remove_callbacks()


async def test_unusable_main_value_falls_back_too(device):
    main, fallback = _with_fallback(device)
    states = device.hass.states
    states.async_set(main, "120", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    states.async_set(fallback, "22", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()

    assert entity._external_temperature_override == 22.0
    entity._call_on_remove_callbacks()


async def test_fallback_offset_pushing_out_of_range_releases(device):
    main, fallback = _with_fallback(device, offset=10.0)
    states = device.hass.states
    states.async_set(main, STATE_UNAVAILABLE)
    states.async_set(fallback, "45", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    await entity.async_added_to_hass()

    assert entity._external_temperature_override is None
    assert device.external_temperature_active_source == "none"
    entity._call_on_remove_callbacks()


async def test_switching_source_with_the_same_value_sends_nothing_new(device):
    main, fallback = _with_fallback(device)
    states = device.hass.states
    states.async_set(main, "21", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    states.async_set(fallback, "21", {ATTR_UNIT_OF_MEASUREMENT: "°C"})
    entity = _service_entity(device)
    set_override = MagicMock(wraps=device.set_external_temperature_override)
    device.set_external_temperature_override = set_override
    await entity.async_added_to_hass()
    set_override.reset_mock()

    states.async_set(main, STATE_UNAVAILABLE)
    await device.hass.async_block_till_done()

    set_override.assert_not_called()
    assert device.external_temperature_active_source == "fallback"
    entity._call_on_remove_callbacks()


async def test_fallback_is_ignored_without_a_main_source(device):
    _set_options(
        device,
        {CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE: "sensor.hallway_temperature"},
    )
    device.hass.states.async_set(
        "sensor.hallway_temperature", "22", {ATTR_UNIT_OF_MEASUREMENT: "°C"}
    )
    entity = _service_entity(device)
    await entity.async_added_to_hass()

    assert entity._external_temperature_override is None
    entity._call_on_remove_callbacks()


async def test_set_external_temperature_refuses_values_with_configured_source(device):
    _with_external_temperature_source(device)
    entity = _service_entity(device)

    with pytest.raises(ServiceValidationError) as refused:
        await entity.async_set_external_temperature(temperature=20.0)
    assert refused.value.translation_key == "external_temperature_source_configured"
    assert refused.value.generate_message is True


async def test_set_external_temperature_allows_clearing_with_configured_source(device):
    _with_external_temperature_source(device)
    entity = _service_entity(device)
    entity._set_external_temperature_override(20.0)

    await entity.async_set_external_temperature(temperature=None)

    assert entity._external_temperature_override is None


def _restoring_entity(device, restored: dict[str, float | str | None]) -> AircoClimate:
    entity = _service_entity(device)
    entity.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData(restored)
    )
    return entity


async def test_removing_the_source_clears_what_it_had_armed(device):
    # Reported in #218: taking the source back out of the options reloads the
    # entry, and the restore path used to re-arm the value the source had left
    # behind - so the unit went on regulating on a reading nobody was updating
    # any more, and only an explicit empty call cleared it.
    entity = _service_entity(device)
    entity.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData(
            {"external_temperature_override": 19.25, "from_source": True}
        )
    )

    await _add_and_remove(entity)

    assert entity._external_temperature_override is None
    assert device.external_temperature.override is None


async def test_an_action_driven_override_still_survives_a_restart(device):
    # The other half of the same rule: what an automation armed is the user's
    # standing intent and must come back, because nothing else re-sends it.
    entity = _restoring_entity(
        device, {"external_temperature_override": 19.25, "from_source": False}
    )

    await _add_and_remove(entity)

    assert entity._external_temperature_override == 19.25


async def _add_and_remove(entity: AircoClimate) -> None:
    await entity.async_added_to_hass()
    # Added by hand rather than through a platform, so the coordinator
    # listener has to be released the same way - see tests/integration/
    # test_entity.py.
    entity._call_on_remove_callbacks()


async def test_restore_state_restores_external_temperature_override(device):
    entity = _restoring_entity(device, {"external_temperature_override": 19.25})

    await _add_and_remove(entity)

    assert entity._external_temperature_override == 19.25
    assert device.external_temperature.override == 19.25
    # Restored, not sent: nothing has told the unit about it yet.
    assert device.external_temperature_applied is False


@pytest.mark.parametrize("restored", [60.0, -30.0, "unavailable"])
async def test_restore_state_ignores_an_unusable_override(device, restored):
    # Out of range is not merely useless: encoding it raises, and it would do
    # so on every frame, taking the write path down with it after every restart.
    entity = _restoring_entity(device, {"external_temperature_override": restored})

    await _add_and_remove(entity)

    assert entity._external_temperature_override is None
    assert device.external_temperature.override is None


async def test_target_temperature_step_matches_the_wire_format(device):
    """0.5 K, because the setpoint byte is int(PresetTemp / 0.5) - offering
    0.1 K in the UI would promise a resolution the unit truncates away."""
    assert AircoClimate(device).target_temperature_step == 0.5


async def test_preset_mode_absent_without_the_vacant_capability(device):
    device.airco.Capabilities = replace(
        device.airco.Capabilities, vacant_property=False
    )

    entity = AircoClimate(device)

    assert not entity.supported_features & ClimateEntityFeature.PRESET_MODE
    assert entity.preset_modes is None


async def test_preset_mode_follows_the_vacant_bit(device):
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    entity = AircoClimate(device)
    assert entity.supported_features & ClimateEntityFeature.PRESET_MODE
    assert entity.preset_modes == [PRESET_NONE, PRESET_AWAY]

    device.airco.Vacant = True
    entity._update_state()
    assert entity.preset_mode == PRESET_AWAY

    device.airco.Vacant = False
    entity._update_state()
    assert entity.preset_mode == PRESET_NONE


@pytest.mark.parametrize(
    ("hvac_mode", "expected_temp"),
    [(HVACMode.COOL, HOME_LEAVE_TEMP_COOL), (HVACMode.HEAT, HOME_LEAVE_TEMP_HEAT)],
)
async def test_set_preset_away_sends_the_away_target_of_the_running_direction(
    device, hvac_mode, expected_temp
):
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[hvac_mode]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    await entity.async_set_preset_mode(PRESET_AWAY)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == expected_temp
    assert sent[AirconCommands.OperationMode] == HVAC_TRANSLATION[hvac_mode]


@pytest.mark.parametrize(
    ("temp_setting", "expected_temp"),
    [
        (None, HOME_LEAVE_TEMP_HEAT),
        (16.0, 16.0),
        (17.5, 17.5),
        # 18 and above would not register as Home Leave, below 10 is
        # unconfirmed on hardware.
        (18.0, HOME_LEAVE_TEMP_HEAT),
        (5.0, HOME_LEAVE_TEMP_HEAT),
    ],
)
async def test_away_heat_follows_the_units_home_leave_setting(
    device, temp_setting, expected_temp
):
    """Any heating setpoint below 18 C makes the unit report Home Leave, so
    away can use the TempSetting the Smart M-Air app shows (#401)."""
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.HEAT]
    device.airco.HomeLeaveModeForHeating = (
        None
        if temp_setting is None
        else HomeLeaveModeSetting(TempRule=0.0, TempSetting=temp_setting, AirFlow=1)
    )
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    await entity.async_set_preset_mode(PRESET_AWAY)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == expected_temp


@pytest.mark.parametrize("hvac_mode", [HVACMode.AUTO, HVACMode.DRY, HVACMode.FAN_ONLY])
async def test_set_preset_away_refuses_a_direction_it_cannot_name(device, hvac_mode):
    """Auto, dry and fan-only have no away target to send - the direction has
    to come from HomeLeaveModeSelect instead of being guessed at."""
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[hvac_mode]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    with pytest.raises(ServiceValidationError):
        await entity.async_set_preset_mode(PRESET_AWAY)

    device.async_queue_command.assert_not_called()


async def test_set_preset_none_restores_a_normal_setpoint(device):
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    device.airco.Vacant = True
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    await entity.async_set_preset_mode(PRESET_NONE)

    sent = device.async_queue_command.call_args.args[0]
    assert sent == {AirconCommands.PresetTemp: NORMAL_TEMP}


async def test_set_preset_none_outside_home_leave_sends_nothing(device):
    """A scene restores preset none after its own setpoint; that setpoint stays."""
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    device.airco.Vacant = False
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    await entity.async_set_preset_mode(PRESET_NONE)

    device.async_queue_command.assert_not_called()


async def test_turning_off_does_not_name_the_operation_mode(device):
    """The block carries the unit's mode; naming it could undo another client's."""
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_hvac_mode(HVACMode.OFF)
    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.Operation: False
    }

    await entity.async_set_temperature(temperature=22.0, hvac_mode=HVACMode.OFF)
    sent = device.async_queue_command.call_args.args[0]
    assert AirconCommands.OperationMode not in sent
    assert sent[AirconCommands.Operation] is False


async def test_turning_on_names_the_mode(device):
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_hvac_mode(HVACMode.HEAT)

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.OperationMode: HVAC_TRANSLATION[HVACMode.HEAT],
        AirconCommands.Operation: True,
    }


#
# pywfrac 0.1.3 reports a fan nibble it cannot decode as AIRFLOW_UNKNOWN,
# one past the end of FAN_MODE_TRANSLATION. Up to 0.1.1 the same nibble
# arrived as -1 and the list index quietly returned the last mode, so the
# pin is what makes this reachable at all.


async def test_unknown_fan_step_leaves_the_entity_constructed(device):
    device.airco.AirFlow = AIRFLOW_UNKNOWN
    device._record_reachable()

    # Constructing must not raise: the platform would never finish setting up
    # and the entry would load without a climate entity at all.
    entity = AircoClimate(device)

    # The unit answered and still takes commands, so only this entity's state
    # is unknown - the device stays as available as it was.
    assert entity.hvac_mode is None
    assert device.last_update_success is True


async def test_unknown_fan_step_is_recognised_by_name(device, monkeypatch):
    """Not left to the list index: a sixth fan mode would swallow the marker.

    AIRFLOW_UNKNOWN is one past the end of today's five modes, so indexing
    happens to raise. Add a mode and it stops - the marker would read as a
    real fan step and the unknown state would disappear without a sound.
    """
    monkeypatch.setattr(
        climate_module,
        "FAN_MODE_TRANSLATION",
        {**FAN_MODE_TRANSLATION, "sixth": 5},
    )
    device.airco.AirFlow = AIRFLOW_UNKNOWN

    with pytest.raises(IndexError):
        AircoClimate(device)._update_state()


#
# The device is held to its own range; what the user sets and reads back is
# that value plus the target offset. Advertising the device's range and
# clamping the converted value afterwards accepted a request the unit could
# not hold: with a +1 offset a requested 16 became 15, was clamped back to 16
# and read back as 17.


async def test_the_offset_moves_the_range_the_card_offers(device):
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    entity = AircoClimate(device)

    assert (entity.min_temp, entity.max_temp) == (17.0, 31.0)

    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(temperature=16.0)


async def test_a_setpoint_at_the_offset_edge_reaches_the_unit_unclamped(device):
    """The lowest value the card offers survives the trip to the unit and back."""
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_temperature(temperature=17.0)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 16.0

    device.airco.PresetTemp = sent[AirconCommands.PresetTemp]
    entity._update_state()
    assert entity.target_temperature == 17.0


async def test_a_mode_switching_call_is_not_measured_against_another_modes_offset(
    device,
):
    """An off unit advertises every mode's range, each with its own offset.

    Home Assistant reads min_temp/max_temp and rejects out-of-range calls
    itself, before the entity can measure them against the mode being switched
    to. Shifting the whole range by the underlying mode's offset would
    therefore refuse a setpoint that is perfectly legal in the mode the call
    turns on - here a cooling offset moving the heating ceiling.
    """
    _set_options(device, {CONF_TARGET_OFFSET: 0.0, CONF_TARGET_OFFSET_COOL: -3.0})
    device.airco.Operation = False
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    # Cooling's floor moves down with its own offset, heating's ceiling stays.
    assert (entity.min_temp, entity.max_temp) == (13.0, 30.0)

    await entity.async_set_temperature(temperature=29.0, hvac_mode=HVACMode.HEAT)

    # Heating takes the general offset, so it goes out unchanged.
    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 29.0


async def test_a_setpoint_sent_in_fan_only_is_held_to_every_modes_range(device):
    """Fan-only has no setpoint range of its own, so the union applies.

    The value is stored for whichever regulating mode is turned on next, and
    fan-only takes the general offset because no per-mode one covers it.
    """
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.FAN_ONLY]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    assert entity._attr_hvac_mode == HVACMode.FAN_ONLY
    assert (entity.min_temp, entity.max_temp) == (17.0, 31.0)

    await entity.async_set_temperature(temperature=17.0)

    # 17 - 1, and the union floor of 16 lets it through unclamped.
    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 16.0


async def test_an_off_unit_writes_the_setpoint_with_the_underlying_modes_offset(
    device,
):
    """The offset that goes out has to be the one the read-back adds again.

    While the unit is off the value lands in the mode it keeps underneath, and
    that is what _update_state() reads it back with. Resolving OFF against the
    general offset instead moved the displayed target the moment the command
    landed.
    """
    _set_options(device, {CONF_TARGET_OFFSET: 0.0, CONF_TARGET_OFFSET_COOL: 2.0})
    device.airco.Operation = False
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_temperature(temperature=24.0)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 22.0

    device.airco.PresetTemp = sent[AirconCommands.PresetTemp]
    entity._update_state()
    assert entity.target_temperature == 24.0


async def test_leaving_home_leave_lands_on_the_normal_setpoint_the_card_shows(device):
    """The restored setpoint is offset-corrected like any other.

    Sent raw, the read-back would add the offset on top and leave the card
    showing NORMAL_TEMP plus it.
    """
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    device.airco.Vacant = True
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    await entity.async_set_preset_mode(PRESET_NONE)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == NORMAL_TEMP - 1.0

    device.airco.PresetTemp = sent[AirconCommands.PresetTemp]
    entity._update_state()
    assert entity.target_temperature == NORMAL_TEMP


@pytest.mark.parametrize(
    ("hvac_mode", "range_2"),
    [(HVACMode.COOL, False), (HVACMode.HEAT, True)],
)
async def test_leaving_home_leave_never_lands_back_in_it(device, hvac_mode, range_2):
    """A large offset must not take the normal setpoint under 18 C, where
    the unit reports Home Leave again - in cooling on every model, in heating
    where the range reaches down to 10."""
    _set_options(device, {CONF_TARGET_OFFSET: 5.0})
    device.airco.Capabilities = replace(
        device.airco.Capabilities, vacant_property=True, preset_temp_range_2=range_2
    )
    device.airco.Vacant = True
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[hvac_mode]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    await entity.async_set_preset_mode(PRESET_NONE)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == HOME_LEAVE_SETPOINT_CEILING


@pytest.mark.parametrize(
    ("vacant", "expected"),
    [(True, (10.0, 31.0)), (False, (16.0, 30.0))],
)
async def test_the_advertised_range_is_the_accepted_range(device, vacant, expected):
    """Home Leave units advertise 10-31 and accept all of it; others keep 16-30."""
    device.airco.Capabilities = replace(
        device.airco.Capabilities, vacant_property=vacant, preset_temp_range_2=False
    )
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    assert (entity.min_temp, entity.max_temp) == expected

    for hvac_mode, edge in ((HVACMode.HEAT, expected[0]), (HVACMode.COOL, expected[1])):
        if (hvac_mode == HVACMode.HEAT) and not vacant:
            edge = 18.0
        await entity.async_set_temperature(temperature=edge, hvac_mode=hvac_mode)
        sent = device.async_queue_command.call_args.args[0]
        assert sent[AirconCommands.PresetTemp] == edge


async def test_a_home_leave_unit_sends_a_low_heating_setpoint_as_a_plain_setpoint(
    device,
):
    device.airco.Capabilities = replace(device.airco.Capabilities, vacant_property=True)
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.HEAT]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    await entity.async_set_temperature(temperature=17.0)

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.PresetTemp: 17.0
    }


async def test_a_unit_without_home_leave_still_refuses_a_low_heating_setpoint(device):
    device.airco.Capabilities = replace(
        device.airco.Capabilities, vacant_property=False, preset_temp_range_2=False
    )
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.HEAT]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    with pytest.raises(ServiceValidationError) as refused:
        await entity.async_set_temperature(temperature=17.0)

    assert refused.value.translation_key == "temperature_below_minimum"
    device.async_queue_command.assert_not_awaited()


async def test_the_offset_moves_the_home_leave_range_with_it(device):
    _set_options(device, {CONF_TARGET_OFFSET: 1.0})
    device.airco.Capabilities = replace(
        device.airco.Capabilities, vacant_property=True, preset_temp_range_2=False
    )
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    assert (entity.min_temp, entity.max_temp) == (11.0, 32.0)

    await entity.async_set_temperature(temperature=32.0)

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.PresetTemp: 31.0
    }


@pytest.mark.parametrize("offset", [-5.0, -2.0, 0.0])
async def test_leaving_home_leave_never_restores_the_cooling_top(device, offset):
    """At 31 in cooling the unit would report Home Leave again."""
    _set_options(device, {CONF_TARGET_OFFSET: offset})
    device.airco.Capabilities = replace(
        device.airco.Capabilities, vacant_property=True, preset_temp_range_2=False
    )
    device.airco.Vacant = True
    device.airco.Operation = True
    device.airco.OperationMode = HVAC_TRANSLATION[HVACMode.COOL]
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)
    entity._update_state()

    await entity.async_set_preset_mode(PRESET_NONE)

    sent = device.async_queue_command.call_args.args[0][AirconCommands.PresetTemp]
    assert HOME_LEAVE_SETPOINT_CEILING <= sent < HOME_LEAVE_TEMP_COOL
    assert sent == NORMAL_TEMP - offset


def test_temperatures_use_native_attrs_when_gate_is_open(device, monkeypatch):
    monkeypatch.setattr(climate_module, "_NATIVE_TEMPERATURE_ATTRS", True)
    device.airco.PresetTemp = 22
    entity = AircoClimate(device)

    entity._update_state()

    assert entity._attr_native_target_temperature == 22
    assert entity._attr_native_current_temperature == device.airco.IndoorTemp
    assert "_attr_target_temperature" not in vars(entity)
    assert "_attr_current_temperature" not in vars(entity)

    entity._mark_state_unknown()

    assert entity._attr_native_target_temperature is None
    assert entity._attr_native_current_temperature is None


@pytest.mark.parametrize(
    ("limit", "hvac_mode", "asked", "sent"),
    [
        pytest.param(True, HVACMode.HEAT, 30.5, 30.0, id="above heating"),
        pytest.param(True, HVACMode.HEAT, 31.0, 30.0, id="cooling top in heating"),
        pytest.param(True, HVACMode.COOL, 10.0, 16.0, id="heating floor in cooling"),
        pytest.param(True, HVACMode.HEAT, 13.0, 13.0, id="inside the range"),
        pytest.param(False, HVACMode.HEAT, 30.5, None, id="off by default"),
        pytest.param(True, HVACMode.HEAT, 34.0, None, id="outside advertised"),
    ],
)
async def test_the_setpoint_limit_option(device, limit, hvac_mode, asked, sent):
    _set_options(device, {CONF_LIMIT_SETPOINT: limit})
    device.airco.Capabilities = replace(
        device.airco.Capabilities, vacant_property=True, preset_temp_range_2=False
    )
    device.async_queue_command = AsyncMock()
    entity = AircoClimate(device)

    call = entity.async_set_temperature(temperature=asked, hvac_mode=hvac_mode)
    if sent is None:
        with pytest.raises(ServiceValidationError):
            await call
        device.async_queue_command.assert_not_awaited()
    else:
        await call
        assert (
            device.async_queue_command.call_args.args[0][AirconCommands.PresetTemp]
            == sent
        )
