"""Offering an outdoor unit for indoor units the tracker finds to be grouped."""

from datetime import datetime, timedelta

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mitsubishi_wf_rac.config_flow import WfRacConfigFlow
from custom_components.mitsubishi_wf_rac.const import (
    CONF_ENTRY_TYPE,
    CONF_MEMBERS,
    DOMAIN,
    ENTRY_TYPE_OUTDOOR_UNIT,
)
from custom_components.mitsubishi_wf_rac.outdoor_discovery import (
    async_check_groups,
    new_unique_id,
)
from custom_components.mitsubishi_wf_rac.outdoor_group import Fingerprint, get_tracker
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component

T0 = datetime(2026, 1, 1, 12, 0, 0)


def _indoor(hass: HomeAssistant, title: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={},
        version=WfRacConfigFlow.VERSION,
        minor_version=WfRacConfigFlow.MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


def _fp(freq: int, temp: float = 6.5) -> Fingerprint:
    return Fingerprint(freq, 50, 14, 26, temp)


def _compare(hass: HomeAssistant, first: str, second: str, *, same: bool) -> None:
    """Feed the tracker until it calls the pair the same, or different."""
    tracker = get_tracker(hass)
    for step in range(25 if not same else 15):
        at = T0 + step * timedelta(minutes=1)
        tracker.note(first, _fp(4000 + step // 3), at)
        other = _fp(4000 + step // 3) if same else _fp(3000 + step, 7.0)
        tracker.note(second, other, at + timedelta(seconds=10))


def _offers(hass: HomeAssistant) -> list[dict]:
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_a_group_is_offered_once(hass: HomeAssistant):
    first, second, third = (_indoor(hass, name) for name in ("A", "B", "C"))
    _compare(hass, first.entry_id, second.entry_id, same=True)
    _compare(hass, second.entry_id, third.entry_id, same=True)

    async_check_groups(hass)
    async_check_groups(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    (offer,) = _offers(hass)
    members = [first.entry_id, second.entry_id, third.entry_id]
    assert offer["context"]["unique_id"] == new_unique_id(members)
    assert offer["context"]["source"] == config_entries.SOURCE_INTEGRATION_DISCOVERY

    form = await hass.config_entries.flow.async_configure(offer["flow_id"])
    assert form["step_id"] == "discovery_outdoor_unit"
    assert form["description_placeholders"] == {"members": "A, B, C"}
    result = await hass.config_entries.flow.async_configure(
        offer["flow_id"], {"name": "Garden"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Garden"
    assert result["data"] == {
        CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
        CONF_MEMBERS: sorted(members),
    }


async def test_a_change_of_verdict_triggers_the_check(hass: HomeAssistant):
    assert await async_setup_component(hass, DOMAIN, {})
    first, second = _indoor(hass, "A"), _indoor(hass, "B")

    _compare(hass, first.entry_id, second.entry_id, same=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(_offers(hass)) == 1


async def test_units_under_an_outdoor_unit_are_not_offered(hass: HomeAssistant):
    first, second = _indoor(hass, "A"), _indoor(hass, "B")
    MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
            CONF_MEMBERS: [first.entry_id, second.entry_id],
        },
    ).add_to_hass(hass)
    _compare(hass, first.entry_id, second.entry_id, same=True)

    async_check_groups(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _offers(hass) == []


async def test_a_late_joiner_is_offered_to_the_existing_outdoor_unit(
    hass: HomeAssistant,
):
    first, second, late = (_indoor(hass, name) for name in ("A", "B", "Late"))
    outdoor = MockConfigEntry(
        domain=DOMAIN,
        title="Garden",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
            CONF_MEMBERS: [first.entry_id, second.entry_id],
        },
        version=WfRacConfigFlow.VERSION,
        minor_version=WfRacConfigFlow.MINOR_VERSION,
    )
    outdoor.add_to_hass(hass)
    assert await hass.config_entries.async_setup(outdoor.entry_id)
    _compare(hass, first.entry_id, late.entry_id, same=True)

    async_check_groups(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    (offer,) = _offers(hass)
    form = await hass.config_entries.flow.async_configure(offer["flow_id"])
    assert form["step_id"] == "discovery_outdoor_join"
    assert form["description_placeholders"] == {
        "outdoor_unit": "Garden",
        "members": "Late",
    }
    result = await hass.config_entries.flow.async_configure(offer["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.ABORT
    assert outdoor.data[CONF_MEMBERS] == [
        first.entry_id,
        second.entry_id,
        late.entry_id,
    ]


async def test_units_that_differ_or_are_unsure_are_not_offered(hass: HomeAssistant):
    first, second, third = (_indoor(hass, name) for name in ("A", "B", "C"))
    _compare(hass, first.entry_id, second.entry_id, same=False)
    get_tracker(hass).note(second.entry_id, _fp(4000), T0)
    get_tracker(hass).note(third.entry_id, _fp(4000), T0)

    async_check_groups(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _offers(hass) == []


async def test_a_group_with_a_contradiction_is_not_offered(hass: HomeAssistant):
    first, second, third = (_indoor(hass, name) for name in ("A", "B", "C"))
    _compare(hass, first.entry_id, second.entry_id, same=True)
    _compare(hass, second.entry_id, third.entry_id, same=True)
    _compare(hass, first.entry_id, third.entry_id, same=False)

    async_check_groups(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _offers(hass) == []


async def test_an_ignored_offer_stays_ignored(hass: HomeAssistant):
    first, second = _indoor(hass, "A"), _indoor(hass, "B")
    unique_id = new_unique_id([first.entry_id, second.entry_id])
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_IGNORE},
        data={"unique_id": unique_id, "title": "Outdoor unit"},
    )
    _compare(hass, first.entry_id, second.entry_id, same=True)

    async_check_groups(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _offers(hass) == []
