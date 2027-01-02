"""A half-degree setpoint carried by the fed room temperature.

The unit rounds a half-degree setpoint up. While a room temperature is fed in
cooling, heating or drying, the whole degree below goes out instead and the
fed value is lowered by half a degree.
"""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import AirconCommands

from custom_components.mitsubishi_wf_rac.climate import AircoClimate
from custom_components.mitsubishi_wf_rac.const import (
    CONF_EXTERNAL_TEMPERATURE_SOURCE,
    CONF_OVERSHOOT_COOL,
    CONF_OVERSHOOT_HEAT,
    CONF_PREDICTIVE_HEATING,
    CONF_PREDICTIVE_HEATING_MAX,
    DOMAIN,
    HVAC_TRANSLATION,
)
from custom_components.mitsubishi_wf_rac.coordinator import Device
from custom_components.mitsubishi_wf_rac.sensor import PredictiveCompensationSensor
from homeassistant.components.climate.const import HVACMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.util import dt as dt_util


@pytest.fixture
async def device(hass):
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
    dev.async_queue_command = AsyncMock()
    yield dev
    await dev.async_shutdown()


def _entity(device: Device) -> AircoClimate:
    entity = AircoClimate(device)
    entity.hass = device.hass
    entity.entity_id = "climate.test_ac"
    return entity


def _unit(device: Device, mode: HVACMode, setpoint: float, *, on: bool = True) -> None:
    device.airco.Operation = on
    device.airco.OperationMode = HVAC_TRANSLATION[mode]
    device.airco.PresetTemp = setpoint


def _feed(device: Device, room: float | None = 20.0) -> None:
    device.external_temperature.set_override(room)


def _fed(device: Device) -> float | None:
    return device._build_command({}).ExternalTemperature


async def _settle(device: Device) -> None:
    for task in list(device.config_entry._background_tasks):
        await task


@pytest.mark.parametrize(
    ("mode", "expected_room"),
    [(HVACMode.HEAT, 19.5), (HVACMode.COOL, 19.5), (HVACMode.DRY, 19.5)],
)
async def test_half_degree_sends_the_whole_degree_and_lowers_the_room(
    device, mode, expected_room
):
    _unit(device, mode, 21)
    _feed(device)
    entity = _entity(device)

    await entity.async_set_temperature(temperature=22.5)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 22
    assert device.external_temperature.half_step == 22
    assert _fed(device) == expected_room


async def test_the_half_step_adds_to_the_overshoot(device):
    device.hass.config_entries.async_update_entry(
        device.config_entry, options={CONF_OVERSHOOT_COOL: 0.5}
    )
    _unit(device, HVACMode.COOL, 21)
    _feed(device)
    await _entity(device).async_set_temperature(temperature=22.5)

    assert _fed(device) == 19.0


@pytest.mark.parametrize(("enabled", "expected"), [(False, 21.0), (True, 21.75)])
async def test_predictive_heat_stacks_with_fixed_and_half_step_offsets(
    device, monkeypatch, enabled, expected
):
    source = "sensor.test_room"
    device.hass.config_entries.async_update_entry(
        device.config_entry,
        options={
            CONF_EXTERNAL_TEMPERATURE_SOURCE: source,
            CONF_OVERSHOOT_HEAT: 0.5,
            CONF_PREDICTIVE_HEATING: enabled,
            CONF_PREDICTIVE_HEATING_MAX: 0.75,
        },
    )
    clock = Mock(return_value=0.0)
    cancel_timer = Mock()
    schedule = Mock(return_value=cancel_timer)
    monkeypatch.setattr("custom_components.mitsubishi_wf_rac.climate.monotonic", clock)
    monkeypatch.setattr(
        "custom_components.mitsubishi_wf_rac.climate.async_call_later", schedule
    )
    monkeypatch.setattr(device, "maybe_request_service_data", Mock())
    _unit(device, HVACMode.HEAT, 21)
    device.airco.CompressorRunning = True
    device.hass.states.async_set(source, "20")
    entity = _entity(device)
    entity.async_get_last_extra_data = AsyncMock(return_value=None)
    await entity.async_added_to_hass()
    diagnostic = PredictiveCompensationSensor(device)
    diagnostic.hass = device.hass
    diagnostic.async_write_ha_state = Mock()
    await diagnostic.async_added_to_hass()
    try:
        await entity.async_set_temperature(temperature=21.5)
        assert device.external_temperature.half_step == 21
        entity._handle_coordinator_update()
        device.async_queue_command.reset_mock()
        clock.return_value = 360.0
        device.hass.states.async_set(source, "21")
        await device.hass.async_block_till_done()

        assert entity.current_temperature == 21
        assert entity.target_temperature == 21.5
        frame = device._build_command({})
        assert frame.ExternalTemperature == expected
        assert frame.PresetTemp == 21
        cooling_frame = device._build_command(
            {AirconCommands.OperationMode: HVAC_TRANSLATION[HVACMode.COOL]}
        )
        assert cooling_frame.ExternalTemperature == 20.5
        attrs = entity.extra_state_attributes
        assert attrs["external_temperature_override"] == 21.0
        assert not {
            "external_temperature_rate_c_per_min",
            "predictive_heating_compensation",
            "external_temperature_last_sent",
        }.intersection(attrs)
        if enabled:
            assert diagnostic.native_value == 0.75
            schedule.assert_called_once()
            clock.return_value = 1500.0
            schedule.call_args.args[2](dt_util.utcnow())
            assert _fed(device) == 21.0
            assert diagnostic.native_value == 0
            cancel_timer.assert_not_called()
        else:
            assert diagnostic.native_value == 0
            schedule.assert_not_called()
        device.async_queue_command.assert_not_awaited()
        device.maybe_request_service_data.assert_called_once()
    finally:
        diagnostic._call_on_remove_callbacks()
        entity._call_on_remove_callbacks()
    assert device.external_temperature.predictive_offset == 0


async def test_predictive_heat_approach_uses_room_temperature_with_fixed_offset(
    device, monkeypatch
):
    source = "sensor.test_room"
    device.hass.config_entries.async_update_entry(
        device.config_entry,
        options={
            CONF_EXTERNAL_TEMPERATURE_SOURCE: source,
            CONF_OVERSHOOT_HEAT: 3.0,
            CONF_PREDICTIVE_HEATING: True,
        },
    )
    clock = Mock(return_value=0.0)
    cancel_timer = Mock()
    monkeypatch.setattr("custom_components.mitsubishi_wf_rac.climate.monotonic", clock)
    monkeypatch.setattr(
        "custom_components.mitsubishi_wf_rac.climate.async_call_later",
        Mock(return_value=cancel_timer),
    )
    monkeypatch.setattr(device, "maybe_request_service_data", Mock())
    _unit(device, HVACMode.HEAT, 22)
    device.airco.CompressorRunning = True
    device.hass.states.async_set(source, "18")
    entity = _entity(device)
    entity.async_get_last_extra_data = AsyncMock(return_value=None)
    await entity.async_added_to_hass()
    try:
        clock.return_value = 360.0
        device.hass.states.async_set(source, "19")
        await device.hass.async_block_till_done()
        assert entity.current_temperature == 19
        assert _fed(device) == 22  # Fixed correction alone, outside the approach band.
        assert device.external_temperature.predictive_offset == 0

        clock.return_value = 720.0
        device.hass.states.async_set(source, "20.5")
        await device.hass.async_block_till_done()
        assert entity.current_temperature == 20.5
        assert device.external_temperature.predictive_offset == 0.5
        assert _fed(device) == 24.0
    finally:
        entity._call_on_remove_callbacks()
    cancel_timer.assert_called_once()


async def test_predictive_heat_ages_unreported_values_and_clears_on_target_change(
    device, monkeypatch
):
    source = "sensor.test_room"
    device.hass.config_entries.async_update_entry(
        device.config_entry,
        options={
            CONF_EXTERNAL_TEMPERATURE_SOURCE: source,
            CONF_PREDICTIVE_HEATING: True,
        },
    )
    clock = Mock(return_value=0.0)
    schedule = Mock(side_effect=lambda *_: Mock())
    monkeypatch.setattr("custom_components.mitsubishi_wf_rac.climate.monotonic", clock)
    monkeypatch.setattr(
        "custom_components.mitsubishi_wf_rac.climate.async_call_later", schedule
    )
    monkeypatch.setattr(device, "maybe_request_service_data", Mock())
    _unit(device, HVACMode.HEAT, 21.5)
    device.airco.CompressorRunning = True
    device.hass.states.async_set(source, "19.5")
    entity = _entity(device)
    entity.async_get_last_extra_data = AsyncMock(return_value=None)
    await entity.async_added_to_hass()
    try:
        clock.return_value = 380.0
        device.hass.states.async_set(source, "20.5")
        await device.hass.async_block_till_done()
        assert device.external_temperature.predictive_offset > 0

        # A historical state still present in HA is stale for prediction.
        now = dt_util.utcnow() + timedelta(minutes=31)
        with monkeypatch.context() as wall_clock:
            wall_clock.setattr(dt_util, "utcnow", lambda: now)
            schedule.call_args.args[2](now)
        assert device.external_temperature.predictive_offset == 0
        assert _fed(device) == 20.5

        clock.return_value = 450.0
        device.hass.states.async_set(source, "20.6")
        await device.hass.async_block_till_done()
        clock.return_value = 810.0
        device.hass.states.async_set(source, "21.3")
        await device.hass.async_block_till_done()
        assert device.external_temperature.predictive_offset > 0
        await entity.async_set_temperature(temperature=22.0)
        assert device.external_temperature.predictive_offset == 0
        assert _fed(device) == 21.25
    finally:
        entity._call_on_remove_callbacks()


async def test_whole_degrees_are_untouched(device):
    _unit(device, HVACMode.COOL, 21)
    _feed(device)
    await _entity(device).async_set_temperature(temperature=22)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 22
    assert device.external_temperature.half_step is None
    assert _fed(device) == 20.0


async def test_without_a_feed_the_half_goes_out_as_it_is(device):
    _unit(device, HVACMode.COOL, 21)
    await _entity(device).async_set_temperature(temperature=22.5)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 22.5
    assert device.external_temperature.half_step is None


async def test_auto_is_untouched(device):
    _unit(device, HVACMode.AUTO, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=22.5)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 22.5
    assert device.external_temperature.half_step is None
    assert _fed(device) == 20.0


async def test_the_card_keeps_the_half_while_the_unit_reports_the_whole_degree(device):
    _unit(device, HVACMode.HEAT, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=22.5)

    _unit(device, HVACMode.HEAT, 22)
    entity._reconcile_half_step()
    entity._update_state()

    assert entity.target_temperature == 22.5
    device.async_queue_command.assert_awaited_once()


async def test_a_foreign_change_drops_the_half(device):
    _unit(device, HVACMode.HEAT, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=22.5)

    _unit(device, HVACMode.HEAT, 24)
    entity._reconcile_half_step()
    entity._update_state()

    assert device.external_temperature.half_step is None
    assert entity.target_temperature == 24
    assert _fed(device) == 20.0
    device.async_queue_command.assert_awaited_once()


async def test_the_offset_is_applied_before_the_half_is_split_off(device):
    from custom_components.mitsubishi_wf_rac.const import CONF_TARGET_OFFSET

    device.hass.config_entries.async_update_entry(
        device.config_entry, options={CONF_TARGET_OFFSET: 1.0}
    )
    _unit(device, HVACMode.HEAT, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=23.5)

    assert device.async_queue_command.call_args.args[0][AirconCommands.PresetTemp] == 22
    _unit(device, HVACMode.HEAT, 22)
    entity._update_state()
    assert entity.target_temperature == 23.5


async def test_the_end_of_the_feed_writes_the_half_itself(device):
    _unit(device, HVACMode.COOL, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=22.5)
    _unit(device, HVACMode.COOL, 22)
    device.async_queue_command.reset_mock()

    _feed(device, None)
    entity._reconcile_half_step()
    await _settle(device)

    sent = device.async_queue_command.call_args.args[0]
    assert sent == {AirconCommands.PresetTemp: 22.5}
    _unit(device, HVACMode.COOL, 22.5)
    entity._reconcile_half_step()
    assert device.external_temperature.half_step is None
    assert _fed(device) is None


async def test_a_feed_that_drops_out_and_returns_keeps_the_setpoint(device):
    """A source that is gone for a moment must not change what was asked for."""

    async def unit_applies(params):
        device.airco.PresetTemp = params[AirconCommands.PresetTemp]

    device.async_queue_command.side_effect = unit_applies
    _unit(device, HVACMode.HEAT, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=20.5)

    for room, sent in ((None, 20.5), (20.0, 20)):
        _feed(device, room)
        entity._reconcile_half_step()
        await _settle(device)
        assert device.airco.PresetTemp == sent
        entity._update_state()
        assert entity.target_temperature == 20.5
    assert _fed(device) == 19.5


async def test_switching_to_auto_writes_the_half_itself(device):
    _unit(device, HVACMode.HEAT, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=22.5)
    _unit(device, HVACMode.AUTO, 22)
    device.async_queue_command.reset_mock()

    entity._reconcile_half_step()
    await _settle(device)

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.PresetTemp: 22.5
    }
    assert _fed(device) == 20.0


async def test_the_start_of_the_feed_rewrites_a_half_as_the_whole_degree(device):
    _unit(device, HVACMode.HEAT, 22.5)
    entity = _entity(device)
    entity._reconcile_half_step()
    device.async_queue_command.assert_not_awaited()

    async def unit_applies(params):
        device.airco.PresetTemp = params[AirconCommands.PresetTemp]

    device.async_queue_command.side_effect = unit_applies
    _feed(device)
    entity._reconcile_half_step()
    # Not repeated while the write is in flight.
    entity._reconcile_half_step()
    await _settle(device)

    device.async_queue_command.assert_awaited_once_with({AirconCommands.PresetTemp: 22})
    assert device.external_temperature.half_step == 22
    entity._update_state()
    assert entity.target_temperature == 22.5
    assert _fed(device) == 19.5


async def test_the_half_survives_a_restart(device):
    _unit(device, HVACMode.HEAT, 22)
    _feed(device)
    entity = _entity(device)
    entity.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData(
            {"external_temperature_override": 20.0, "half_step": 22.0}
        )
    )

    await entity.async_added_to_hass()
    entity._call_on_remove_callbacks()

    assert device.external_temperature.half_step == 22
    entity._reconcile_half_step()
    entity._update_state()
    assert entity.target_temperature == 22.5
    assert entity.extra_restore_state_data.as_dict()["half_step"] == 22.0
    device.async_queue_command.assert_not_awaited()


async def test_a_failed_write_is_retried_against_what_the_unit_reports(device):
    _unit(device, HVACMode.COOL, 22)
    entity = _entity(device)
    device.external_temperature.half_step = 22
    device.async_queue_command.side_effect = HomeAssistantError("refused")

    entity._reconcile_half_step()
    await _settle(device)

    assert device.async_queue_command.await_count == 1
    assert entity._half_writes == 0
    await asyncio.sleep(0)


async def test_a_unit_that_is_off_gets_no_write_and_keeps_the_step(device):
    _unit(device, HVACMode.COOL, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=22.5)
    _unit(device, HVACMode.COOL, 22, on=False)
    device.async_queue_command.reset_mock()

    _feed(device, None)
    entity._reconcile_half_step()
    await _settle(device)

    device.async_queue_command.assert_not_awaited()
    assert device.external_temperature.half_step == 22


async def test_turning_on_without_a_feed_carries_the_half_itself(device):
    _unit(device, HVACMode.COOL, 22, on=False)
    device.external_temperature.half_step = 22
    entity = _entity(device)

    await entity.async_turn_on()

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.Operation: True,
        AirconCommands.PresetTemp: 22.5,
    }
    assert device.external_temperature.half_step is None


async def test_turning_on_with_a_feed_keeps_the_whole_degree(device):
    _unit(device, HVACMode.COOL, 22, on=False)
    device.external_temperature.half_step = 22
    _feed(device)
    entity = _entity(device)

    await entity.async_turn_on()

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.Operation: True
    }
    assert device.external_temperature.half_step == 22


async def test_a_mode_change_carries_the_setpoint_itself(device):
    _unit(device, HVACMode.COOL, 22)
    device.external_temperature.half_step = 22
    _feed(device)
    entity = _entity(device)

    await entity.async_set_hvac_mode(HVACMode.AUTO)

    sent = device.async_queue_command.call_args.args[0]
    assert sent[AirconCommands.PresetTemp] == 22.5
    device.async_queue_command.assert_awaited_once()


async def test_turning_off_carries_no_setpoint(device):
    _unit(device, HVACMode.COOL, 22)
    device.external_temperature.half_step = 22
    entity = _entity(device)

    await entity.async_turn_off()
    await entity.async_set_hvac_mode(HVACMode.OFF)

    for call in device.async_queue_command.call_args_list:
        assert AirconCommands.PresetTemp not in call.args[0]
    assert device.external_temperature.half_step == 22


async def test_a_restored_step_waits_for_a_source_that_has_not_reported(device):
    from custom_components.mitsubishi_wf_rac.const import (
        CONF_EXTERNAL_TEMPERATURE_SOURCE,
    )

    source = "sensor.living_room_temperature"
    device.hass.config_entries.async_update_entry(
        device.config_entry, options={CONF_EXTERNAL_TEMPERATURE_SOURCE: source}
    )
    _unit(device, HVACMode.HEAT, 22)
    entity = _entity(device)
    entity.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData({"half_step": 22.0})
    )

    await entity.async_added_to_hass()
    try:
        entity._reconcile_half_step()
        await _settle(device)
        device.async_queue_command.assert_not_awaited()
        assert device.external_temperature.half_step == 22

        device.hass.states.async_set(source, "20", {"unit_of_measurement": "°C"})
        entity._handle_external_temperature_source_change(None)
        entity._reconcile_half_step()
        await _settle(device)
        device.async_queue_command.assert_not_awaited()
        assert device.external_temperature.half_step == 22

        # Once the source itself says it is gone, the feed has stopped.
        device.hass.states.async_set(source, "unavailable")
        entity._handle_external_temperature_source_change(None)
        await _settle(device)
        assert device.async_queue_command.call_args.args[0] == {
            AirconCommands.PresetTemp: 22.5
        }
    finally:
        entity._call_on_remove_callbacks()


def _answer_when_told(device: Device, entity: AircoClimate, count: int):
    """Let each write be answered only on demand; return the gates and what was shown."""
    gates = [asyncio.Event() for _ in range(count)]
    waiting = iter(gates)
    shown: list[float | None] = []
    entity.async_write_ha_state = Mock(
        side_effect=lambda: shown.append(entity.target_temperature)
    )

    async def queue(params):
        await next(waiting).wait()
        device.airco.PresetTemp = params.get(
            AirconCommands.PresetTemp, device.airco.PresetTemp
        )
        entity._handle_coordinator_update()

    device.async_queue_command.side_effect = queue
    return gates, shown


@pytest.mark.parametrize("temperature", [21.0, 19.5, 20.0, 21.5])
async def test_leaving_a_half_shows_it_until_the_unit_has_answered(device, temperature):
    """An update that lands in between must not show the bare whole degree."""
    _unit(device, HVACMode.HEAT, 20)
    _feed(device)
    device.external_temperature.half_step = 20.0
    entity = _entity(device)
    (gate,), shown = _answer_when_told(device, entity, 1)

    write = asyncio.create_task(entity.async_set_temperature(temperature=temperature))
    await asyncio.sleep(0)
    entity._handle_coordinator_update()
    assert shown == [20.5]

    gate.set()
    await write
    assert set(shown) == {20.5, temperature}
    assert shown[-1] == temperature


async def test_a_second_change_before_the_first_is_answered_keeps_the_half(device):
    _unit(device, HVACMode.HEAT, 20)
    _feed(device)
    entity = _entity(device)
    (first_gate, second_gate), shown = _answer_when_told(device, entity, 2)

    first = asyncio.create_task(entity.async_set_temperature(temperature=20.5))
    await asyncio.sleep(0)
    entity._handle_coordinator_update()
    second = asyncio.create_task(entity.async_set_temperature(temperature=21.0))
    await asyncio.sleep(0)
    first_gate.set()
    await first
    entity._handle_coordinator_update()
    assert set(shown) == {20.5}

    second_gate.set()
    await second
    assert shown[-1] == 21.0
    assert 20.0 not in shown


async def test_switching_to_auto_shows_the_half_until_the_unit_has_answered(device):
    """Auto carries the half itself, which the unit reports only afterwards."""
    _unit(device, HVACMode.HEAT, 20)
    _feed(device)
    device.external_temperature.half_step = 20.0
    entity = _entity(device)
    entity._update_state()
    (gate,), shown = _answer_when_told(device, entity, 1)

    write = asyncio.create_task(entity.async_set_hvac_mode(HVACMode.AUTO))
    await asyncio.sleep(0)
    entity._handle_coordinator_update()
    gate.set()
    await write
    assert set(shown) == {20.5}


async def test_a_refused_change_lets_go_of_the_held_half(device):
    """Nothing may be held once no write is on its way."""
    _unit(device, HVACMode.HEAT, 20)
    _feed(device)
    device.external_temperature.half_step = 20.0
    entity = _entity(device)
    entity.async_write_ha_state = Mock()
    device.async_queue_command.side_effect = HomeAssistantError("refused")

    with pytest.raises(HomeAssistantError):
        await entity.async_set_temperature(temperature=21.0)

    assert entity._held_half_steps == frozenset()
    device.airco.PresetTemp = 20
    entity._handle_coordinator_update()
    assert entity.target_temperature == 20.0
