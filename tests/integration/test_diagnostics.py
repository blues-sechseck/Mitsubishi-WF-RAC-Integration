"""Tests for the diagnostics download."""

from dataclasses import fields
from datetime import datetime
import json

from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import Aircon, HomeLeaveModeSetting, ModelCapabilities

from custom_components.mitsubishi_wf_rac import MitsubishiWfRacData
from custom_components.mitsubishi_wf_rac.const import DOMAIN
from custom_components.mitsubishi_wf_rac.coordinator import Device
from custom_components.mitsubishi_wf_rac.diagnostics import (
    TO_REDACT,
    async_get_config_entry_diagnostics,
)
from custom_components.mitsubishi_wf_rac.outdoor_group import Fingerprint, get_tracker
from homeassistant.const import CONF_HOST


async def test_diagnostics_redacts_sensitive_data_and_is_json_serializable(hass):
    """Downloads preserve useful state without exposing unit credentials."""
    sensitive_values = {
        "operator_id": "operator-secret-123",
        "operatorId": "operator-camel-secret-456",
        "device_id": "device-secret-789",
        "airco_id": "airco-secret-012",
        "host": "192.0.2.123",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=5,
        data={
            "operator_id": sensitive_values["operator_id"],
            "operatorId": sensitive_values["operatorId"],
            "device_id": sensitive_values["device_id"],
            "airco_id": sensitive_values["airco_id"],
        },
        options={CONF_HOST: sensitive_values["host"]},
    )
    device = Device(
        hass,
        entry,
        "Test AC",
        sensitive_values["host"],
        51443,
        sensitive_values["device_id"],
        sensitive_values["operator_id"],
        sensitive_values["airco_id"],
        firmware_update_check_enabled=True,
        connection_method="https",
    )
    device._available = True  # pylint: disable=protected-access
    device._connected_accounts = 2  # pylint: disable=protected-access
    device._updated_by = "local"  # pylint: disable=protected-access
    device._account_expires = 1_725_000_000  # pylint: disable=protected-access
    device._led_status = 1  # pylint: disable=protected-access
    device._auto_heating = 0  # pylint: disable=protected-access
    device.firmware_check.wireless_version = "105"  # pylint: disable=protected-access
    device.firmware_check.latest_wireless_version = "106"  # pylint: disable=protected-access
    device.firmware_check.update_available = True  # pylint: disable=protected-access
    device._airco = Aircon(  # pylint: disable=protected-access
        ModelNrRaw=3,
        HomeLeaveModeForCooling=HomeLeaveModeSetting(18.0, 20.0, 2),
        HomeLeaveModeForHeating=None,
        CompressorFrequency=42.5,
        OperatingCurrent=None,
        HotGasTemp=55.0,
        EevPulses=123,
        IndoorCoilTemp=None,
        ProtectionRaw=7,
    )
    device.defrost_trace.record(
        Aircon(Operation=True, OperationMode=2, IndoorCoilRaw=15),
        "QUJD",
        "poll",
    )
    entry.runtime_data = MitsubishiWfRacData(device)

    other = MockConfigEntry(domain=DOMAIN, title="Living room")
    other.add_to_hass(hass)
    tracker = get_tracker(hass)
    fingerprint = Fingerprint(4293, 10, 14, 26, 6.5)
    tracker.note(entry.entry_id, fingerprint, datetime(2026, 1, 1, 12, 0, 0))
    tracker.note(other.entry_id, fingerprint, datetime(2026, 1, 1, 12, 0, 5))

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(diagnostics)

    assert all(value not in serialized for value in sensitive_values.values())
    assert set(TO_REDACT).issuperset(sensitive_values)
    assert diagnostics["config_entry"]["data"]["operator_id"] == "**REDACTED**"
    assert diagnostics["config_entry"]["options"][CONF_HOST] == "**REDACTED**"
    assert diagnostics["device"] == {
        "available": True,
        "connection_method": "https",
        # Filled by a poll; this device was set up without one.
        "firmware": "",
        "wireless_firmware_version": "105",
        "latest_wireless_firmware_version": "106",
        "firmware_update_available": True,
        "firmware_update_check_enabled": True,
        "num_accounts": 2,
        "account_management": "V1",
        "account_management_fallback_used": False,
        "updated_by": "local",
        "account_expires": 1_725_000_000,
        "polls_skipped": 0,
        "led_status": 1,
        "auto_heating": 0,
        "port": 51443,
        "half_step_active": False,
    }
    assert diagnostics["config_entry"]["version"] == 5
    assert diagnostics["outdoor_group"] == {
        "assigned": None,
        "units": [
            {
                "title": "Living room",
                "assigned": None,
                "matches": 1,
                "mismatches": 0,
                "distinct_compressor_values": 1,
                "verdict": "unknown",
            }
        ],
    }
    assert diagnostics["service_data_breaker"] == {
        "pause_level": 0,
        "paused_until": None,
        "consecutive_refusals": 0,
        "override_released": False,
    }
    trace = diagnostics["defrost_trace"]
    assert trace["episodes_detected"] == 1
    assert trace["episodes"][0][0]["airconStat"] == "QUJD"
    assert set(diagnostics["aircon"]) == {field.name for field in fields(Aircon)}
    assert diagnostics["aircon"]["HomeLeaveModeForHeating"] is None
    assert diagnostics["aircon"]["OperatingCurrent"] is None
    assert diagnostics["aircon"]["Capabilities"] == {
        field.name: getattr(device.airco.Capabilities, field.name)
        for field in fields(ModelCapabilities)
    }
