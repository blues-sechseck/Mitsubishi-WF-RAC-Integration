"""The request size one unit tolerates: selection, bookkeeping, storage, diagnostics."""

from datetime import timedelta
import json
import logging
from unittest.mock import AsyncMock

from aiohttp import ClientConnectorError, ClientOSError
from aiohttp.client_reqrep import ConnectionKey
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pywfrac import (
    SERVICE_DATA_BUDGET,
    SERVICE_DATA_COMPRESSOR_FREQ,
    SERVICE_DATA_DISCHARGE_SUPERHEAT_RAW,
    SERVICE_DATA_EEV_PULSES,
    SERVICE_DATA_HOT_GAS_TEMP,
    SERVICE_DATA_INDOOR_COIL_OUTLET_RAW,
    SERVICE_DATA_INDOOR_COIL_RAW,
    SERVICE_DATA_OPERATING_CURRENT,
    SERVICE_DATA_OUTDOOR_COIL_RAW,
    Aircon,
    WfRacConnectionError,
    WfRacMalformedResponseError,
)

from custom_components.mitsubishi_wf_rac import (
    MitsubishiWfRacData,
    service_data as service_data_module,
)
from custom_components.mitsubishi_wf_rac.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.mitsubishi_wf_rac.service_data import (
    SERVICE_DATA_PIGGYBACK_BONUS,
    ServiceDataChannel,
    create_size_store,
    service_data_expiry,
)
from homeassistant.util import dt as dt_util

FAST_CODES = (
    SERVICE_DATA_COMPRESSOR_FREQ,
    SERVICE_DATA_OPERATING_CURRENT,
    SERVICE_DATA_EEV_PULSES,
    SERVICE_DATA_INDOOR_COIL_OUTLET_RAW,
    SERVICE_DATA_HOT_GAS_TEMP,
    SERVICE_DATA_OUTDOOR_COIL_RAW,
)


def _limit(channel, size: int) -> None:
    """Put the unit at a learned limit below the budget."""
    channel._size._limit = size


def _read(channel, code: int, seconds: float) -> None:
    """The code was read `seconds` before this poll's request goes out."""
    sent = dt_util.utcnow() + channel.offset
    channel._note_read(code, sent - timedelta(seconds=seconds))


def _prove(channel, *codes: int) -> None:
    for code in codes:
        channel._refusals.note_answered(code)


# --- selection ---------------------------------------------------------------


def test_a_smaller_limit_caps_the_request_and_rotates_the_rest(platform_device):
    channel = platform_device.service_data
    _limit(channel, 3)
    _prove(channel, *FAST_CODES)
    for code in FAST_CODES:
        _read(channel, code, 60)

    first = channel.select(FAST_CODES, platform_device.airco)
    for code in first:
        _read(channel, code, 0)
    second = channel.select(FAST_CODES, platform_device.airco)

    assert len(first) == len(second) == 3
    assert not set(first) & set(second)


def test_the_hvac_action_codes_take_a_scarce_slot_before_the_sensors(platform_device):
    channel = platform_device.service_data
    _limit(channel, 1)
    codes = (*FAST_CODES, SERVICE_DATA_INDOOR_COIL_RAW)
    _prove(channel, *codes)
    for code in codes:
        _read(channel, code, 60)

    assert channel.select(codes, platform_device.airco) == (
        SERVICE_DATA_INDOOR_COIL_RAW,
    )


def test_a_sensor_far_behind_still_beats_the_piggyback_codes(platform_device):
    channel = platform_device.service_data
    _limit(channel, 1)
    codes = (*FAST_CODES, SERVICE_DATA_INDOOR_COIL_RAW)
    _prove(channel, *codes)
    for code in codes:
        _read(channel, code, 60)
    behind = 60 * (1 + SERVICE_DATA_PIGGYBACK_BONUS + 0.5)
    _read(channel, SERVICE_DATA_COMPRESSOR_FREQ, behind)

    assert channel.select(codes, platform_device.airco) == (
        SERVICE_DATA_COMPRESSOR_FREQ,
    )


def test_the_full_limit_changes_nothing(platform_device):
    channel = platform_device.service_data
    assert channel.limit == SERVICE_DATA_BUDGET
    _prove(channel, *FAST_CODES)
    assert len(channel.select(FAST_CODES, platform_device.airco)) == len(FAST_CODES)


# --- expiry follows the rotation ---------------------------------------------


def test_rotation_is_one_while_everything_fits(platform_device, monkeypatch):
    channel = platform_device.service_data
    monkeypatch.setattr(
        platform_device, "subscribed_service_data_codes", lambda: FAST_CODES
    )
    assert channel.rotation() == 1.0
    _limit(channel, len(FAST_CODES))
    assert channel.rotation() == 1.0


def test_rotation_grows_with_the_codes_that_do_not_fit(platform_device, monkeypatch):
    channel = platform_device.service_data
    monkeypatch.setattr(
        platform_device, "subscribed_service_data_codes", lambda: FAST_CODES
    )
    _limit(channel, 2)
    assert channel.rotation() == pytest.approx(3.0)
    assert channel.expiry(SERVICE_DATA_COMPRESSOR_FREQ) == service_data_expiry(
        SERVICE_DATA_COMPRESSOR_FREQ, rotation=3.0
    )
    assert channel.expiry(SERVICE_DATA_COMPRESSOR_FREQ) > service_data_expiry(
        SERVICE_DATA_COMPRESSOR_FREQ
    )


def test_slow_codes_weigh_less_in_the_rotation(platform_device, monkeypatch):
    channel = platform_device.service_data
    codes = (SERVICE_DATA_COMPRESSOR_FREQ, SERVICE_DATA_DISCHARGE_SUPERHEAT_RAW)
    monkeypatch.setattr(platform_device, "subscribed_service_data_codes", lambda: codes)
    _limit(channel, 1)
    assert channel.rotation() == pytest.approx(1.2)


def test_a_value_waiting_for_its_turn_does_not_expire(platform_device, monkeypatch):
    channel = platform_device.service_data
    monkeypatch.setattr(
        platform_device, "subscribed_service_data_codes", lambda: FAST_CODES
    )
    platform_device._airco.CompressorFrequency = 40.0
    age = service_data_expiry(SERVICE_DATA_COMPRESSOR_FREQ).total_seconds() + 60

    # Everything fits: a value this old is a stale one.
    _read(channel, SERVICE_DATA_COMPRESSOR_FREQ, age)
    new_airco = Aircon()
    channel.carry_forward(new_airco)
    assert new_airco.CompressorFrequency is None

    # Two slots for six codes: it has only been waiting for its turn.
    channel._expired = False
    _limit(channel, 2)
    _read(channel, SERVICE_DATA_COMPRESSOR_FREQ, age)
    new_airco = Aircon()
    channel.carry_forward(new_airco)
    assert new_airco.CompressorFrequency == 40.0
    assert channel._expired is False


# --- the size bookkeeping ----------------------------------------------------


def test_settled_requests_feed_the_size_limit(platform_device):
    channel = platform_device.service_data
    channel.note_request(FAST_CODES, refused=False, settled=True)
    channel.note_request(FAST_CODES, refused=True, settled=True)
    row = channel.budget_summary()["sizes"][str(len(FAST_CODES))]
    assert row == {"requests": 2, "refused": 1}


def test_unsettled_requests_are_load_but_no_evidence(platform_device):
    channel = platform_device.service_data
    channel.note_request(FAST_CODES, refused=True)
    assert channel.budget_summary()["sizes"] == {}
    assert channel.load_summary()["requests"] == 1
    assert channel.load_summary()["refused"] == 1


def test_a_request_holding_an_unproven_or_stretched_code_is_not_settled(
    platform_device,
):
    channel = platform_device.service_data
    assert not channel.is_settled(FAST_CODES, ())
    _prove(channel, *FAST_CODES)
    assert channel.is_settled(FAST_CODES, ())
    channel._refusals._factors[FAST_CODES[0]] = 2
    assert not channel.is_settled(FAST_CODES, ())
    channel._refusals._factors.clear()
    assert not channel.is_settled(FAST_CODES, (0x10,))  # research code not answered yet
    platform_device.research_data.states[0x10] = "ok"
    assert channel.is_settled(FAST_CODES, (0x10,))


def test_a_lowered_limit_is_logged_and_restarts_the_stretch_evidence(
    platform_device, caplog
):
    channel = platform_device.service_data
    caplog.set_level(logging.DEBUG, logger="custom_components.mitsubishi_wf_rac")
    now = dt_util.utcnow().timestamp()
    for i in range(30):
        channel._size.note_request(3, refused=False, settled=True, now=now + i)
    restarted = []
    channel._refusals.restart_stretch_evidence = lambda: restarted.append(True)

    big = tuple(range(0x20, 0x20 + SERVICE_DATA_BUDGET))
    for i in range(30):
        channel.note_request(big, refused=i % 3 == 0, settled=True)

    assert channel.limit == SERVICE_DATA_BUDGET - 1
    assert restarted
    assert any(
        "request size limit 10 -> 9 (refusals)" in record.message
        for record in caplog.records
    )
    assert all(record.levelno <= logging.INFO for record in caplog.records)


async def test_requests_while_paused_do_not_count_for_the_size(
    platform_device, monkeypatch
):
    channel = platform_device.service_data
    monkeypatch.setattr(
        service_data_module, "SERVICE_DATA_REQUEST_OFFSET", timedelta(0)
    )
    monkeypatch.setattr(
        channel, "_paused_until", dt_util.utcnow() + timedelta(minutes=5)
    )
    _prove(channel, SERVICE_DATA_INDOOR_COIL_RAW)
    platform_device.set_airco = AsyncMock()

    await channel.async_request((SERVICE_DATA_INDOOR_COIL_RAW,))

    assert channel.budget_summary()["sizes"] == {}
    assert channel.load_summary()["requests"] == 1


async def test_a_settled_request_counts_under_its_size(platform_device, monkeypatch):
    channel = platform_device.service_data
    monkeypatch.setattr(
        service_data_module, "SERVICE_DATA_REQUEST_OFFSET", timedelta(0)
    )
    _prove(channel, *FAST_CODES)
    platform_device.set_airco = AsyncMock()

    await channel.async_request(FAST_CODES)

    assert channel.budget_summary()["sizes"] == {
        str(len(FAST_CODES)): {"requests": 1, "refused": 0}
    }


def _connection_error(cause: Exception) -> WfRacConnectionError:
    error = WfRacConnectionError(f"Aircon returned error: {cause}")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "error",
    [
        _connection_error(TimeoutError()),
        _connection_error(ClientOSError(104, "Connection reset by peer")),
        WfRacMalformedResponseError("not UTF-8"),
    ],
    ids=["timeout", "reset", "garbled"],
)
async def test_a_lost_answer_counts_against_the_size(
    platform_device, monkeypatch, error
):
    """An overloaded unit loses or garbles answers long before it refuses."""
    channel = platform_device.service_data
    monkeypatch.setattr(
        service_data_module, "SERVICE_DATA_REQUEST_OFFSET", timedelta(0)
    )
    _prove(channel, *FAST_CODES)
    platform_device.set_airco = AsyncMock(side_effect=error)

    await channel.async_request(FAST_CODES)

    assert channel.budget_summary()["sizes"] == {
        str(len(FAST_CODES)): {"requests": 1, "refused": 1}
    }


async def test_a_unit_that_is_away_says_nothing_about_the_size(
    platform_device, monkeypatch
):
    channel = platform_device.service_data
    monkeypatch.setattr(
        service_data_module, "SERVICE_DATA_REQUEST_OFFSET", timedelta(0)
    )
    _prove(channel, *FAST_CODES)
    refused = ClientConnectorError(
        ConnectionKey("10.0.0.2", 51443, False, None, None, None, None),
        OSError(111, "Connection refused"),
    )
    platform_device.set_airco = AsyncMock(side_effect=_connection_error(refused))

    await channel.async_request(FAST_CODES)

    assert channel.budget_summary()["sizes"] == {}


# --- storage -----------------------------------------------------------------


def _learned(channel) -> None:
    now = dt_util.utcnow().timestamp()
    for i in range(30):
        channel._size.note_request(3, refused=False, settled=True, now=now + i)
    for i in range(30):
        channel._size.note_request(
            10, refused=i % 3 == 0, settled=True, now=now + 100 + i
        )
    assert channel.limit == 9


async def test_the_limit_survives_a_restart(platform_device, hass, hass_storage):
    channel = platform_device.service_data
    _learned(channel)
    await channel.async_flush()
    key = f"mitsubishi_wf_rac.request_size.{platform_device.entry_id}"
    assert key in hass_storage
    assert json.dumps(hass_storage[key]["data"])

    again = ServiceDataChannel(
        platform_device, create_size_store(hass, platform_device.entry_id)
    )
    await again.async_load()
    again.note_firmware(platform_device.firmware)

    assert again.limit == 9
    assert again.budget_summary()["sizes"] == channel.budget_summary()["sizes"]


async def test_a_new_firmware_discards_the_stored_limit(platform_device, hass):
    channel = platform_device.service_data
    _learned(channel)
    await channel.async_flush()

    again = ServiceDataChannel(
        platform_device, create_size_store(hass, platform_device.entry_id)
    )
    await again.async_load()
    again.note_firmware("another, mcu: 9, wireless: 9")

    assert again.limit == SERVICE_DATA_BUDGET
    assert again.budget_summary()["sizes"] == {}


async def test_a_firmware_change_while_running_starts_over(platform_device):
    channel = platform_device.service_data
    _learned(channel)
    channel.note_firmware(platform_device.firmware)  # same: nothing happens
    assert channel.limit == 9

    channel.note_firmware("another, mcu: 9, wireless: 9")

    assert channel.limit == SERVICE_DATA_BUDGET


@pytest.mark.parametrize(
    "stored", ["x", [], {"firmware": 3}, {"firmware": "f", "size": "x"}]
)
async def test_a_garbled_store_starts_fresh(
    platform_device, hass, hass_storage, stored
):
    key = f"mitsubishi_wf_rac.request_size.{platform_device.entry_id}"
    hass_storage[key] = {"version": 1, "key": key, "data": stored}
    again = ServiceDataChannel(
        platform_device, create_size_store(hass, platform_device.entry_id)
    )
    await again.async_load()
    again.note_firmware(platform_device.firmware)
    assert again.limit == SERVICE_DATA_BUDGET


async def test_the_store_is_written_after_a_change(
    platform_device, hass_storage, freezer
):
    channel = platform_device.service_data
    key = f"mitsubishi_wf_rac.request_size.{platform_device.entry_id}"
    hass_storage.pop(key, None)
    _learned(channel)
    channel._schedule_size_save()

    freezer.tick(timedelta(seconds=120))
    async_fire_time_changed(platform_device.hass)
    await platform_device.hass.async_block_till_done()

    assert hass_storage[key]["data"]["size"]["limit"] == 9


# --- diagnostics -------------------------------------------------------------


async def test_diagnostics_carry_the_size_limit_and_the_load(platform_device, hass):
    entry = MockConfigEntry(domain="mitsubishi_wf_rac")
    entry.runtime_data = MitsubishiWfRacData(platform_device)
    channel = platform_device.service_data
    _learned(channel)
    channel.note_request(FAST_CODES, refused=True)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    # The fixture's API is a mock, so only the new blocks can be serialised.
    json.dumps([diagnostics["service_data_budget"], diagnostics["service_data_load"]])

    budget = diagnostics["service_data_budget"]
    assert budget["limit"] == 9
    assert budget["firmware"] == platform_device.firmware
    assert budget["last_change"]["from"] == 10
    assert budget["last_change"]["to"] == 9
    assert budget["last_change"]["at"].endswith("+00:00")
    assert budget["next_probe_at"].endswith("+00:00")
    assert budget["sizes"]["3"] == {"requests": 30, "refused": 0}
    load = diagnostics["service_data_load"]
    assert load["requests"] == 1
    assert load["codes"] == len(FAST_CODES)
    assert load["refused"] == 1
    assert set(load) == {
        "since",
        "requests",
        "codes",
        "refused",
        "requests_per_hour",
        "codes_per_hour",
    }
