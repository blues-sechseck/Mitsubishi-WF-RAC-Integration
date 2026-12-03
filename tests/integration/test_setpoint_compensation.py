"""The setpoint compensation sensor: scheduling, carrying and the value."""

from pywfrac import SERVICE_DATA_CODE_BY_FIELD, SERVICE_DATA_INTERNAL_SETPOINT, Aircon

from custom_components.mitsubishi_wf_rac import service_data as service_data_module
from custom_components.mitsubishi_wf_rac.const import ATTR_SETPOINT_COMPENSATION
from custom_components.mitsubishi_wf_rac.sensor import ServiceDataSensor
from custom_components.mitsubishi_wf_rac.service_data import (
    RESEARCH_SERVICE_DATA_CODES,
    SERVICE_DATA_INTERVAL_SLOW,
    SERVICE_DATA_INTERVALS,
    SERVICE_DATA_ONLY_WHEN,
)

CODE = SERVICE_DATA_INTERNAL_SETPOINT


def _heating(preset: float = 21.0, **fields) -> Aircon:
    return Aircon(Operation=True, OperationMode=2, PresetTemp=preset, **fields)


def test_the_code_is_scheduled_slowly_and_only_while_the_unit_is_on():
    assert SERVICE_DATA_INTERVALS[CODE] == SERVICE_DATA_INTERVAL_SLOW
    only_when = SERVICE_DATA_ONLY_WHEN[CODE]
    assert only_when(_heating()) is True
    assert only_when(Aircon(Operation=False)) is False
    assert only_when(None) is False
    # Still researched on units that answer it differently.
    assert CODE in RESEARCH_SERVICE_DATA_CODES
    assert SERVICE_DATA_CODE_BY_FIELD["InternalSetpointRaw"] == CODE


async def test_the_sensor_subscribes_its_code_through_its_context(platform_device):
    entity = ServiceDataSensor(platform_device, ATTR_SETPOINT_COMPENSATION)

    assert entity.entity_registry_enabled_default is False
    assert CODE not in platform_device.async_contexts()
    assert entity.coordinator is platform_device


async def test_the_code_is_selected_only_while_the_unit_is_on(platform_device):
    channel = platform_device.service_data
    channel._refusals.note_answered(CODE)

    assert channel.select([CODE], _heating()) == (CODE,)
    assert channel.select([CODE], Aircon(Operation=False)) == ()


async def test_the_sensor_reports_the_compensation(platform_device):
    platform_device._airco = _heating(21.0, InternalSetpoint=24.0)
    entity = ServiceDataSensor(platform_device, ATTR_SETPOINT_COMPENSATION)

    entity._update_state()
    assert entity.native_value == 3.0

    platform_device._airco = Aircon(
        Operation=False, OperationMode=2, PresetTemp=21.0, InternalSetpoint=24.0
    )
    entity._update_state()
    assert entity.native_value is None


async def test_the_reading_is_carried_while_mode_and_setpoint_stay(platform_device):
    platform_device._airco = _heating(InternalSetpoint=24.0, InternalSetpointRaw=0x30)
    platform_device.service_data._last_response = service_data_module.dt_util.utcnow()
    new_airco = _heating()
    platform_device.service_data._overdue.clear()

    platform_device.service_data.carry_forward(new_airco)

    assert new_airco.InternalSetpoint == 24.0
    assert new_airco.InternalSetpointRaw == 0x30
    assert CODE not in platform_device.service_data._overdue


async def test_the_reading_is_dropped_and_asked_again_when_the_mode_changes(
    platform_device,
):
    platform_device._airco = _heating(InternalSetpoint=24.0, InternalSetpointRaw=0x30)
    platform_device.service_data._last_response = service_data_module.dt_util.utcnow()
    cooling = Aircon(Operation=True, OperationMode=1, PresetTemp=21.0)

    platform_device.service_data.carry_forward(cooling)

    assert cooling.InternalSetpoint is None
    assert cooling.InternalSetpointRaw is None
    assert CODE in platform_device.service_data._overdue


async def test_the_reading_is_dropped_when_the_setpoint_changes(platform_device):
    platform_device._airco = _heating(InternalSetpoint=24.0, InternalSetpointRaw=0x30)
    platform_device.service_data._last_response = service_data_module.dt_util.utcnow()
    new_airco = _heating(22.0)

    platform_device.service_data.carry_forward(new_airco)

    assert new_airco.InternalSetpoint is None
    assert CODE in platform_device.service_data._overdue


async def test_a_reading_that_arrives_with_the_change_is_kept(platform_device):
    platform_device._airco = _heating(InternalSetpoint=24.0, InternalSetpointRaw=0x30)
    platform_device.service_data._last_response = service_data_module.dt_util.utcnow()
    cooling = Aircon(
        Operation=True,
        OperationMode=1,
        PresetTemp=22.0,
        InternalSetpoint=21.0,
        InternalSetpointRaw=0x2A,
    )

    platform_device.service_data.carry_forward(cooling)

    assert cooling.InternalSetpoint == 21.0
    assert CODE not in platform_device.service_data._overdue


async def test_a_no_value_answer_is_not_replaced_by_the_old_reading(platform_device):
    platform_device._airco = _heating(InternalSetpoint=24.0, InternalSetpointRaw=0x30)
    platform_device.service_data._last_response = service_data_module.dt_util.utcnow()
    new_airco = _heating(InternalSetpointRaw=0xFF)

    platform_device.service_data.carry_forward(new_airco)

    assert new_airco.InternalSetpoint is None
    assert new_airco.InternalSetpointRaw == 0xFF
