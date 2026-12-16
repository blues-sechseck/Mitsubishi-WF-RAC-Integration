"""Offer an outdoor unit for indoor units that look like they share one.

The tracker in outdoor_group.py compares what the indoor units report anyway.
Where it is sure several of them hang on one outdoor unit, and none of them is
set up under one yet, the user is offered the grouping as a discovered
integration to confirm. A unit that matches a member of an existing outdoor
unit is offered as an addition to it. A unit with no partner is never offered:
a single-split cannot be told apart from an indoor unit nobody grouped.
"""

from __future__ import annotations

from typing import Any, Final

from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import discovery_flow
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN
from .outdoor import is_outdoor_unit_entry, owner_entry
from .outdoor_group import VERDICT_DIFFERENT, VERDICT_SAME, get_tracker

DISCOVERY_KIND: Final = "kind"
DISCOVERY_NEW: Final = "new"
DISCOVERY_JOIN: Final = "join"
DISCOVERY_MEMBERS: Final = "members"
DISCOVERY_OUTDOOR_UNIT: Final = "outdoor_unit"

_OFFERED_KEY: Final = f"{DOMAIN}_outdoor_offered"


def new_unique_id(members: list[str]) -> str:
    """Flow id of the offer to group these indoor units, the same every time."""
    return f"outdoor-group-{'-'.join(sorted(members))}"


def join_unique_id(outdoor_unit_id: str, members: list[str]) -> str:
    """Flow id of the offer to add these indoor units to an outdoor unit."""
    return f"outdoor-join-{outdoor_unit_id}-{'-'.join(sorted(members))}"


def _groups(hass: HomeAssistant) -> list[set[str]]:
    """Indoor units joined by a "same" verdict, transitively.

    A group in which two units were found to differ is contradictory and is
    left alone rather than guessed at.
    """
    indoor = {
        entry.entry_id
        for entry in hass.config_entries.async_entries(DOMAIN)
        if not is_outdoor_unit_entry(entry)
    }
    tracker = get_tracker(hass)
    groups: list[set[str]] = []
    for pair in tracker.pairs(VERDICT_SAME):
        if not pair <= indoor:
            continue
        merged = set(pair)
        for group in [group for group in groups if group & merged]:
            groups.remove(group)
            merged |= group
        groups.append(merged)
    different = [pair for pair in tracker.pairs(VERDICT_DIFFERENT) if pair <= indoor]
    return [group for group in groups if not any(pair <= group for pair in different)]


@callback
def async_check_groups(hass: HomeAssistant) -> None:
    """Start a discovery flow for every group not offered yet."""
    offered: set[str] = hass.data.setdefault(_OFFERED_KEY, set())
    for group in _groups(hass):
        owners = {
            owner.entry_id for member in group if (owner := owner_entry(hass, member))
        }
        free = sorted(member for member in group if owner_entry(hass, member) is None)
        data: dict[str, Any]
        if not free or len(owners) > 1:
            continue
        if owners:
            (owner_id,) = owners
            unique_id = join_unique_id(owner_id, free)
            data = {
                DISCOVERY_KIND: DISCOVERY_JOIN,
                DISCOVERY_OUTDOOR_UNIT: owner_id,
                DISCOVERY_MEMBERS: free,
            }
        else:
            unique_id = new_unique_id(free)
            data = {DISCOVERY_KIND: DISCOVERY_NEW, DISCOVERY_MEMBERS: free}
        if unique_id in offered:
            continue
        offered.add(unique_id)
        discovery_flow.async_create_flow(
            hass, DOMAIN, {"source": SOURCE_INTEGRATION_DISCOVERY}, data
        )


@callback
def async_setup_outdoor_discovery(hass: HomeAssistant) -> None:
    """Check when the tracker's verdicts change, and once after startup."""

    @callback
    def _check(*_: Any) -> None:
        async_check_groups(hass)

    get_tracker(hass).add_listener(_check)
    async_at_started(hass, _check)
