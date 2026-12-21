"""A shared outdoor unit: which member it reads from, and what it leaves alone.

Members are built the way the other integration tests build a Device - one
parsed live capture each, the module's API mocked out - and put behind a
config entry marked as loaded. The outdoor unit's own entry goes through the
real setup, so its entities are the ones a user gets.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import SERVICE_DATA_CODE_BY_FIELD

from custom_components.mitsubishi_wf_rac import (
    MitsubishiWfRacData,
    async_remove_entry,
    binary_sensor,
)
from custom_components.mitsubishi_wf_rac.config_flow import WfRacConfigFlow
from custom_components.mitsubishi_wf_rac.const import (
    CONF_AIRCO_ID,
    CONF_ENERGY_SENSOR,
    CONF_ENTRY_TYPE,
    CONF_FAN_POWER_MAX,
    CONF_FAN_POWER_MIN,
    CONF_MEMBERS,
    CONF_POWER_SENSOR,
    DOMAIN,
    ENTRY_TYPE_OUTDOOR_UNIT,
)
from custom_components.mitsubishi_wf_rac.coordinator import Device
from custom_components.mitsubishi_wf_rac.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.mitsubishi_wf_rac.outdoor import (
    OutdoorUnit,
    notify_indoor_unit_changed,
    outdoor_unit_identifier,
    waiting_for_outdoor_unit,
)
from custom_components.mitsubishi_wf_rac.outdoor_group import Fingerprint, get_tracker
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from tests.unit.live_captures import LIVE_CAPTURES

FREQUENCY = SERVICE_DATA_CODE_BY_FIELD["CompressorFrequency"]

type MemberFactory = Callable[[str, str], Awaitable[tuple[MockConfigEntry, Device]]]


@pytest.fixture
async def member(hass: HomeAssistant) -> AsyncIterator[MemberFactory]:
    """Build a loaded module entry around one live capture."""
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
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, airco_id)}
        )
        built.append((entry, device))
        return entry, device

    yield _build

    for entry, device in built:
        # Not through the real unload: no platform of these was ever set up.
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        await device.async_shutdown()


async def _outdoor(
    hass: HomeAssistant,
    *members: MockConfigEntry,
    options: dict[str, object] | None = None,
) -> MockConfigEntry:
    """Set up an outdoor unit over the given module entries."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Outdoor unit",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
            CONF_MEMBERS: [member.entry_id for member in members],
        },
        options=options or {},
        version=WfRacConfigFlow.VERSION,
        minor_version=WfRacConfigFlow.MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _unit(entry: MockConfigEntry) -> OutdoorUnit:
    return entry.runtime_data.unit


def _state(hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{DOMAIN}-outdoor-{entry.entry_id}-{key}"
    )
    assert entity_id is not None, key
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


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


async def test_reads_from_the_member_that_is_running(
    hass: HomeAssistant, member: MemberFactory
):
    off_entry, off = await member("Bedroom", "off")
    on_entry, on = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, off_entry, on_entry)

    _report(off, CompressorFrequency=11.0)
    _report(on, CompressorFrequency=32.7)
    await hass.async_block_till_done()

    assert _unit(outdoor).source is on
    assert _state(hass, outdoor, "sensor", "compressor_frequency") == "32.7"


async def test_source_stays_until_another_member_ranks_higher(
    hass: HomeAssistant, member: MemberFactory
):
    """Two running units poll a few seconds apart and disagree by a step.

    Following whichever updated last would make the reading flicker between
    them, so the source only changes when it stops being as good as another.
    """
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)
    unit = _unit(outdoor)
    assert unit.source is first

    _report(second, CompressorFrequency=33.0)
    assert unit.source is first

    _report(first, Operation=False)
    assert unit.source is second

    # Back on, and now merely as good as the one that took over.
    _report(first, Operation=True)
    assert unit.source is second


async def test_codes_are_requested_from_the_source_only(
    hass: HomeAssistant, member: MemberFactory
):
    """Each request takes a module's write lock, so one module is asked."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert FREQUENCY in first._subscribed_service_data_codes()
    assert FREQUENCY not in second._subscribed_service_data_codes()

    _report(first, Operation=False)

    assert _unit(outdoor).source is second
    assert FREQUENCY not in first._subscribed_service_data_codes()
    assert FREQUENCY in second._subscribed_service_data_codes()


async def test_a_reading_the_source_lacks_is_unknown_not_another_members(
    hass: HomeAssistant, member: MemberFactory
):
    """No fallback to a member that is not the source: its operation data is
    not being refreshed, so it could be minutes old. A reading the source has
    not answered is unknown, not borrowed from a sibling."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    _report(second, HotGasTemp=41.5)
    await hass.async_block_till_done()

    assert _unit(outdoor).source is first
    assert first.airco.HotGasTemp is None
    assert _state(hass, outdoor, "sensor", "hot_gas_temp") == STATE_UNKNOWN


async def test_a_reading_carried_across_a_source_hop_is_unknown_until_it_arrives(
    hass: HomeAssistant, member: MemberFactory
):
    """A member is only asked for these codes while it is the source, so the
    reading it still carries from an earlier turn as the source (held by
    carry_forward until it expires) is stale. When it is chosen again that
    value is not shown as current until a fresh one arrives."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)
    unit = _unit(outdoor)
    assert unit.source is first

    # first answers while it is the source.
    _report(first, CompressorFrequency=30.0)
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", "compressor_frequency") == "30.0"

    # The source hops to second. first keeps its carried 30.0 but is no longer
    # asked for the code.
    _report(first, Operation=False)
    await hass.async_block_till_done()
    assert unit.source is second
    _report(second, CompressorFrequency=42.0)
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", "compressor_frequency") == "42.0"

    # The source hops back to first: running again while second stops. Its
    # 30.0 is from before this turn as the source and must not show as current.
    _report(first, Operation=True)
    await hass.async_block_till_done()
    _report(second, Operation=False)
    await hass.async_block_till_done()
    assert unit.source is first
    assert first.airco.CompressorFrequency == 30.0
    assert _state(hass, outdoor, "sensor", "compressor_frequency") == STATE_UNKNOWN

    # Once first answers again, the fresh reading is shown.
    _report(first, CompressorFrequency=31.0)
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", "compressor_frequency") == "31.0"


async def test_cool_heat_status_is_taken_from_a_member_with_demand(
    hass: HomeAssistant, member: MemberFactory
):
    """A unit that is off does not say what the compressor is doing."""
    off_entry, _ = await member("Bedroom", "off")
    on_entry, on = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, off_entry, on_entry)

    _report(on, CoolHotJudge=True, CompressorRunning=True)
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", "cool_hot_judge") == "heating"


async def test_cool_heat_status_is_kept_when_demand_ends(
    hass: HomeAssistant, member: MemberFactory
):
    """The outdoor unit keeps its mode while it idles."""
    on_entry, on = await member("Bathroom", "on_heat")
    other_entry, _ = await member("Bedroom", "off")
    outdoor = await _outdoor(hass, on_entry, other_entry)

    _report(on, CoolHotJudge=True, CompressorRunning=True)
    await hass.async_block_till_done()
    _report(on, CompressorRunning=False)
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", "cool_hot_judge") == "heating"

    _report(on, Operation=False)
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", "cool_hot_judge") == "heating"


async def test_cool_heat_status_is_unknown_before_any_demand(
    hass: HomeAssistant, member: MemberFactory
):
    """A running member without demand says nothing about the outdoor unit."""
    first_entry, first = await member("Bedroom", "on_cool")
    second_entry, _ = await member("Bathroom", "off")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    _report(first, Operation=True, CoolHotJudge=False, CompressorRunning=False)
    await hass.async_block_till_done()

    assert _unit(outdoor).cool_hot_judge() is None
    assert _state(hass, outdoor, "sensor", "cool_hot_judge") == STATE_UNKNOWN
    assert waiting_for_outdoor_unit(first) is None


async def test_cool_heat_status_prefers_a_member_with_compressor_demand(
    hass: HomeAssistant, member: MemberFactory
):
    """In a mode conflict the losing member is on too, but the compressor is
    not running for it; the member with demand names the real direction."""
    waiting_entry, waiting = await member("Bedroom", "on_cool")
    served_entry, served = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, waiting_entry, served_entry)
    # The source (picked first) is the one that would mislead the old logic.
    assert _unit(outdoor).source is waiting

    _report(waiting, Operation=True, CoolHotJudge=False, CompressorRunning=False)
    _report(served, Operation=True, CoolHotJudge=True, CompressorRunning=True)
    await hass.async_block_till_done()

    assert _state(hass, outdoor, "sensor", "cool_hot_judge") == "heating"

    # The losing head keeps reporting its own direction; the outdoor unit's
    # does not follow it once the served head's demand ends.
    _report(served, CompressorRunning=False)
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", "cool_hot_judge") == "heating"


async def test_waiting_for_outdoor_unit_flags_the_blocked_member(
    hass: HomeAssistant, member: MemberFactory
):
    """On and set to the direction the outdoor unit is not running in."""
    blocked_entry, blocked = await member("Bedroom", "on_cool")
    served_entry, served = await member("Bathroom", "on_heat")
    await _outdoor(hass, blocked_entry, served_entry)

    _report(served, Operation=True, CoolHotJudge=True, CompressorRunning=True)
    _report(blocked, Operation=True, CoolHotJudge=False, CompressorRunning=False)
    await hass.async_block_till_done()

    assert waiting_for_outdoor_unit(served) is False
    assert waiting_for_outdoor_unit(blocked) is True


async def test_a_satisfied_member_in_the_running_direction_is_not_waiting(
    hass: HomeAssistant, member: MemberFactory
):
    """Demand off but the same direction the outdoor unit runs: just idle."""
    idle_entry, idle = await member("Bedroom", "on_heat")
    served_entry, served = await member("Bathroom", "on_heat")
    await _outdoor(hass, idle_entry, served_entry)

    _report(served, Operation=True, CoolHotJudge=True, CompressorRunning=True)
    _report(idle, Operation=True, CoolHotJudge=True, CompressorRunning=False)
    await hass.async_block_till_done()

    assert waiting_for_outdoor_unit(idle) is False


async def test_not_waiting_without_an_outdoor_unit(
    hass: HomeAssistant, member: MemberFactory
):
    """A unit that belongs to no outdoor unit has no direction to wait on."""
    _entry, device = await member("Bedroom", "on_cool")
    assert waiting_for_outdoor_unit(device) is None


async def _waiting_sensors(
    hass: HomeAssistant, entry: MockConfigEntry
) -> list[binary_sensor.WaitingForOutdoorUnitBinarySensor]:
    """Run the binary sensor platform setup; the returned list fills as it adds."""
    added: list[binary_sensor.WaitingForOutdoorUnitBinarySensor] = []

    def _add(entities):
        added.extend(
            e
            for e in entities
            if isinstance(e, binary_sensor.WaitingForOutdoorUnitBinarySensor)
        )

    await binary_sensor.async_setup_entry(hass, entry, _add)
    return added


async def test_waiting_sensor_is_not_created_without_an_outdoor_unit(
    hass: HomeAssistant, member: MemberFactory
):
    entry, _ = await member("Bedroom", "on_cool")
    assert await _waiting_sensors(hass, entry) == []


async def test_waiting_sensor_follows_the_outdoor_unit_membership(
    hass: HomeAssistant, member: MemberFactory
):
    """Created once the unit shares an outdoor unit, a regular entity."""
    first_entry, first = await member("Bedroom", "on_cool")
    second_entry, _ = await member("Bathroom", "on_heat")
    added = await _waiting_sensors(hass, first_entry)
    assert added == []

    await _outdoor(hass, first_entry, second_entry)

    assert len(added) == 1
    sensor = added[0]
    assert sensor.entity_registry_enabled_default is True
    assert sensor.entity_category is None
    assert sensor.available is True
    assert first.outdoor_unit is not None


async def test_waiting_sensor_is_not_created_on_a_single_split(
    hass: HomeAssistant, member: MemberFactory
):
    entry, _ = await member("Bedroom", "on_cool")
    added = await _waiting_sensors(hass, entry)
    await _outdoor(hass, entry)
    assert added == []


async def test_waiting_sensor_is_unavailable_when_the_unit_is_left_alone(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, first = await member("Bedroom", "on_cool")
    second_entry, _ = await member("Bathroom", "on_heat")
    added = await _waiting_sensors(hass, first_entry)
    outdoor = await _outdoor(hass, first_entry, second_entry)
    assert added[0].available is True

    assert await hass.config_entries.async_unload(outdoor.entry_id)
    assert first.outdoor_unit is None
    assert added[0].available is False


async def test_outdoor_temperature_needs_no_operation_data(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert float(_state(hass, outdoor, "sensor", "outside_temperature")) == (
        first.airco.OutdoorTemp
    )


async def test_energy_total_counts_one_running_member_and_hands_over(
    hass: HomeAssistant, member: MemberFactory
):
    """Each running member's counter reports the whole outdoor unit, so the
    total follows one of them; when it stops, the next running one takes over
    from its current reading."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    _report(first, Electric=1.0)
    _report(second, Electric=3.0)
    outdoor = await _outdoor(hass, first_entry, second_entry)
    assert float(_state(hass, outdoor, "sensor", "energy-total")) == 0.0

    _report(first, Electric=1.5)
    _report(second, Electric=3.5)
    await hass.async_block_till_done()
    assert float(_state(hass, outdoor, "sensor", "energy-total")) == 0.5

    _report(second, Electric=3.75)
    _report(first, Operation=False, Electric=1.75)
    await hass.async_block_till_done()
    assert float(_state(hass, outdoor, "sensor", "energy-total")) == 0.75

    _report(second, Electric=4.25)
    await hass.async_block_till_done()
    assert float(_state(hass, outdoor, "sensor", "energy-total")) == 1.25


async def test_energy_total_ignores_a_member_that_is_off(
    hass: HomeAssistant, member: MemberFactory
):
    """A member that is off holds an old counter, however high; only the
    running member's steps count."""
    off_entry, off = await member("Bedroom", "off")
    on_entry, on = await member("Bathroom", "on_heat")
    _report(off, Electric=9.0)
    _report(on, Electric=0.0)
    outdoor = await _outdoor(hass, off_entry, on_entry)

    _report(on, Electric=0.5)
    _report(off, Electric=9.0)
    await hass.async_block_till_done()
    assert float(_state(hass, outdoor, "sensor", "energy-total")) == 0.5


async def test_energy_total_reset_button_is_on_the_outdoor_unit(
    hass: HomeAssistant, member: MemberFactory
):
    """The outdoor entry sets up the button platform, so its reset button
    exists and pressing it brings the total back to zero."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    _report(first, Electric=1.0)
    outdoor = await _outdoor(hass, first_entry, second_entry)
    _report(first, Electric=2.0)
    await hass.async_block_till_done()
    assert float(_state(hass, outdoor, "sensor", "energy-total")) == 1.0

    button_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{DOMAIN}-outdoor-{outdoor.entry_id}-reset-energy-total"
    )
    assert button_id is not None
    await hass.services.async_call(
        "button", "press", {"entity_id": button_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert float(_state(hass, outdoor, "sensor", "energy-total")) == 0.0


POWER_METER = "sensor.outdoor_power"
ENERGY_METER = "sensor.outdoor_energy"
EEV = SERVICE_DATA_CODE_BY_FIELD["EevPosition"]


def _meter(hass: HomeAssistant, entity_id: str, value: float, unit: str) -> None:
    device_class = "energy" if unit.endswith("Wh") else "power"
    hass.states.async_set(
        entity_id,
        str(value),
        {"unit_of_measurement": unit, "device_class": device_class},
    )


def _estimate_ids(hass: HomeAssistant, outdoor: MockConfigEntry) -> set[str]:
    return {
        registered.unique_id
        for registered in er.async_entries_for_config_entry(
            er.async_get(hass), outdoor.entry_id
        )
        if "estimated" in registered.unique_id or "unassigned" in registered.unique_id
    }


async def _three_heads(
    hass: HomeAssistant, member: MemberFactory, **options: object
) -> tuple[MockConfigEntry, Device, Device, Device]:
    """Bedroom and bathroom served, office on but idle at the quietest fan."""
    bedroom_entry, bedroom = await member("Bedroom", "on_heat")
    bathroom_entry, bathroom = await member("Bathroom", "on_heat")
    office_entry, office = await member("Office", "on_heat")
    for device in (bedroom, bathroom):
        _report(device, Operation=True, CompressorRunning=True)
    _report(office, Operation=True, CompressorRunning=False, AirFlow=1)
    _meter(hass, POWER_METER, 510.0, "W")
    outdoor = await _outdoor(
        hass,
        bedroom_entry,
        bathroom_entry,
        office_entry,
        options={CONF_POWER_SENSOR: POWER_METER, **options},
    )
    _report(bedroom, EevPosition=60.0)
    _report(bathroom, EevPosition=40.0)
    await hass.async_block_till_done()
    return outdoor, bedroom, bathroom, office


async def test_no_estimate_without_a_power_sensor(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert outdoor.runtime_data.estimate is None
    assert _estimate_ids(hass, outdoor) == set()


async def test_estimate_splits_the_meter_across_the_members(
    hass: HomeAssistant, member: MemberFactory
):
    outdoor, bedroom, bathroom, office = await _three_heads(hass, member)
    power = {
        device: float(
            _state(hass, outdoor, "sensor", f"{device.airco_id_lower}-estimated-power")
        )
        for device in (bedroom, bathroom, office)
    }
    assert power == {bedroom: 300.0, bathroom: 200.0, office: 10.0}
    assert outdoor.runtime_data.estimate.unassigned == pytest.approx(0.0)


async def test_estimate_names_carry_the_member(
    hass: HomeAssistant, member: MemberFactory
):
    outdoor, bedroom, _, _ = await _three_heads(hass, member)
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor",
        DOMAIN,
        f"{DOMAIN}-outdoor-{outdoor.entry_id}-{bedroom.airco_id_lower}-estimated-power",
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["friendly_name"] == "Outdoor unit Bedroom estimated power"


async def test_unassigned_power_is_a_diagnostic_off_by_default(
    hass: HomeAssistant, member: MemberFactory
):
    outdoor, _, _, _ = await _three_heads(hass, member)
    registered = er.async_get(hass).async_get(
        er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}-outdoor-{outdoor.entry_id}-unassigned-power"
        )
    )
    assert registered is not None
    assert registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert registered.entity_category is EntityCategory.DIAGNOSTIC


async def test_eev_is_requested_only_from_members_with_demand(
    hass: HomeAssistant, member: MemberFactory
):
    outdoor, bedroom, bathroom, office = await _three_heads(hass, member)
    assert EEV in bedroom.subscribed_service_data_codes()
    assert EEV in bathroom.subscribed_service_data_codes()
    assert EEV not in office.subscribed_service_data_codes()

    _report(bathroom, CompressorRunning=False)
    await hass.async_block_till_done()
    assert EEV not in bathroom.subscribed_service_data_codes()

    assert await hass.config_entries.async_unload(outdoor.entry_id)
    assert EEV not in bedroom.subscribed_service_data_codes()


async def test_eev_from_before_the_demand_is_not_used(
    hass: HomeAssistant, member: MemberFactory, freezer: FrozenDateTimeFactory
):
    """A position the member answered before its demand began is stale."""
    outdoor, bedroom, bathroom, _ = await _three_heads(hass, member)
    freezer.tick(timedelta(seconds=1))
    _report(bathroom, CompressorRunning=False)
    freezer.tick(timedelta(seconds=30))
    _report(bathroom, CompressorRunning=True)
    await hass.async_block_till_done()
    estimate = outdoor.runtime_data.estimate
    # No fresh EEV from the bathroom yet: the two served heads split evenly.
    assert estimate.power[bedroom.airco_id_lower] == pytest.approx(250.0)
    assert estimate.power[bathroom.airco_id_lower] == pytest.approx(250.0)


async def test_eev_answered_together_with_the_demand_is_used(
    hass: HomeAssistant, member: MemberFactory, freezer: FrozenDateTimeFactory
):
    """The answer is stamped before the listeners run, so it is slightly older."""
    outdoor, bedroom, bathroom, _ = await _three_heads(hass, member)
    _report(bathroom, CompressorRunning=False)
    freezer.tick(timedelta(seconds=60))
    assert bathroom.airco is not None
    bathroom.airco.CompressorRunning = True
    bathroom.airco.EevPosition = 15.0
    bathroom.service_data._note_read(EEV, dt_util.utcnow())
    freezer.tick(timedelta(milliseconds=5))
    bathroom.async_update_listeners()
    await hass.async_block_till_done()

    estimate = outdoor.runtime_data.estimate
    assert estimate.power[bedroom.airco_id_lower] == pytest.approx(400.0)
    assert estimate.power[bathroom.airco_id_lower] == pytest.approx(100.0)


@pytest.mark.parametrize("unload_announced", [True, False])
async def test_eev_request_follows_a_reloaded_member(
    hass: HomeAssistant, member: MemberFactory, unload_announced: bool
):
    """A reload brings a new coordinator, and the demand may still be there."""
    outdoor, bedroom, bathroom, _ = await _three_heads(hass, member)
    entry = bathroom.config_entry
    assert entry is not None
    reloaded = Device(
        hass,
        entry,
        "Bathroom",
        "127.0.0.1",
        51443,
        "device-id",
        "operator-id",
        bathroom.airco_id,
    )
    reloaded._api = bathroom._api
    assert await reloaded.update()
    reloaded.airco.Operation = True
    reloaded.airco.CompressorRunning = True

    if unload_announced:
        notify_indoor_unit_changed(hass, entry.entry_id, None)
        assert EEV not in bathroom.subscribed_service_data_codes()
    notify_indoor_unit_changed(hass, entry.entry_id, reloaded)
    await hass.async_block_till_done()
    assert EEV not in bathroom.subscribed_service_data_codes()
    assert EEV in reloaded.subscribed_service_data_codes()

    _report(reloaded, EevPosition=15.0)
    estimate = outdoor.runtime_data.estimate
    assert estimate.power[bedroom.airco_id_lower] == pytest.approx(400.0)
    assert estimate.power[bathroom.airco_id_lower] == pytest.approx(100.0)
    await reloaded.async_shutdown()


async def test_a_member_that_does_not_answer_is_unavailable(
    hass: HomeAssistant, member: MemberFactory
):
    """Its share is not known, which is not the same as drawing nothing."""
    outdoor, bedroom, bathroom, _ = await _three_heads(hass, member)
    key = f"{bathroom.airco_id_lower}-estimated-power"
    bathroom.last_update_success = False
    bathroom.async_update_listeners()
    await hass.async_block_till_done()
    assert _state(hass, outdoor, "sensor", key) == STATE_UNAVAILABLE
    assert EEV not in bathroom.subscribed_service_data_codes()
    assert outdoor.runtime_data.estimate.power[bedroom.airco_id_lower] == pytest.approx(
        500.0
    )
    energy = f"{bathroom.airco_id_lower}-estimated-energy"
    assert _state(hass, outdoor, "sensor", energy) != STATE_UNAVAILABLE

    bathroom.last_update_success = True
    _report(bathroom, EevPosition=40.0)
    await hass.async_block_till_done()
    assert float(_state(hass, outdoor, "sensor", key)) == 200.0


async def test_energy_meter_steps_are_split_by_the_shares(
    hass: HomeAssistant, member: MemberFactory
):
    _meter(hass, ENERGY_METER, 10.0, "kWh")
    outdoor, bedroom, bathroom, office = await _three_heads(
        hass, member, **{CONF_ENERGY_SENSOR: ENERGY_METER}
    )
    _meter(hass, ENERGY_METER, 10.51, "kWh")
    await hass.async_block_till_done()

    energy = outdoor.runtime_data.estimate.energy
    assert energy[bedroom.airco_id_lower] == pytest.approx(0.3)
    assert energy[bathroom.airco_id_lower] == pytest.approx(0.2)
    assert energy[office.airco_id_lower] == pytest.approx(0.01)
    assert float(
        _state(hass, outdoor, "sensor", f"{bedroom.airco_id_lower}-estimated-energy")
    ) == pytest.approx(0.3)

    # A meter reset only re-anchors.
    _meter(hass, ENERGY_METER, 0.0, "kWh")
    await hass.async_block_till_done()
    assert energy[bedroom.airco_id_lower] == pytest.approx(0.3)


async def test_energy_is_integrated_without_an_energy_meter(
    hass: HomeAssistant, member: MemberFactory, freezer: FrozenDateTimeFactory
):
    outdoor, bedroom, _, office = await _three_heads(hass, member)
    freezer.tick(timedelta(hours=1))
    _meter(hass, POWER_METER, 510.5, "W")
    await hass.async_block_till_done()

    energy = outdoor.runtime_data.estimate.energy
    assert energy[bedroom.airco_id_lower] == pytest.approx(0.3, rel=1e-3)
    assert energy[office.airco_id_lower] == pytest.approx(0.01, rel=1e-3)


async def test_a_kilowatt_meter_is_read_in_watts(
    hass: HomeAssistant, member: MemberFactory
):
    outdoor, bedroom, _, _ = await _three_heads(hass, member)
    _meter(hass, POWER_METER, 1.01, "kW")
    await hass.async_block_till_done()
    assert outdoor.runtime_data.estimate.power[bedroom.airco_id_lower] == pytest.approx(
        600.0
    )


async def test_options_flow_sets_and_clears_the_estimate(
    hass: HomeAssistant, member: MemberFactory
):
    outdoor, _, _, _ = await _three_heads(hass, member)
    assert len(_estimate_ids(hass, outdoor)) == 7

    result = await hass.config_entries.options.async_init(outdoor.entry_id)
    assert result["step_id"] == "outdoor_unit"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_FAN_POWER_MIN: 10, CONF_FAN_POWER_MAX: 30}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert outdoor.runtime_data.estimate is None
    assert _estimate_ids(hass, outdoor) == set()


@pytest.mark.parametrize(
    ("user_input", "errors"),
    [
        (
            {
                CONF_ENERGY_SENSOR: ENERGY_METER,
                CONF_FAN_POWER_MIN: 10,
                CONF_FAN_POWER_MAX: 30,
            },
            {CONF_POWER_SENSOR: "energy_needs_power"},
        ),
        (
            {
                CONF_POWER_SENSOR: POWER_METER,
                CONF_FAN_POWER_MIN: 40,
                CONF_FAN_POWER_MAX: 30,
            },
            {CONF_FAN_POWER_MAX: "fan_power_range"},
        ),
    ],
)
async def test_options_flow_rejects_what_cannot_work(
    hass: HomeAssistant, member: MemberFactory, user_input, errors
):
    first_entry, _ = await member("Bedroom", "on_heat")
    _meter(hass, POWER_METER, 100.0, "W")
    _meter(hass, ENERGY_METER, 1.0, "kWh")
    outdoor = await _outdoor(hass, first_entry)

    result = await hass.config_entries.options.async_init(outdoor.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors


async def test_options_flow_turns_the_estimate_on(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, first = await member("Bedroom", "on_heat")
    _meter(hass, POWER_METER, 100.0, "W")
    outdoor = await _outdoor(hass, first_entry)

    result = await hass.config_entries.options.async_init(outdoor.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_POWER_SENSOR: POWER_METER,
            CONF_FAN_POWER_MIN: 10,
            CONF_FAN_POWER_MAX: 30,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert outdoor.runtime_data.estimate is not None
    assert _estimate_ids(hass, outdoor) == {
        f"{DOMAIN}-outdoor-{outdoor.entry_id}-{first.airco_id_lower}-estimated-power",
        f"{DOMAIN}-outdoor-{outdoor.entry_id}-{first.airco_id_lower}-estimated-energy",
        f"{DOMAIN}-outdoor-{outdoor.entry_id}-unassigned-power",
    }


async def test_members_become_children_of_the_outdoor_unit(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    registry = dr.async_get(hass)
    (parent,) = dr.async_entries_for_config_entry(registry, outdoor.entry_id)
    assert parent.identifiers == {outdoor_unit_identifier(outdoor.entry_id)}
    for entry in (first_entry, second_entry):
        (child,) = dr.async_entries_for_config_entry(registry, entry.entry_id)
        assert child.via_device_id == parent.id


async def test_a_former_member_is_released(hass: HomeAssistant, member: MemberFactory):
    """Taking a unit off the list must not leave it under the outdoor unit."""
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "off")
    third_entry, _ = await member("Study", "off")
    outdoor = await _outdoor(hass, first_entry, second_entry, third_entry)

    hass.config_entries.async_update_entry(
        outdoor,
        data={
            **outdoor.data,
            CONF_MEMBERS: [first_entry.entry_id, second_entry.entry_id],
        },
    )
    assert await hass.config_entries.async_reload(outdoor.entry_id)
    await hass.async_block_till_done()

    registry = dr.async_get(hass)
    (released,) = dr.async_entries_for_config_entry(registry, third_entry.entry_id)
    assert released.via_device_id is None
    (kept,) = dr.async_entries_for_config_entry(registry, first_entry.entry_id)
    assert kept.via_device_id is not None


async def test_a_member_that_loads_later_is_picked_up(
    hass: HomeAssistant, member: MemberFactory
):
    """Entries are set up in no particular order, and a module may be down."""
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    first_entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    second_entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)

    outdoor = await _outdoor(hass, first_entry, second_entry)
    assert _unit(outdoor).source is None
    assert _state(hass, outdoor, "sensor", "compressor_frequency") == STATE_UNAVAILABLE

    second_entry.mock_state(hass, ConfigEntryState.LOADED)
    notify_indoor_unit_changed(hass, second_entry.entry_id, second)
    _report(second, CompressorFrequency=20.0)
    await hass.async_block_till_done()

    assert _unit(outdoor).source is second
    assert _state(hass, outdoor, "sensor", "compressor_frequency") == "20.0"


async def test_an_unloading_member_is_let_go(
    hass: HomeAssistant, member: MemberFactory
):
    """Its coordinator must not be kept polling by listeners of ours."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "off")
    outdoor = await _outdoor(hass, first_entry, second_entry)
    assert _unit(outdoor).source is first

    notify_indoor_unit_changed(hass, first_entry.entry_id, None)
    await hass.async_block_till_done()

    assert not first._listeners
    assert _unit(outdoor).source is second


async def test_unloading_the_outdoor_unit_releases_its_members(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, second = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    assert await hass.config_entries.async_unload(outdoor.entry_id)
    await hass.async_block_till_done()

    assert not first._listeners
    assert not second._listeners


async def test_a_notification_about_a_stranger_is_ignored(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "on_heat")
    _, stranger = await member("Single split", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    notify_indoor_unit_changed(hass, "some-other-entry", stranger)

    assert not stranger._listeners
    assert _unit(outdoor).source is not stranger


async def test_removing_an_outdoor_unit_touches_no_module(
    hass: HomeAssistant, member: MemberFactory
):
    """There is no account slot behind it to release."""
    first_entry, first = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    await async_remove_entry(hass, outdoor)

    first._api.delete_account_info.assert_not_called()


async def test_diagnostics_name_the_source(hass: HomeAssistant, member: MemberFactory):
    first_entry, _ = await member("Bedroom", "off")
    second_entry, _ = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, outdoor)

    members = {m["title"]: m for m in diagnostics["outdoor_unit"]["members"]}
    assert members["Bathroom"]["source"] is True
    assert members["Bedroom"]["source"] is False
    assert FREQUENCY in diagnostics["outdoor_unit"]["codes_subscribed"]
    assert diagnostics["outdoor_unit"]["source"] == "Bathroom"
    assert "CompressorFrequency" in diagnostics["outdoor_unit"]["readings"]
    assert "last_direction" in diagnostics["outdoor_unit"]


async def test_diagnostics_do_not_present_stale_verdicts_of_assigned_units(
    hass: HomeAssistant, member: MemberFactory
):
    """Members stop asking for the readings a verdict is made of."""
    first_entry, _ = await member("Bedroom", "on_heat")
    second_entry, _ = await member("Bathroom", "on_heat")
    third_entry, _ = await member("Kitchen", "on_heat")
    fingerprint = Fingerprint(4293, 10, 14, 26, 6.5)
    tracker = get_tracker(hass)
    for index, entry in enumerate((first_entry, second_entry, third_entry)):
        tracker.note(entry.entry_id, fingerprint, datetime(2026, 1, 1, 12, 0, index))

    before = await async_get_config_entry_diagnostics(hass, third_entry)
    assert before["outdoor_group"]["assigned"] is None
    assert all("verdict" in unit for unit in before["outdoor_group"]["units"])

    await _outdoor(hass, first_entry, second_entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, first_entry)
    group = diagnostics["outdoor_group"]
    assert group["assigned"] == "Outdoor unit"
    units = {unit["title"]: unit for unit in group["units"]}
    assert units["Bathroom"] == {"title": "Bathroom", "assigned": "Outdoor unit"}
    assert units["Kitchen"] == {"title": "Kitchen", "assigned": None}

    unassigned = await async_get_config_entry_diagnostics(hass, third_entry)
    units = {unit["title"]: unit for unit in unassigned["outdoor_group"]["units"]}
    assert units["Bedroom"] == {"title": "Bedroom", "assigned": "Outdoor unit"}


async def test_outdoor_unit_diagnostics_carry_every_member(
    hass: HomeAssistant, member: MemberFactory
):
    first_entry, _ = await member("Bedroom", "off")
    second_entry, _ = await member("Bathroom", "on_heat")
    outdoor = await _outdoor(hass, first_entry, second_entry)
    first_entry.mock_state(hass, ConfigEntryState.NOT_LOADED)

    diagnostics = await async_get_config_entry_diagnostics(hass, outdoor)

    assert set(diagnostics["members"]) == {first_entry.entry_id, second_entry.entry_id}
    own = await async_get_config_entry_diagnostics(hass, second_entry)
    assert diagnostics["members"][second_entry.entry_id] == own
    assert diagnostics["members"][first_entry.entry_id] == {
        "title": "Bedroom",
        "state": "not_loaded",
    }
    assert own["outdoor_unit"] == {
        "title": "Outdoor unit",
        "entry_id": outdoor.entry_id,
        "siblings": ["Bedroom"],
    }
    assert diagnostics["outdoor_unit"]["members_configured"] == 2
    first_entry.mock_state(hass, ConfigEntryState.LOADED)


async def test_member_diagnostics_are_redacted_inside_the_outdoor_unit(
    hass: HomeAssistant, member: MemberFactory
):
    entry, _ = await member("Bedroom", "on_heat")
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "operator_id": "secret-operator"}
    )
    outdoor = await _outdoor(hass, entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, outdoor)

    assert "secret-operator" not in str(diagnostics)


async def test_unassigned_unit_diagnostics_have_no_outdoor_unit(
    hass: HomeAssistant, member: MemberFactory
):
    entry, _ = await member("Bedroom", "on_heat")

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["outdoor_unit"] is None


async def test_a_member_traces_the_outdoor_readings_of_the_source(
    hass: HomeAssistant, member: MemberFactory
):
    """Members do not ask for these themselves; the research data stays."""
    off_entry, off = await member("Bedroom", "off")
    on_entry, on = await member("Bathroom", "on_heat")
    await _outdoor(hass, off_entry, on_entry)
    _report(on, CompressorFrequency=32.7)

    off._record_trace(off.airco, "frame", "poll")

    sample = off.defrost_trace._pre[-1]  # pylint: disable=protected-access
    assert sample["CompressorFrequency"] == 32.7


# -- config flow ---------------------------------------------------------


def _module_entry(hass: HomeAssistant, title: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={CONF_AIRCO_ID: title},
        version=WfRacConfigFlow.VERSION,
        minor_version=WfRacConfigFlow.MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def bypass_entry_setup():
    """The flow is under test here, not the setup that follows it."""
    with patch(
        "custom_components.mitsubishi_wf_rac.async_setup_entry", return_value=True
    ):
        yield


async def test_a_first_setup_gets_the_plain_form(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_an_indoor_unit_brings_the_choice(hass: HomeAssistant):
    _module_entry(hass, "Bedroom")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["airco", "outdoor_unit"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "airco"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "airco"


async def test_outdoor_unit_flow_creates_an_entry(
    hass: HomeAssistant, bypass_entry_setup
):
    bedroom = _module_entry(hass, "Bedroom")
    bathroom = _module_entry(hass, "Bathroom")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "outdoor_unit"}
    )
    assert result["step_id"] == "outdoor_unit"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"name": "Roof", CONF_MEMBERS: [bedroom.entry_id, bathroom.entry_id]},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Roof"
    assert result["data"] == {
        CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
        CONF_MEMBERS: [bedroom.entry_id, bathroom.entry_id],
    }
    # Its options are the meter for the per-member estimate (#509).
    assert WfRacConfigFlow.async_supports_options_flow(result["result"])


async def test_outdoor_unit_name_is_suggested_in_the_users_language(
    hass: HomeAssistant,
):
    """The suggestion ends up in the device name and its entity ids."""
    _module_entry(hass, "Bedroom")
    hass.config.language = "de"

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "outdoor_unit"}
    )

    name = next(key for key in result["data_schema"].schema if key == "name")
    assert name.description == {"suggested_value": "Außengerät"}
    assert name.default() == "Außengerät"


async def test_a_single_split_can_have_an_outdoor_unit(
    hass: HomeAssistant, bypass_entry_setup
):
    """One indoor unit, nothing shared: the readings just get their own device."""
    bedroom = _module_entry(hass, "Bedroom")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "outdoor_unit"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Balcony", CONF_MEMBERS: [bedroom.entry_id]}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MEMBERS] == [bedroom.entry_id]


async def test_outdoor_unit_flow_wants_a_member(hass: HomeAssistant):
    _module_entry(hass, "Bedroom")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "outdoor_unit"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Roof", CONF_MEMBERS: []}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_MEMBERS: "too_few_members"}


async def test_members_of_another_outdoor_unit_are_not_offered(
    hass: HomeAssistant, bypass_entry_setup
):
    bedroom = _module_entry(hass, "Bedroom")
    bathroom = _module_entry(hass, "Bathroom")
    MockConfigEntry(
        domain=DOMAIN,
        title="Roof",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
            CONF_MEMBERS: [bedroom.entry_id, bathroom.entry_id],
        },
    ).add_to_hass(hass)

    # No indoor unit left to add an outdoor unit for, so no menu either.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_reconfigure_changes_the_members(hass: HomeAssistant, bypass_entry_setup):
    bedroom = _module_entry(hass, "Bedroom")
    bathroom = _module_entry(hass, "Bathroom")
    living = _module_entry(hass, "Living room")
    outdoor = MockConfigEntry(
        domain=DOMAIN,
        title="Roof",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
            CONF_MEMBERS: [bedroom.entry_id, bathroom.entry_id],
        },
        version=WfRacConfigFlow.VERSION,
        minor_version=WfRacConfigFlow.MINOR_VERSION,
    )
    outdoor.add_to_hass(hass)

    result = await outdoor.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_outdoor_unit"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MEMBERS: [bathroom.entry_id, living.entry_id]}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert outdoor.data[CONF_MEMBERS] == [bathroom.entry_id, living.entry_id]
