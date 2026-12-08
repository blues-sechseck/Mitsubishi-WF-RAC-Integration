"""Exercise the heating trend with irregular and on-change sensor updates."""

import pytest

from custom_components.mitsubishi_wf_rac.predictive_heating import PredictiveHeating


def test_cold_room_and_insufficient_history_have_no_correction():
    controller = PredictiveHeating(1.5)
    controller.update(0, "room", 17.0, 21.5, heating=True)
    controller.update(120, "room", 17.5, 21.5, heating=True)
    assert controller.rate is None
    controller.update(370, "room", 18.5, 21.5, heating=True)
    assert controller.rate > 0
    assert controller.offset == 0


def test_prediction_is_capped_and_decays_without_new_readings():
    controller = PredictiveHeating(0.75)
    controller.update(0, "room", 19.5, 21.5, heating=True)
    controller.update(380, "room", 21.0, 21.5, heating=True)
    assert controller.rate == pytest.approx(1.5 * 60 / 380)
    assert controller.offset == 0.75
    controller.update(440, "room", 21.0, 21.5, heating=False)
    assert controller.offset == 0.75
    values = []
    for time in range(500, 1501, 60):
        controller.update(time, "room", 21.0, 21.5, heating=False)
        values.append(controller.offset)
    assert values == sorted(values, reverse=True)
    assert 0.5 in values
    assert 0.25 in values
    assert values[-1] == 0
    assert controller.rate == 0


def test_slow_maintenance_and_heat_during_idle_do_not_build_an_offset():
    controller = PredictiveHeating(1.5)
    controller.update(0, "room", 20.5, 21.5, heating=True)
    controller.update(720, "room", 20.75, 21.5, heating=True)
    assert controller.offset == 0
    controller.update(1020, "room", 21.5, 21.5, heating=False)
    assert controller.rate > 0.025
    assert controller.offset == 0


def test_quarter_degree_hysteresis_avoids_repeated_switching_near_zero():
    controller = PredictiveHeating(1.5)
    controller.update(0, "room", 20.0, 20.0, heating=True)
    controller.update(360, "room", 20.24, 20.0, heating=True)
    assert controller.offset == 0
    controller.update(380, "room", 20.30, 20.0, heating=True)
    assert controller.offset == 0.25
    controller.update(450, "room", 20.30, 20.0, heating=True)
    assert controller.offset == 0.25
    controller.update(550, "room", 20.30, 20.0, heating=True)
    assert controller.offset == 0


@pytest.mark.parametrize(("source", "target"), [("fallback", 21.5), ("room", 23.0)])
def test_switching_source_or_target_discards_the_old_trend(source, target):
    controller = PredictiveHeating(1.5)
    controller.update(0, "room", 19.5, 21.5, heating=True)
    controller.update(380, "room", 21.0, 21.5, heating=True)
    assert controller.offset > 0
    controller.update(381, source, 21.0, target, heating=True)
    assert controller.offset == 0
    assert controller.rate is None


def test_a_spike_does_not_start_compensation():
    controller = PredictiveHeating(1.5)
    controller.update(0, "room", 20.0, 21.5, heating=True)
    controller.update(330, "room", 20.1, 21.5, heating=True)
    controller.update(331, "room", 23.0, 21.5, heating=True)
    assert controller.rate is None
    assert controller.offset == 0
    controller.update(390, "room", 20.2, 21.5, heating=True)
    assert controller.rate == pytest.approx(0.2 * 60 / 390)
    assert controller.offset == 0


def test_defrost_unwinds_compensation_and_discards_the_pre_defrost_trend():
    controller = PredictiveHeating(0.75)
    controller.update(0, "room", 19.5, 21.5, heating=True)
    controller.update(380, "room", 21.0, 21.5, heating=True)
    controller.update(440, "room", 21.0, 21.5, heating=False, defrosting=True)
    assert controller.offset == 0.75
    assert controller.rate is None
    controller.update(560, "room", 20.8, 21.5, heating=False, defrosting=True)
    assert controller.offset == 0.5
    controller.update(620, "room", 21.0, 21.5, heating=True)
    assert controller.offset == 0.25
    assert controller.rate is None
    controller.update(920, "room", 21.75, 21.5, heating=True)
    assert controller.offset == 0.75
