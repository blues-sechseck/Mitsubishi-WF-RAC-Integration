"""The split of an outdoor unit's metered power across its members (#509)."""

import pytest

from custom_components.mitsubishi_wf_rac.power_estimate import Head, fan_power, split

LOW, HIGH = 10.0, 30.0


@pytest.mark.parametrize(
    ("air_flow", "watts"),
    [(1, 10.0), (2, 10.0 + 20.0 / 3), (3, 10.0 + 40.0 / 3), (4, 30.0)],
)
def test_fan_stages_are_linear_between_lowest_and_highest(air_flow, watts):
    assert fan_power(air_flow, LOW, HIGH) == pytest.approx(watts)


@pytest.mark.parametrize("air_flow", [0, None, 9])
def test_auto_and_unknown_fan_is_the_middle(air_flow):
    assert fan_power(air_flow, LOW, HIGH) == 20.0


def test_a_member_that_is_off_gets_nothing():
    shares = split(500.0, {"off": Head(on=False, demand=False)}, LOW, HIGH)
    assert shares == {"off": 0.0}


def test_demanding_members_split_the_rest_by_eev():
    shares = split(
        510.0,
        {
            "bedroom": Head(on=True, demand=True, eev=60.0),
            "bathroom": Head(on=True, demand=True, eev=40.0),
            "office": Head(on=True, demand=False, air_flow=1),
            "kitchen": Head(on=False, demand=False),
        },
        LOW,
        HIGH,
    )
    assert shares == pytest.approx(
        {"bedroom": 300.0, "bathroom": 200.0, "office": 10.0, "kitchen": 0.0}
    )
    assert sum(shares.values()) == pytest.approx(510.0)


def test_equal_shares_while_a_demanding_member_has_no_eev():
    shares = split(
        400.0,
        {
            "bedroom": Head(on=True, demand=True, eev=70.0),
            "bathroom": Head(on=True, demand=True, eev=None),
        },
        LOW,
        HIGH,
    )
    assert shares == pytest.approx({"bedroom": 200.0, "bathroom": 200.0})


def test_equal_shares_while_the_eev_positions_add_up_to_zero():
    """Compressor start: the valves are still closed."""
    shares = split(
        400.0,
        {
            "bedroom": Head(on=True, demand=True, eev=0.0),
            "bathroom": Head(on=True, demand=True, eev=0.0),
        },
        LOW,
        HIGH,
    )
    assert shares == pytest.approx({"bedroom": 200.0, "bathroom": 200.0})


def test_without_demand_only_the_fans_are_given_and_the_rest_stays_unassigned():
    shares = split(
        300.0,
        {
            "bedroom": Head(on=True, demand=False, air_flow=4),
            "bathroom": Head(on=True, demand=False, air_flow=1),
        },
        LOW,
        HIGH,
    )
    assert shares == pytest.approx({"bedroom": 30.0, "bathroom": 10.0})


def test_fans_are_scaled_down_to_a_meter_that_reads_less():
    shares = split(
        20.0,
        {
            "bedroom": Head(on=True, demand=False, air_flow=4),
            "bathroom": Head(on=True, demand=False, air_flow=1),
        },
        LOW,
        HIGH,
    )
    assert shares == pytest.approx({"bedroom": 15.0, "bathroom": 5.0})


def test_demand_gets_nothing_once_the_fans_take_the_whole_meter():
    shares = split(
        25.0,
        {
            "bedroom": Head(on=True, demand=True, eev=50.0),
            "bathroom": Head(on=True, demand=False, air_flow=4),
        },
        LOW,
        HIGH,
    )
    assert shares == pytest.approx({"bedroom": 0.0, "bathroom": 25.0})


def test_a_negative_meter_counts_as_zero():
    shares = split(-5.0, {"bedroom": Head(on=True, demand=True, eev=50.0)}, LOW, HIGH)
    assert shares == {"bedroom": 0.0}
