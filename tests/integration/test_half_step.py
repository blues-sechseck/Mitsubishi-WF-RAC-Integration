"""A half-degree setpoint carried by the fed room temperature.

The unit rounds a half-degree setpoint up. While a room temperature is fed in
cooling, heating or drying, the whole degree below goes out instead and the
fed value is lowered by half a degree.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import AirconCommands

from custom_components.mitsubishi_wf_rac.climate import AircoClimate
from custom_components.mitsubishi_wf_rac.const import (
    CONF_OVERSHOOT_COOL,
    DOMAIN,
    HVAC_TRANSLATION,
)
from custom_components.mitsubishi_wf_rac.coordinator import Device
from homeassistant.components.climate.const import HVACMode
from homeassistant.helpers.restore_state import RestoredExtraData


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
        swing_selects_enabled_default=True,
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


async def test_the_end_of_the_feed_writes_the_next_whole_degree(device):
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
    assert sent == {AirconCommands.PresetTemp: 23}
    # The unit now reports 23: the step is gone and the card shows it.
    _unit(device, HVACMode.COOL, 23)
    entity._reconcile_half_step()
    assert device.external_temperature.half_step is None
    assert _fed(device) is None


async def test_switching_to_auto_writes_the_next_whole_degree(device):
    _unit(device, HVACMode.HEAT, 21)
    _feed(device)
    entity = _entity(device)
    await entity.async_set_temperature(temperature=22.5)
    _unit(device, HVACMode.AUTO, 22)
    device.async_queue_command.reset_mock()

    entity._reconcile_half_step()
    await _settle(device)

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.PresetTemp: 23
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
    from homeassistant.exceptions import HomeAssistantError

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


async def test_turning_on_without_a_feed_carries_the_next_whole_degree(device):
    _unit(device, HVACMode.COOL, 22, on=False)
    device.external_temperature.half_step = 22
    entity = _entity(device)

    await entity.async_turn_on()

    assert device.async_queue_command.call_args.args[0] == {
        AirconCommands.Operation: True,
        AirconCommands.PresetTemp: 23,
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
    assert sent[AirconCommands.PresetTemp] == 23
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
            AirconCommands.PresetTemp: 23
        }
    finally:
        entity._call_on_remove_callbacks()
