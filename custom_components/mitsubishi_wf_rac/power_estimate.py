"""Per-indoor-unit power and energy, estimated from a meter on the outdoor unit.

Opt-in on the outdoor-unit entry. On a multi-split the module's own
energy counter reports the whole outdoor unit on every head, so it cannot be
split, and its absolute value can be well off. A power meter on the outdoor
unit measures the real total; this apportions it across the indoor units:

- a member that is off gets 0;
- one that is on without compressor demand gets its fan stage's value, linear
  between the lowest and highest stage's option; scaled down together if the
  meter reads less than these add up to;
- the rest goes to the members with compressor demand, weighted by EEV
  position. Equal shares while a demanding member has no EEV reading since its
  demand began, or the positions add up to 0 (compressor start).

A member that does not answer is left out: its share is not known.

So the per-member values add up to the meter while any member has demand.
What is left over - standby, the compressor's run-on after demand ends - is
the outdoor unit's unassigned power.

EEV position is an operation-data code, and each request takes a module's
write lock. It is only subscribed on members that have demand, a subset of the
running ones, so idle and off members keep their lock free.

Energy: with an energy meter configured, each of its steps is split by the
shares at that moment; without one, the estimated power is integrated.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any

from pywfrac import SERVICE_DATA_CODE_BY_FIELD

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ENERGY_SENSOR,
    CONF_FAN_POWER_MAX,
    CONF_FAN_POWER_MIN,
    CONF_POWER_SENSOR,
    DEFAULT_FAN_POWER_MAX,
    DEFAULT_FAN_POWER_MIN,
    FAN_MODE_TRANSLATION,
)
from .coordinator import Device
from .outdoor import OutdoorUnit
from .service_data import OutdoorUnitCode

_LOGGER = logging.getLogger(__name__)

EEV_CODE = SERVICE_DATA_CODE_BY_FIELD["EevPosition"]

# Fan stages the module reports, lowest first; auto (0) has no stage of its
# own and is taken as the middle of the range.
_FAN_STAGES = sorted(stage for stage in FAN_MODE_TRANSLATION.values() if stage)

# Keyed by the unit_of_measurement string a meter's state carries.
_POWER_FACTORS: dict[str, float] = {
    UnitOfPower.WATT: 1.0,
    UnitOfPower.KILO_WATT: 1000.0,
}
_ENERGY_FACTORS: dict[str, float] = {
    UnitOfEnergy.WATT_HOUR: 0.001,
    UnitOfEnergy.KILO_WATT_HOUR: 1.0,
    UnitOfEnergy.MEGA_WATT_HOUR: 1000.0,
}


@dataclass(frozen=True)
class Head:
    """What the split needs to know about one member right now."""

    on: bool
    demand: bool
    air_flow: int | None = None
    eev: float | None = None


def fan_power(air_flow: int | None, lowest: float, highest: float) -> float:
    """An idle member's fan, linear between the lowest and highest stage."""
    if air_flow in _FAN_STAGES:
        step = _FAN_STAGES.index(air_flow) / (len(_FAN_STAGES) - 1)
        return lowest + (highest - lowest) * step
    return (lowest + highest) / 2


def split(
    meter: float, heads: dict[str, Head], lowest: float, highest: float
) -> dict[str, float]:
    """Apportion the meter's power (W) across the members.

    Every member is in the result; the values never add up to more than the
    meter, and to all of it while any member has demand.
    """
    shares = dict.fromkeys(heads, 0.0)
    meter = max(meter, 0.0)
    idle = {
        key: fan_power(head.air_flow, lowest, highest)
        for key, head in heads.items()
        if head.on and not head.demand
    }
    idle_sum = sum(idle.values())
    scale = min(1.0, meter / idle_sum) if idle_sum > 0 else 1.0
    for key, value in idle.items():
        shares[key] = value * scale
    active = [key for key, head in heads.items() if head.on and head.demand]
    if not active:
        return shares
    remaining = max(meter - idle_sum * scale, 0.0)
    positions = [heads[key].eev for key in active]
    if any(position is None for position in positions) or not sum(
        position for position in positions if position is not None
    ):
        weights = dict.fromkeys(active, 1.0)
    else:
        weights = {key: float(heads[key].eev or 0.0) for key in active}
    total = sum(weights.values())
    for key in active:
        shares[key] = remaining * weights[key] / total
    return shares


def _reading(state: State | None, factors: dict[str, float]) -> float | None:
    """A meter's state in W or kWh; None if it has no usable number."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    factor = factors.get(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, ""))
    if factor is None:
        return None
    try:
        return float(state.state) * factor
    except ValueError:
        return None


@callback
def _noop() -> None:
    """Listener that only exists for the EEV code it carries."""


class PowerEstimate:
    """Keeps the per-member split of an outdoor unit's metered power."""

    def __init__(
        self, hass: HomeAssistant, unit: OutdoorUnit, options: Mapping[str, Any]
    ) -> None:
        """Read the options; nothing is attached before async_start()."""
        self.hass = hass
        self.unit = unit
        self.power_sensor = str(options[CONF_POWER_SENSOR])
        energy = options.get(CONF_ENERGY_SENSOR)
        self.energy_sensor = str(energy) if energy else None
        self.lowest = float(options.get(CONF_FAN_POWER_MIN, DEFAULT_FAN_POWER_MIN))
        self.highest = float(options.get(CONF_FAN_POWER_MAX, DEFAULT_FAN_POWER_MAX))
        self.meter: float | None = None
        # Keyed by member airco_id_lower, like everything below.
        self.power: dict[str, float] = {}
        self.energy: dict[str, float] = {}
        self._last_energy_reading: float | None = None
        self._last_integrated: datetime | None = None
        # When each member was last seen without demand, or first seen at all.
        # An EEV answer newer than that belongs to the current demand - also one
        # that arrived together with the demand itself, before we were told.
        self._no_demand_at: dict[str, datetime] = {}
        # With the coordinator each request is held on: a reload replaces it.
        self._eev_unsubs: dict[str, tuple[Device, CALLBACK_TYPE]] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []

    # -- lifecycle ---------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Follow the meters and the members."""
        sensors = [self.power_sensor]
        if self.energy_sensor is not None:
            sensors.append(self.energy_sensor)
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, sensors, self._async_meter_changed
            )
        )
        self._unsubs.append(self.unit.async_add_listener(self._async_members_changed))
        self.meter = _reading(self.hass.states.get(self.power_sensor), _POWER_FACTORS)
        if self.energy_sensor is not None:
            self._last_energy_reading = _reading(
                self.hass.states.get(self.energy_sensor), _ENERGY_FACTORS
            )
        self._integrate()
        self._recompute()

    @callback
    def async_stop(self) -> None:
        """Let go of the meters, the members and the EEV requests."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        for _, unsub in self._eev_unsubs.values():
            unsub()
        self._eev_unsubs = {}

    @callback
    def async_add_listener(self, update_callback: Callable[[], None]) -> CALLBACK_TYPE:
        """Call update_callback whenever the split changes."""
        self._listeners.append(update_callback)

        @callback
        def remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return remove

    # -- events ------------------------------------------------------------

    @callback
    def _async_meter_changed(self, event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if event.data["entity_id"] == self.energy_sensor:
            self._add_energy_step(_reading(new_state, _ENERGY_FACTORS))
            self._notify()
            return
        self._integrate()
        self.meter = _reading(new_state, _POWER_FACTORS)
        self._recompute()

    @callback
    def _async_members_changed(self) -> None:
        self._integrate()
        self._recompute()

    # -- arithmetic --------------------------------------------------------

    def _members(self) -> dict[str, Device]:
        return {device.airco_id_lower: device for device in self.unit.loaded_members()}

    def _heads(self, members: dict[str, Device]) -> dict[str, Head]:
        now = dt_util.utcnow()
        heads: dict[str, Head] = {}
        for key, device in members.items():
            airco = device.airco
            if not device.last_update_success or airco is None:
                continue
            demand = bool(airco.Operation and airco.CompressorRunning)
            if demand:
                self._no_demand_at.setdefault(key, now)
            else:
                self._no_demand_at[key] = now
            heads[key] = Head(
                on=bool(airco.Operation),
                demand=demand,
                air_flow=airco.AirFlow,
                eev=self._eev(device, key) if demand else None,
            )
        return heads

    def _eev(self, device: Device, key: str) -> float | None:
        """EEV position, unless it was answered before this demand began."""
        answered = device.service_data.read_time(EEV_CODE)
        if answered is None or answered < self._no_demand_at[key]:
            return None
        value = getattr(device.airco, "EevPosition", None)
        return float(value) if value is not None else None

    def _sync_eev(self, members: dict[str, Device], heads: dict[str, Head]) -> None:
        """Request EEV from the members with demand, and from no other."""
        wanted = {key for key, head in heads.items() if head.demand}
        for key, (device, unsub) in list(self._eev_unsubs.items()):
            if key not in wanted or members[key] is not device:
                unsub()
                del self._eev_unsubs[key]
        for key in wanted - set(self._eev_unsubs):
            device = members[key]
            self._eev_unsubs[key] = (
                device,
                device.async_add_listener(_noop, context=OutdoorUnitCode(EEV_CODE)),
            )

    def _recompute(self) -> None:
        members = self._members()
        heads = self._heads(members)
        self._sync_eev(members, heads)
        if self.meter is None:
            self.power = {}
        else:
            self.power = split(self.meter, heads, self.lowest, self.highest)
        self._notify()

    @property
    def unassigned(self) -> float | None:
        """The meter's power that no member was given."""
        if self.meter is None:
            return None
        return max(self.meter - sum(self.power.values()), 0.0)

    def _integrate(self) -> None:
        """Without an energy meter: add the power held since the last step."""
        now = dt_util.utcnow()
        last, self._last_integrated = self._last_integrated, now
        if self.energy_sensor is not None or last is None:
            return
        hours = (now - last).total_seconds() / 3600
        for key, watts in self.power.items():
            self.energy[key] = self.energy.get(key, 0.0) + watts * hours / 1000

    def _add_energy_step(self, reading: float | None) -> None:
        """Split an upward step of the energy meter by the current shares.

        A drop is a meter reset and only re-anchors; so does the first reading.
        The part of a step no member was given stays unassigned.
        """
        if reading is None:
            return
        last, self._last_energy_reading = self._last_energy_reading, reading
        if last is None or reading <= last or not self.meter:
            return
        step = reading - last
        for key, watts in self.power.items():
            self.energy[key] = self.energy.get(key, 0.0) + step * watts / self.meter

    def _notify(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()
