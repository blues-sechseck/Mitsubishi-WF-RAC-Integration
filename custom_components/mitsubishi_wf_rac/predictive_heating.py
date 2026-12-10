"""Estimate the room's momentum for the optional heating correction."""

from collections import deque
from math import isfinite

DEFAULT_MAX_PREDICTIVE_OFFSET = 1.5
MAX_PREDICTIVE_OFFSET = 3.0
PREDICTIVE_SOURCE_MAX_AGE = 30 * 60
PREDICTIVE_REFRESH_SECONDS = 60

_TREND_SECONDS = 12 * 60
_MIN_HISTORY_SECONDS = 5 * 60
_PREDICTION_MINUTES = 10
_APPROACH_BAND = 2.0
_RATE_DEADBAND = 0.025  # °C/minute
_RELEASE_PER_MINUTE = 0.125
_WIRE_HYSTERESIS = 0.04


class PredictiveHeating:
    """One unit's non-persistent temperature trend and correction."""

    def __init__(self, maximum: float) -> None:
        """Set the cap on the same quarter-degree grid as the wire."""
        self._maximum = int(min(maximum, MAX_PREDICTIVE_OFFSET) * 4) / 4
        self._samples: deque[tuple[float, float]] = deque()
        self._context: tuple[str, float] | None = None
        self._pending_jump: tuple[float, float] | None = None
        self._last_update: float | None = None
        self._offset = 0.0
        self._wire_offset = 0.0
        self.rate: float | None = None

    @property
    def offset(self) -> float:
        """Return the correction in protocol quarter degrees."""
        return self._wire_offset

    def reset(self) -> None:
        """Discard history when the source, target or regulating mode changes."""
        self._samples.clear()
        self._context = None
        self._pending_jump = None
        self._last_update = None
        self._offset = 0.0
        self._wire_offset = 0.0
        self.rate = None

    def update(
        self,
        now: float,
        source: str,
        temperature: float,
        target: float,
        *,
        heating: bool,
        defrosting: bool = False,
    ) -> None:
        """Update from a usable source, or age its last value without a report."""
        if not isfinite(temperature) or not isfinite(target):
            self.reset()
            return
        context = (source, target)
        if self._context != context:
            self.reset()
            self._context = context
        if defrosting:
            # Discard pre-defrost momentum, but unwind the output gradually.
            self._samples.clear()
            self._pending_jump = None
        self._record(now, temperature)
        self.rate = self._rate(now)

        proximity = min(1.0, max(0.0, 1.0 - (target - temperature) / _APPROACH_BAND))
        rise = max(0.0, (self.rate or 0.0) - _RATE_DEADBAND) * _PREDICTION_MINUTES
        desired = min(self._maximum, rise * proximity)
        if not heating:
            # Carry an existing correction through brief idle periods without
            # building a fresh correction for heat that may come from elsewhere.
            desired = min(desired, self._offset)
        elapsed = 0.0 if self._last_update is None else now - self._last_update
        self._offset = max(desired, self._offset - elapsed / 60 * _RELEASE_PER_MINUTE)
        # Avoid toggling a wire step when measurement noise straddles its boundary.
        if abs(self._offset - self._wire_offset) > 0.125 + _WIRE_HYSTERESIS:
            self._wire_offset = round(self._offset * 4) / 4
        self._last_update = now

    def _record(self, now: float, temperature: float) -> None:
        """Keep distinct readings and make a large jump prove itself first."""
        if self._samples:
            last_time, last_temperature = self._samples[-1]
            if temperature == last_temperature:
                self._pending_jump = None
                return
            jump = self._pending_jump
            if jump is not None and abs(temperature - jump[1]) <= 0.5:
                # This could be a real change of conditions. Start again from
                # the new level instead of interpreting the jump as warming.
                if temperature == jump[1] and now - jump[0] < _MIN_HISTORY_SECONDS:
                    return
                self._samples.clear()
            else:
                change = abs(temperature - last_temperature)
                if change >= 2.0 or (
                    change >= 1.0 and change > (now - last_time) / 60 * 0.35
                ):
                    self._pending_jump = (now, temperature)
                    return
        self._pending_jump = None
        self._samples.append((now, temperature))

    def _rate(self, now: float) -> float | None:
        """Compare with the interpolated start of the time-based window."""
        if self._pending_jump is not None:
            return None
        cutoff = now - _TREND_SECONDS
        while len(self._samples) > 1 and self._samples[1][0] <= cutoff:
            self._samples.popleft()
        start_time, start_temperature = self._samples[0]
        if now - start_time < _MIN_HISTORY_SECONDS:
            return None
        if start_time < cutoff:
            if len(self._samples) == 1:
                # The sensor may publish only on change. A held value ages
                # out of the window without requiring a duplicate report.
                return 0.0
            next_time, next_temperature = self._samples[1]
            fraction = (cutoff - start_time) / (next_time - start_time)
            start_temperature += fraction * (next_temperature - start_temperature)
            start_time = cutoff
        return (self._samples[-1][1] - start_temperature) * 60 / (now - start_time)
