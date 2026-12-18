"""An indoor unit's copies of the outdoor unit's readings, once it has one.

They are hidden, and the ones carrying operation data read through the
outdoor unit instead of asking their own module - so of the members only the
one the outdoor unit reads from is asked for those codes.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)
from pywfrac import SERVICE_DATA_CODE_BY_FIELD

from custom_components.mitsubishi_wf_rac import MitsubishiWfRacData
from custom_components.mitsubishi_wf_rac.config_flow import WfRacConfigFlow
from custom_components.mitsubishi_wf_rac.const import (
    ATTR_COMPRESSOR_FREQUENCY,
    ATTR_COOL_HOT_JUDGE,
    ATTR_EEV_POSITION,
    ATTR_OUTSIDE_TEMPERATURE,
    CONF_AIRCO_ID,
    CONF_ENTRY_TYPE,
    CONF_MEMBERS,
    DOMAIN,
    ENTRY_TYPE_OUTDOOR_UNIT,
)
from custom_components.mitsubishi_wf_rac.coordinator import Device
from custom_components.mitsubishi_wf_rac.outdoor import notify_indoor_unit_changed
from custom_components.mitsubishi_wf_rac.sensor import ServiceDataSensor
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from tests.unit.live_captures import LIVE_CAPTURES

FREQUENCY = SERVICE_DATA_CODE_BY_FIELD["CompressorFrequency"]
EEV = SERVICE_DATA_CODE_BY_FIELD["EevPosition"]
HIDER = er.RegistryEntryHider

type MemberFactory = Callable[[str, str], Awaitable[tuple[MockConfigEntry, Device]]]


@callback
def _noop() -> None:
    """A listener that only exists for its context."""


def _report(device: Device, **fields: object) -> None:
    """Put readings on a member as a poll would, and tell its listeners.

    A real poll stamps when each operation-data code arrived; the outdoor unit
    reads that to tell a fresh value from one carried across a source hop, so a
    coded field is stamped here the same way.
    """
    now = dt_util.utcnow()
    for name, value in fields.items():
        setattr(device.airco, name, value)
        code = SERVICE_DATA_CODE_BY_FIELD.get(name)
        if code is not None and value is not None:
            device.service_data._note_read(code, now)
    device.async_update_listeners()


@pytest.fixture
async def member(hass: HomeAssistant) -> AsyncIterator[MemberFactory]:
    """A loaded module entry around one live capture, no platforms set up."""
    built: list[tuple[MockConfigEntry, Device]] = []

    async def _build(name: str, capture: str) -> tuple[MockConfigEntry, Device]:
        airco_id = f"airco-{len(built)}"
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=name,
            data={CONF_AIRCO_ID: airco_id},
            options={},
            version=WfRacConfigFlow.VERSION,
            minor_version=WfRacConfigFlow.MINOR_VERSION,
        )
        entry.add_to_hass(hass)
        device = Device(
            hass,
            entry,
            name,
            "127.0.0.1",
            51443,
            "device-id",
            "operator-id",
            airco_id,
        )
        device._api = AsyncMock()
        device._api.get_aircon_stats.return_value = {
            "numOfAccount": 1,
            "airconStat": LIVE_CAPTURES[capture][0],
        }
        assert await device.update()
        entry.runtime_data = MitsubishiWfRacData(device)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        built.append((entry, device))
        return entry, device

    yield _build

    for entry, device in built:
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        await device.async_shutdown()


def _copy(hass: HomeAssistant, entry: MockConfigEntry, kind: str) -> er.RegistryEntry:
    """Register an indoor unit's sensor as its platform would."""
    airco_id = entry.data[CONF_AIRCO_ID]
    return er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}-{airco_id}-{kind}-sensor",
        config_entry=entry,
    )


def _button(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> er.RegistryEntry:
    """Register an indoor unit's button as its platform would."""
    airco_id = entry.data[CONF_AIRCO_ID]
    return er.async_get(hass).async_get_or_create(
        "button",
        DOMAIN,
        f"{DOMAIN}-{airco_id}-{key}",
        config_entry=entry,
    )


def _hidden_by(hass: HomeAssistant, registered: er.RegistryEntry) -> HIDER | None:
    current = er.async_get(hass).async_get(registered.entity_id)
    assert current is not None
    return current.hidden_by


async def _outdoor(hass: HomeAssistant, *members: MockConfigEntry) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Outdoor unit",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
            CONF_MEMBERS: [member.entry_id for member in members],
        },
        version=WfRacConfigFlow.VERSION,
        minor_version=WfRacConfigFlow.MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_copies_are_hidden_and_given_back_on_removal(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    frequency = _copy(hass, first_entry, ATTR_COMPRESSOR_FREQUENCY)
    outside = _copy(hass, first_entry, ATTR_OUTSIDE_TEMPERATURE)
    eev = _copy(hass, first_entry, ATTR_EEV_POSITION)
    cool_heat = _copy(hass, first_entry, ATTR_COOL_HOT_JUDGE)
    users_own = _copy(hass, second_entry, ATTR_COMPRESSOR_FREQUENCY)
    er.async_get(hass).async_update_entity(users_own.entity_id, hidden_by=HIDER.USER)

    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert _hidden_by(hass, frequency) is HIDER.INTEGRATION
    assert _hidden_by(hass, outside) is HIDER.INTEGRATION
    # Readings of the indoor unit itself stay in view.
    assert _hidden_by(hass, eev) is None
    assert _hidden_by(hass, cool_heat) is None
    assert _hidden_by(hass, users_own) is HIDER.USER

    assert await hass.config_entries.async_remove(outdoor.entry_id)
    await hass.async_block_till_done()

    assert _hidden_by(hass, frequency) is None
    assert _hidden_by(hass, outside) is None
    assert _hidden_by(hass, users_own) is HIDER.USER


async def test_energy_copies_and_reset_button_are_hidden_and_given_back(
    hass: HomeAssistant, member: MemberFactory
):
    """The per-head energy sensors report the whole outdoor unit, so on a
    multi-split they are hidden in favour of the outdoor unit's own, and the
    per-head reset button with them. All come back when the unit goes away."""
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    energy = _copy(hass, first_entry, "energy")
    energy_total = _copy(hass, first_entry, "energy-total")
    reset = _button(hass, first_entry, "reset-energy-total")

    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert _hidden_by(hass, energy) is HIDER.INTEGRATION
    assert _hidden_by(hass, energy_total) is HIDER.INTEGRATION
    assert _hidden_by(hass, reset) is HIDER.INTEGRATION

    assert await hass.config_entries.async_remove(outdoor.entry_id)
    await hass.async_block_till_done()

    assert _hidden_by(hass, energy) is None
    assert _hidden_by(hass, energy_total) is None
    assert _hidden_by(hass, reset) is None


async def test_a_reload_keeps_the_copies_hidden(
    hass: HomeAssistant, member: MemberFactory
):
    """A restart is an unload too; the outdoor unit comes back."""
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    frequency = _copy(hass, first_entry, ATTR_COMPRESSOR_FREQUENCY)
    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert await hass.config_entries.async_unload(outdoor.entry_id)
    await hass.async_block_till_done()

    assert _hidden_by(hass, frequency) is HIDER.INTEGRATION


async def test_disabling_the_outdoor_unit_gives_the_copies_back(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    frequency = _copy(hass, first_entry, ATTR_COMPRESSOR_FREQUENCY)
    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert await hass.config_entries.async_set_disabled_by(
        outdoor.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()

    assert _hidden_by(hass, frequency) is None


async def test_a_former_member_gets_its_copies_back(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    third_entry, _ = await member("Study", "off")
    leaving = _copy(hass, third_entry, ATTR_COMPRESSOR_FREQUENCY)
    staying = _copy(hass, first_entry, ATTR_COMPRESSOR_FREQUENCY)
    outdoor = await _outdoor(hass, first_entry, second_entry, third_entry)
    assert _hidden_by(hass, leaving) is HIDER.INTEGRATION

    hass.config_entries.async_update_entry(
        outdoor,
        data={
            **outdoor.data,
            CONF_MEMBERS: [first_entry.entry_id, second_entry.entry_id],
        },
    )
    assert await hass.config_entries.async_reload(outdoor.entry_id)
    await hass.async_block_till_done()

    assert _hidden_by(hass, leaving) is None
    assert _hidden_by(hass, staying) is HIDER.INTEGRATION


async def test_only_the_source_is_asked_for_outdoor_codes(
    hass: HomeAssistant, member: MemberFactory
):
    """Every request takes a module's write lock for a minute."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    # What each indoor unit's own enabled sensors subscribe.
    for device in (first, second):
        device.async_add_listener(_noop, context=FREQUENCY)
        device.async_add_listener(_noop, context=EEV)
    assert FREQUENCY in second._subscribed_service_data_codes()

    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert outdoor.runtime_data.unit.source is first
    assert FREQUENCY in first._subscribed_service_data_codes()
    assert FREQUENCY not in second._subscribed_service_data_codes()
    # Readings of the indoor unit itself are still asked from each.
    assert EEV in second._subscribed_service_data_codes()

    assert await hass.config_entries.async_unload(outdoor.entry_id)
    await hass.async_block_till_done()

    assert FREQUENCY in second._subscribed_service_data_codes()


async def test_a_copy_reads_through_the_outdoor_unit(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "off")
    copy = ServiceDataSensor(second, ATTR_COMPRESSOR_FREQUENCY)
    copy.hass = hass
    copy.platform = MockEntityPlatform(hass)
    copy.entity_id = "sensor.bathroom_compressor_frequency"
    await copy.async_added_to_hass()

    second.airco.CompressorFrequency = 12.0
    copy._handle_coordinator_update()
    assert copy.native_value == 12.0

    await _outdoor(hass, first_entry, second_entry)
    _report(first, CompressorFrequency=32.7)
    await hass.async_block_till_done()

    assert copy.native_value == 32.7
    assert copy.available

    # The member it reads from going away hands over to the next. The new
    # source was only asked for these codes once it became the source, so its
    # reading is unknown until its own answer arrives - not the value it still
    # carried from before.
    notify_indoor_unit_changed(hass, first_entry.entry_id, None)
    await hass.async_block_till_done()
    assert copy.native_value is None

    _report(second, CompressorFrequency=12.0)
    await hass.async_block_till_done()
    assert copy.native_value == 12.0

    # Added by hand rather than through a platform, so it is unhooked the same
    # way: the callbacks it registered with async_on_remove.
    copy._call_on_remove_callbacks()
