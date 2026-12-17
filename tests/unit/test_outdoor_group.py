"""Tests for the passive outdoor-unit grouping."""

from datetime import datetime, timedelta

from custom_components.mitsubishi_wf_rac.outdoor_group import (
    MATCH_WINDOW,
    Fingerprint,
    OutdoorGroupTracker,
    fingerprint_of,
)

T0 = datetime(2026, 1, 1, 12, 0, 0)


def _fp(freq: int, current: int = 50, gas: int = 14, coil: int = 26, temp=6.5):
    return Fingerprint(freq, current, gas, coil, temp)


def _round(tracker, step, a, b, gap=timedelta(seconds=10)):
    at = T0 + step * timedelta(minutes=1)
    tracker.note("a", a, at)
    tracker.note("b", b, at + gap)


def test_same_outdoor_unit_with_changing_values_is_same():
    tracker = OutdoorGroupTracker()
    for step in range(15):
        fp = _fp(4000 + step // 3, current=40 + step // 3)
        _round(tracker, step, fp, fp)
    stats = tracker.summary("a")["b"]
    assert stats.verdict == "same"
    assert len(stats.frequencies) == 5
    assert tracker.summary("b")["a"] is stats


def test_standing_units_are_not_compared():
    tracker = OutdoorGroupTracker()
    for step in range(30):
        _round(tracker, step, _fp(0), _fp(0))
    assert tracker.summary("a") == {}


def test_different_outdoor_units_are_different():
    tracker = OutdoorGroupTracker()
    for step in range(15):
        _round(tracker, step, _fp(4000 + step), _fp(3000 + step, temp=7.0))
    stats = tracker.summary("a")["b"]
    assert stats.matches == 0
    assert stats.verdict == "different"


def test_old_fingerprint_is_not_compared():
    tracker = OutdoorGroupTracker()
    tracker.note("a", _fp(4000), T0)
    tracker.note("b", _fp(4000), T0 + MATCH_WINDOW + timedelta(seconds=1))
    assert tracker.summary("a") == {}


def test_missing_raw_values_are_ignored():
    tracker = OutdoorGroupTracker()
    assert fingerprint_of(None, 1, 2, 3, 6.5) is None
    assert fingerprint_of(1, 1, 2, None, 6.5) is None
    tracker.note("a", fingerprint_of(4000, 1, 2, None, 6.5), T0)
    tracker.note("b", _fp(4000), T0)
    assert tracker.summary("b") == {}


def test_few_matches_stay_unknown_and_remove_forgets_unit():
    tracker = OutdoorGroupTracker()
    _round(tracker, 0, _fp(4000), _fp(4000))
    assert tracker.summary("a")["b"].verdict == "unknown"
    tracker.remove("b")
    assert tracker.summary("a") == {}


def test_listeners_hear_of_a_changed_verdict_only():
    tracker = OutdoorGroupTracker()
    heard: list[int] = []
    remove = tracker.add_listener(lambda: heard.append(1))
    for step in range(15):
        fp = _fp(4000 + step // 3)
        _round(tracker, step, fp, fp)
    # unknown -> same, once; the rounds after it change nothing.
    assert len(heard) == 1
    assert tracker.pairs("same") == [frozenset(("a", "b"))]
    remove()
    _round(tracker, 20, _fp(1), _fp(2))
    assert len(heard) == 1
