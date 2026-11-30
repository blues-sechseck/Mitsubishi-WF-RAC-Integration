"""The account format follows the module firmware (V1 / V2)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import AccountManagementVersion, Repository

from custom_components.mitsubishi_wf_rac.const import DOMAIN
from custom_components.mitsubishi_wf_rac.coordinator import Device
from tests.unit.live_captures import LIVE_CAPTURES

V1 = AccountManagementVersion.V1
V2 = AccountManagementVersion.V2
_MAC = "a0b1c2d3e4f5"
ON_COOL_PAYLOAD, _ = LIVE_CAPTURES["on_cool"]


def _stats(mcu: str, wireless: str = "010", firm_type: str = "WF-RAC") -> dict:
    return {
        "numOfAccount": 1,
        "airconStat": ON_COOL_PAYLOAD,
        "updatedBy": "local",
        "firmType": firm_type,
        "mcu": {"firmVer": mcu},
        "wireless": {"firmVer": wireless},
    }


@pytest.fixture
async def device(hass):
    """A device whose repository is real, with the network calls mocked."""
    dev = Device(
        hass,
        MockConfigEntry(domain=DOMAIN),
        "Test AC",
        "127.0.0.1",
        51443,
        "device-id",
        "operator-id",
        "airco-id",
        swing_selects_enabled_default=True,
    )
    api = Repository(MagicMock(), "127.0.0.1", 51443, "operator-id", "device-id")
    api.get_aircon_stats = AsyncMock()
    api.get_info = AsyncMock(return_value={"airconId": "airco-id", "macAddress": _MAC})
    api.update_account_info = AsyncMock(return_value={"result": 0})
    api.del_account_info = AsyncMock(return_value={"result": 0})
    dev._api = api
    yield dev
    await dev.async_shutdown()


async def test_old_firmware_stays_on_v1_and_does_not_register(device):
    device._api.get_aircon_stats.return_value = _stats("131")

    assert await device.update() is True

    assert device._api.account_management_version is V1
    device._api.update_account_info.assert_not_awaited()


@pytest.mark.parametrize(
    ("mcu", "firm_type"), [("142", "WF-RAC"), ("222", "WF-RAC-HTTPS")]
)
async def test_new_firmware_switches_to_v2_and_registers_once(device, mcu, firm_type):
    device._api.get_aircon_stats.return_value = _stats(mcu, firm_type=firm_type)

    await device.update()
    await device.update()

    assert device._api.account_management_version is V2
    assert device._api.device_mac == _MAC
    device._api.update_account_info.assert_awaited_once()


async def test_a_firmware_update_under_a_running_entry_is_followed(device):
    device._api.get_aircon_stats.return_value = _stats("200", "025", "WF-RAC-HTTPS")
    await device.update()
    assert device._api.account_management_version is V1

    device._api.get_aircon_stats.return_value = _stats("222", "033", "WF-RAC-HTTPS")
    await device.update()

    assert device._api.account_management_version is V2
    device._api.update_account_info.assert_awaited_once()


async def test_v2_waits_while_the_mac_cannot_be_read(device):
    device._api.get_info.return_value = {"airconId": "airco-id"}
    device._api.get_aircon_stats.return_value = _stats("142")

    assert await device.update() is True

    assert device._api.account_management_version is V1
    device._api.update_account_info.assert_not_awaited()


async def test_a_refusal_with_20_retries_registration_under_the_mac(device):
    # 20 is how newer firmware refuses the old format: a unit the version rule
    # missed still gets registered.
    device._api.update_account_info.side_effect = [{"result": 20}, {"result": 0}]

    result = await device.add_account()

    assert result == {"result": 0}
    assert device._api.account_management_version is V2
    assert device._api.update_account_info.await_count == 2


async def test_a_shared_v2_account_is_not_deleted(device):
    device._api.configure_account_management(V2, _MAC)

    assert await device.delete_account() is None

    device._api.del_account_info.assert_not_awaited()
