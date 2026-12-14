"""When the answer to an operation-data request stands in for the next poll."""

import base64
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import (
    AirconCommands,
    WfRacConnectionError,
    WfRacWriteRefusedError,
    WriteAnswer,
)

from custom_components.mitsubishi_wf_rac.const import (
    CONF_STATUS_REQUEST_MODE,
    DOMAIN,
    STATUS_REQUEST_ECHO,
)
from custom_components.mitsubishi_wf_rac.coordinator import Device
from custom_components.mitsubishi_wf_rac.foreign_writers import (
    _could_show_applied_request,
)
from tests.unit.live_captures import LIVE_CAPTURES

ON_COOL_PAYLOAD, _ = LIVE_CAPTURES["on_cool"]
OFF_PAYLOAD, _ = LIVE_CAPTURES["off"]


def _poll_answer(expires: int) -> dict:
    return {
        "numOfAccount": 1,
        "airconStat": ON_COOL_PAYLOAD,
        "updatedBy": "local",
        "expires": expires,
    }


async def _echo(_airco_id, command, **_kwargs):
    """Answer a write with the state block it carried, as the module does."""
    raw = base64.b64decode(command)
    content = [(b - 256) if b > 127 else b for b in raw][25:43]
    body = bytes(b & 0xFF for b in [0] * 21 + content + [0, 0])
    return base64.b64encode(body).decode()


@pytest.fixture
async def device(hass):
    dev = Device(
        hass,
        MockConfigEntry(domain=DOMAIN),
        "Test AC",
        "127.0.0.1",
        51443,
        "device-id",
        "operator-id",
        "airco-id",
    )
    dev._api = AsyncMock()
    dev._api.send_airco_command = AsyncMock(side_effect=_echo)
    yield dev
    await dev.async_shutdown()


async def _poll(device, expires: int) -> None:
    device._api.get_aircon_stats.reset_mock()
    device._api.get_aircon_stats.return_value = _poll_answer(expires)
    await device._async_update_data()


async def _status_request(device, expires: int | None) -> None:
    device._api.last_write_answer = WriteAnswer(
        expires=expires, timestamp=None, sent_timestamp=None
    )
    await device.set_airco(
        {}, log_failure=False, is_status_request=True, retry_when_locked=False
    )


async def _seen_harmless(device) -> None:
    """One request followed by a real poll that finds nothing applied."""
    await _poll(device, 1_000)
    await _status_request(device, 1_010)
    await _poll(device, 1_010)
    assert device.foreign_writers.request_seen_harmless


async def test_an_answered_request_stands_in_for_the_next_poll(device):
    await _seen_harmless(device)
    await _status_request(device, 1_070)

    await _poll(device, 1_070)

    device._api.get_aircon_stats.assert_not_awaited()
    assert device.polls_skipped == 1
    assert device.account_expires == 1_070
    assert device.foreign_activity is False


async def test_never_two_polls_skipped_in_a_row(device):
    """The poll is also what refreshes account and firmware fields."""
    await _seen_harmless(device)
    await _status_request(device, 1_070)
    await _poll(device, 1_070)
    await _status_request(device, 1_130)

    await _poll(device, 1_130)

    device._api.get_aircon_stats.assert_awaited_once()
    assert device.polls_skipped == 1


async def test_no_skip_before_a_request_was_seen_left_unapplied(device):
    """A unit that applies the request shows it a poll later, not in the answer."""
    await _poll(device, 1_000)
    await _status_request(device, 1_010)

    await _poll(device, 1_010)

    device._api.get_aircon_stats.assert_awaited_once()


async def test_no_skip_after_a_real_command(device):
    await _seen_harmless(device)
    await device.set_airco({AirconCommands.PresetTemp: 22.0})
    await _status_request(device, 1_070)

    await _poll(device, 1_070)

    device._api.get_aircon_stats.assert_awaited_once()


async def test_no_skip_when_the_answer_has_no_expires(device):
    await _seen_harmless(device)
    await _status_request(device, None)

    await _poll(device, 1_070)

    device._api.get_aircon_stats.assert_awaited_once()


async def test_no_skip_on_a_unit_whose_request_carries_its_state(device, hass):
    await _seen_harmless(device)
    entry = device.config_entry
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={CONF_STATUS_REQUEST_MODE: STATUS_REQUEST_ECHO}
    )
    device.adopt_status_request_mode(STATUS_REQUEST_ECHO)
    assert device.status_request_carries_state
    await _status_request(device, 1_070)

    await _poll(device, 1_070)

    device._api.get_aircon_stats.assert_awaited_once()


async def test_a_foreign_write_after_a_skipped_poll_is_still_caught(device):
    """Under V1 the app's lock refuses our next request; the poll then runs."""
    await _seen_harmless(device)
    await _status_request(device, 1_015)
    await _poll(device, 1_015)
    assert device.polls_skipped == 1
    device._api.send_airco_command = AsyncMock(
        side_effect=WfRacWriteRefusedError("result 1")
    )
    with pytest.raises(WfRacWriteRefusedError):
        await _status_request(device, None)

    await _poll(device, 1_105)

    device._api.get_aircon_stats.assert_awaited_once()
    assert device.foreign_activity is True


async def test_no_skip_after_a_write_whose_answer_was_lost(device):
    """The lost write may have moved `expires`; only a read can claim it."""
    await _seen_harmless(device)
    await _status_request(device, 1_070)
    device._api.send_airco_command = AsyncMock(
        side_effect=WfRacConnectionError("timed out")
    )
    with pytest.raises(WfRacConnectionError):
        await device.set_airco({AirconCommands.PresetTemp: 22.0}, log_failure=False)

    await _poll(device, 1_075)

    device._api.get_aircon_stats.assert_awaited_once()
    assert device.foreign_activity is False


async def test_no_skip_right_after_a_failed_poll(device):
    """A write answering in between resets the failure count; a read must prove
    the unit is back."""
    await _seen_harmless(device)
    device._api.get_aircon_stats.side_effect = WfRacConnectionError("down")
    await device._async_update_data()
    device._api.get_aircon_stats.side_effect = None
    await _status_request(device, 1_070)

    await _poll(device, 1_070)

    device._api.get_aircon_stats.assert_awaited_once()


async def test_a_poll_from_settings_that_cannot_show_the_fault_proves_nothing(
    device,
):
    """Off, the unit has too little left to move for an applied request to show."""
    device._api.get_aircon_stats.return_value = _poll_answer(1_000) | {
        "airconStat": OFF_PAYLOAD
    }
    await device._async_update_data()
    await _status_request(device, 1_010)
    device._api.get_aircon_stats.return_value = _poll_answer(1_010) | {
        "airconStat": OFF_PAYLOAD
    }
    await device._async_update_data()

    assert device.foreign_writers.request_seen_harmless is False


async def test_a_request_applied_after_a_skip_is_caught_by_the_next_answer(device):
    """Once a request is seen harmless the poll after one may go; a unit that
    starts applying it anyway shows it in the following request's answer."""
    await _seen_harmless(device)
    await _status_request(device, 1_070)
    await _poll(device, 1_070)
    assert device.polls_skipped == 1
    cleared = device._parser.to_base64(
        device._build_command(
            {
                AirconCommands.Operation: False,
                AirconCommands.OperationMode: 0,
                AirconCommands.AirFlow: 1,
                AirconCommands.WindDirectionUD: 1,
                AirconCommands.WindDirectionLR: 1,
            }
        )
    )
    device._api.send_airco_command = AsyncMock(
        side_effect=[await _echo(None, cleared), await _echo(None, cleared)]
    )
    device.adopt_status_request_mode = MagicMock()

    await _status_request(device, 1_130)

    device.adopt_status_request_mode.assert_called_once_with(STATUS_REQUEST_ECHO)


async def test_no_skip_after_a_write_whose_answer_does_not_decode(device):
    """Accepted, so it may have moved `expires`, but the answer says nothing."""
    await _seen_harmless(device)
    await _status_request(device, 1_070)
    device._api.send_airco_command = AsyncMock(return_value="!!not base64!!")
    with pytest.raises(ValueError):
        await device.set_airco({AirconCommands.PresetTemp: 22.0}, log_failure=False)

    await _poll(device, 1_100)

    device._api.get_aircon_stats.assert_awaited_once()


def test_the_setpoint_alone_does_not_make_the_fault_visible():
    """At its floor the setpoint cannot move down, so it is not counted."""
    before = {
        "Operation": True,
        "OperationMode": 0,
        "AirFlow": 1,
        "WindDirectionUD": 1,
        "WindDirectionLR": 2,
        "PresetTemp": 10.0,
    }
    assert not _could_show_applied_request(before)
    assert _could_show_applied_request(before | {"AirFlow": 3})


async def test_a_request_applied_after_a_skip_is_caught_by_the_next_real_poll(
    device,
):
    """With no further request due, the baseline the skip left waits for the read."""
    await _seen_harmless(device)
    await _status_request(device, 1_070)
    await _poll(device, 1_070)
    assert device.polls_skipped == 1
    cleared = await _echo(
        None,
        device._parser.to_base64(
            device._build_command(
                {
                    AirconCommands.Operation: False,
                    AirconCommands.OperationMode: 0,
                    AirconCommands.AirFlow: 1,
                    AirconCommands.WindDirectionUD: 1,
                    AirconCommands.WindDirectionLR: 1,
                }
            )
        ),
    )
    device.adopt_status_request_mode = MagicMock()

    device._api.get_aircon_stats.reset_mock()
    device._api.get_aircon_stats.return_value = _poll_answer(1_070) | {
        "airconStat": cleared
    }
    await device._async_update_data()

    device.adopt_status_request_mode.assert_called_once_with(STATUS_REQUEST_ECHO)
