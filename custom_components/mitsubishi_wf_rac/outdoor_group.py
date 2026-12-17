"""Passive detection of which indoor units share one outdoor unit.

On a multi-split every indoor unit reports the outdoor unit's compressor
frequency, current, coil and hot-gas readings and the outdoor temperature in
its operation data, and those values are identical across the indoor units of
one outdoor unit. Comparing what the config entries report therefore shows
which of them belong together, without asking the units anything extra.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Final, NamedTuple

from pywfrac import (
    SERVICE_DATA_COMPRESSOR_FREQ,
    SERVICE_DATA_HOT_GAS_TEMP,
    SERVICE_DATA_OPERATING_CURRENT,
    SERVICE_DATA_OUTDOOR_COIL_RAW,
)

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The operation-data codes a fingerprint is made of.
OUTDOOR_UNIT_CODES: Final = frozenset(
    {
        SERVICE_DATA_COMPRESSOR_FREQ,
        SERVICE_DATA_OPERATING_CURRENT,
        SERVICE_DATA_HOT_GAS_TEMP,
        SERVICE_DATA_OUTDOOR_COIL_RAW,
    }
)

# Two readings only count as one comparison when they were taken this close
# together; the indoor units are asked at different moments, so older values
# say nothing about the same state of the outdoor unit.
MATCH_WINDOW: Final = timedelta(seconds=90)

# Enough agreeing comparisons, spread over several distinct compressor values,
# before two units are called the same outdoor unit. Agreement on one value
# can be chance.
SAME_MIN_MATCHES: Final = 10
SAME_MIN_DISTINCT_FREQUENCIES: Final = 3
# Well below 1.0: the requests are offset in time, so a changing compressor is
# often read at different values even on one outdoor unit.
SAME_MIN_RATE: Final = 0.6

# Units on different outdoor units rarely agree on all five values while the
# compressor runs, so a long run of mismatches is conclusive.
DIFFERENT_MIN_COMPARISONS: Final = 20
DIFFERENT_MAX_RATE: Final = 0.1

VERDICT_SAME: Final = "same"
VERDICT_DIFFERENT: Final = "different"
VERDICT_UNKNOWN: Final = "unknown"


class Fingerprint(NamedTuple):
    """The outdoor-unit readings one indoor unit reported at one moment."""

    compressor_frequency_raw: int
    operating_current_raw: int
    hot_gas_temp_raw: int
    outdoor_coil_raw: int
    outdoor_temp: float | None


@dataclass
class PairStats:
    """What comparing two units has shown so far."""

    matches: int = 0
    mismatches: int = 0
    frequencies: set[int] = field(default_factory=set)

    @property
    def comparisons(self) -> int:
        """Return how many comparisons were counted."""
        return self.matches + self.mismatches

    @property
    def verdict(self) -> str:
        """Return whether the two units look like one outdoor unit."""
        total = self.comparisons
        if total == 0:
            return VERDICT_UNKNOWN
        rate = self.matches / total
        if (
            self.matches >= SAME_MIN_MATCHES
            and len(self.frequencies) >= SAME_MIN_DISTINCT_FREQUENCIES
            and rate >= SAME_MIN_RATE
        ):
            return VERDICT_SAME
        if total >= DIFFERENT_MIN_COMPARISONS and rate < DIFFERENT_MAX_RATE:
            return VERDICT_DIFFERENT
        return VERDICT_UNKNOWN


def fingerprint_of(
    compressor_frequency_raw: int | None,
    operating_current_raw: int | None,
    hot_gas_temp_raw: int | None,
    outdoor_coil_raw: int | None,
    outdoor_temp: float | None,
) -> Fingerprint | None:
    """Return the fingerprint, or None while a raw value is missing."""
    if (
        compressor_frequency_raw is None
        or operating_current_raw is None
        or hot_gas_temp_raw is None
        or outdoor_coil_raw is None
    ):
        return None
    return Fingerprint(
        compressor_frequency_raw,
        operating_current_raw,
        hot_gas_temp_raw,
        outdoor_coil_raw,
        outdoor_temp,
    )


class OutdoorGroupTracker:
    """Compare the outdoor-unit readings of several indoor units. Memory only."""

    def __init__(self) -> None:
        """Start without any readings."""
        self._latest: dict[str, tuple[Fingerprint, datetime]] = {}
        self._pairs: dict[frozenset[str], PairStats] = {}
        self._listeners: list[Callable[[], None]] = []

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call listener whenever a pair's verdict changes; returns the remover."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def note(self, unit_id: str, fingerprint: Fingerprint | None, at: datetime) -> None:
        """Record a unit's readings and compare them with the other units'."""
        if fingerprint is None or None in fingerprint[:4]:
            return
        self._latest[unit_id] = (fingerprint, at)
        changed = False
        for other_id, (other, other_at) in self._latest.items():
            if other_id == unit_id or abs(at - other_at) > MATCH_WINDOW:
                continue
            # Two idle outdoor units both read zeros and would agree by chance.
            if not (
                fingerprint.compressor_frequency_raw > 0
                or other.compressor_frequency_raw > 0
            ):
                continue
            stats = self._pairs.setdefault(frozenset((unit_id, other_id)), PairStats())
            before = stats.verdict
            if fingerprint == other:
                stats.matches += 1
                stats.frequencies.add(fingerprint.compressor_frequency_raw)
            else:
                stats.mismatches += 1
            after = stats.verdict
            if after != before:
                _LOGGER.debug(
                    "Outdoor unit grouping of %s and %s changed from %s to %s "
                    "(%s matches, %s mismatches)",
                    unit_id,
                    other_id,
                    before,
                    after,
                    stats.matches,
                    stats.mismatches,
                )
                changed = True
        if changed:
            for listener in list(self._listeners):
                listener()

    def remove(self, unit_id: str) -> None:
        """Forget everything about a unit that is no longer loaded."""
        self._latest.pop(unit_id, None)
        for key in [key for key in self._pairs if unit_id in key]:
            del self._pairs[key]

    def pairs(self, verdict: str) -> list[frozenset[str]]:
        """Return the pairs of units that currently have the given verdict."""
        return [key for key, stats in self._pairs.items() if stats.verdict == verdict]

    def summary(self, unit_id: str) -> dict[str, PairStats]:
        """Return the comparison results of one unit, by the other unit."""
        result: dict[str, PairStats] = {}
        for key, stats in self._pairs.items():
            if unit_id in key:
                (other_id,) = key - {unit_id}
                result[other_id] = stats
        return result


def get_tracker(hass: HomeAssistant) -> OutdoorGroupTracker:
    """Return the tracker shared by all config entries."""
    key = f"{DOMAIN}_outdoor_group"
    tracker = hass.data.get(key)
    if tracker is None:
        tracker = hass.data[key] = OutdoorGroupTracker()
    return tracker
