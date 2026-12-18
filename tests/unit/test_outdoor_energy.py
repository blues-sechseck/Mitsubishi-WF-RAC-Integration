"""Unit tests for the outdoor unit's energy total.

OutdoorUnitEnergyTotalSensor does the same upward-step accumulation as
EnergyTotalSensor (see test_energy_total.py), but over the members of a
multi-split. Each member's Aircon.Electric reports the whole outdoor unit, yet
only counts while that member runs and drops to 0 when it is switched on. So
the total follows one running member at a time - the counting member - hands
over when it stops, and never adds the steps of two running members. Only
_update_state()/async_set_total() are exercised, on instances built without
HA's entity machinery.
"""

from types import SimpleNamespace

import pytest

from custom_components.mitsubishi_wf_rac.sensor import (
    OutdoorEnergyTotalExtraStoredData,
    OutdoorUnitEnergyTotalSensor,
)


class _FakeMember:
    """Stands in for a member Device: running state and a per-run counter."""

    def __init__(self, airco_id_lower: str) -> None:
        self.airco_id_lower = airco_id_lower
        self.last_update_success = True
        self.airco = SimpleNamespace(Operation=False, Electric=None)

    def set(self, *, running: bool | None = None, electric: float | None = None):
        if running is not None:
            self.airco.Operation = running
        self.airco.Electric = electric


class _FakeUnit:
    """Stands in for OutdoorUnit: its loaded members, in picked order."""

    def __init__(self, *members: _FakeMember) -> None:
        self.members = list(members)

    def loaded_members(self) -> list[_FakeMember]:
        return list(self.members)


@pytest.fixture
def first() -> _FakeMember:
    return _FakeMember("airco-0")


@pytest.fixture
def second() -> _FakeMember:
    return _FakeMember("airco-1")


@pytest.fixture
def total(first: _FakeMember, second: _FakeMember) -> OutdoorUnitEnergyTotalSensor:
    """A total sensor with no reading seen yet, over two members."""
    entity = object.__new__(OutdoorUnitEnergyTotalSensor)
    entity._unit = _FakeUnit(first, second)
    entity._total = 0.0
    entity._last_raw = None
    entity._counting = None
    entity._attr_native_value = 0.0
    entity.async_write_ha_state = lambda: None
    return entity


def _poll(entity: OutdoorUnitEnergyTotalSensor) -> float:
    entity._update_state()
    return entity._attr_native_value


def _feed(entity: OutdoorUnitEnergyTotalSensor, member: _FakeMember, values) -> float:
    """Feed one running member's counter through a poll per value."""
    for value in values:
        member.set(running=True, electric=value)
        _poll(entity)
    return entity._attr_native_value


def test_sums_upward_steps(total, first) -> None:
    assert _feed(total, first, [0.0, 0.25, 0.5, 0.75]) == 0.75


def test_first_reading_only_anchors(total, first) -> None:
    """A brand-new total starts at 0, not at the running cycle's reading."""
    assert _feed(total, first, [8.0, 8.25]) == 0.25


def test_power_on_drop_is_not_counted(total, first) -> None:
    """A drop means the member was switched on again; what came before is
    already counted."""
    assert _feed(total, first, [0.0, 0.25, 0.5, 0.0, 0.25]) == 0.75


def test_none_readings_do_not_break_the_delta(total, first) -> None:
    assert _feed(total, first, [0.0, 0.25, None, None, 0.5]) == 0.5


def test_two_running_members_are_not_both_counted(total, first, second) -> None:
    """Both counters report the whole outdoor unit: only one of them counts."""
    first.set(running=True, electric=1.0)
    second.set(running=True, electric=3.0)
    _poll(total)
    for step in (0.25, 0.5, 0.75):
        first.set(electric=1.0 + step)
        second.set(electric=3.0 + step)
        _poll(total)
    assert total._attr_native_value == 0.75
    assert total._counting == "airco-0"


def test_the_counting_member_is_kept_while_it_runs(total, first, second) -> None:
    """A member earlier in the list starting up does not take over."""
    second.set(running=True, electric=0.0)
    _poll(total)
    first.set(running=True, electric=5.0)
    second.set(electric=0.25)
    assert _poll(total) == 0.25
    assert total._counting == "airco-1"


def test_hand_over_when_the_counting_member_stops(total, first, second) -> None:
    """The member that stops still has its last step added; the next running
    member takes over from its current reading, however high."""
    first.set(running=True, electric=0.0)
    second.set(running=True, electric=7.0)
    _poll(total)
    first.set(electric=0.5)
    second.set(electric=7.5)
    assert _poll(total) == 0.5
    # First is switched off after one more step; its counter stands at 0.75.
    first.set(running=False, electric=0.75)
    second.set(electric=7.75)
    assert _poll(total) == 0.75
    assert total._counting == "airco-1"
    # From here on second's steps count.
    second.set(electric=8.25)
    assert _poll(total) == 1.25


def test_nothing_counts_while_no_member_runs(total, first, second) -> None:
    assert _feed(total, first, [0.0, 0.5]) == 0.5
    first.set(running=False, electric=0.5)
    second.set(running=False, electric=2.0)
    assert _poll(total) == 0.5
    # The same member is switched on again: its counter starts over at 0.
    assert _feed(total, first, [0.0, 0.25]) == 0.75


def test_a_counting_member_that_drops_out_hands_over(total, first, second) -> None:
    first.set(running=True, electric=0.0)
    second.set(running=True, electric=4.0)
    _poll(total)
    first.last_update_success = False
    second.set(electric=4.5)
    assert _poll(total) == 0.0
    assert total._counting == "airco-1"
    # Back again: the second member keeps counting, nothing is added twice.
    first.last_update_success = True
    first.set(electric=0.5)
    second.set(electric=5.0)
    assert _poll(total) == 0.5


async def test_set_total_reanchors(total, first) -> None:
    _feed(total, first, [0.0, 0.25, 0.5])
    await total.async_set_total(0.0)
    assert total._attr_native_value == 0.0
    assert _feed(total, first, [0.5, 0.75]) == 0.25


async def test_set_total_carries_over_a_previous_meter(total, first) -> None:
    _feed(total, first, [0.0, 0.25])
    await total.async_set_total(412.5)
    assert _feed(total, first, [0.25, 0.5]) == 412.75


async def test_set_total_before_any_member_ran(total, first) -> None:
    await total.async_set_total(10.0)
    assert _feed(total, first, [2.0, 2.5]) == 10.5


def test_stored_data_round_trip() -> None:
    stored = OutdoorEnergyTotalExtraStoredData(12.5, "kWh", 0.75, "airco-0")
    assert OutdoorEnergyTotalExtraStoredData.from_dict(stored.as_dict()) == stored


def test_stored_data_without_counting_member_or_raw() -> None:
    """A state stored without last_raw/counting restores with both unset."""
    restored = OutdoorEnergyTotalExtraStoredData.from_dict(
        {"native_value": 3.0, "native_unit_of_measurement": "kWh"}
    )
    assert restored is not None
    assert restored.last_raw is None
    assert restored.counting is None
