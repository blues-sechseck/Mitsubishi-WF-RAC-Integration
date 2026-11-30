"""The operation-data channel: when to ask, and how well it is answering.

The unit reports its compressor, current, coil temperatures and EEV position
only when asked, one extra frame per cycle. Deciding when that frame may go
out, how far after the poll it sits, whether the readings it brought are still
worth showing, and whether this unit has the channel at all is a bundle of
eight counters and timestamps that used to sit among the polling in the
coordinator.

The frame itself goes out through the coordinator's set_airco(), which holds
the parser, the settings snapshot and the #329 detection; async_request() here
drives it. Everything around that only concerns this one channel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any, Final

from aiohttp import ClientConnectorError
from pywfrac import (
    SERVICE_DATA_BUDGET,
    SERVICE_DATA_CODE_BY_FIELD,
    SERVICE_DATA_CODES,
    SERVICE_DATA_COMPRESSOR_FREQ,
    SERVICE_DATA_DERIVED_FROM,
    SERVICE_DATA_DISCHARGE_SUPERHEAT_RAW,
    SERVICE_DATA_EEV_PULSES,
    SERVICE_DATA_FIELDS,
    SERVICE_DATA_HOT_GAS_TEMP,
    SERVICE_DATA_HOT_START,
    SERVICE_DATA_HUMIDITY,
    SERVICE_DATA_INDOOR_COIL_OUTLET_RAW,
    SERVICE_DATA_INDOOR_COIL_RAW,
    SERVICE_DATA_INTERNAL_SETPOINT,
    SERVICE_DATA_OPERATING_CURRENT,
    SERVICE_DATA_OUTDOOR_COIL_RAW,
    SERVICE_DATA_PROTECTION_RAW,
    SERVICE_DATA_SILENT_OPERATION,
    Aircon,
    AirconCommands,
    RequestSizeLimit,
    ServiceDataRefusals,
    WfRacCommandError,
    WfRacError,
    WfRacMalformedResponseError,
    WfRacWriteRefusedError,
    hot_start_possible,
)

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MIN_TIME_BETWEEN_UPDATES
from .outdoor_group import OUTDOOR_UNIT_CODES, fingerprint_of, get_tracker

if TYPE_CHECKING:
    from .coordinator import Device

_LOGGER = logging.getLogger(__name__)

# How long the channel stays quiet after a refusal, by consecutive refusal; the
# last step is held for as long as the refusals go on. A refused request has
# usually been taken by the module and turned down further in, when the unit
# side did not answer in time: the module's write deadline moves across it like
# across an answered one. Some units do that in short clusters and answer again
# a minute later, so the first steps are short and only a unit that keeps
# refusing through all of them gets the long pauses, which then spare the unit
# a request it would turn down anyway.
_SHORT_PAUSE: Final = timedelta(seconds=90)
SERVICE_DATA_SHORT_STEPS: Final = 3
SERVICE_DATA_PAUSE_LADDER: Final = (
    *(_SHORT_PAUSE,) * SERVICE_DATA_SHORT_STEPS,
    timedelta(minutes=15),
    timedelta(minutes=60),
)
# How long the short steps can keep the channel quiet in a row; readings are
# held across them (see service_data_expiry()).
SERVICE_DATA_SHORT_PAUSE_SPAN: Final = _SHORT_PAUSE * SERVICE_DATA_SHORT_STEPS

# A refused request costs a full cycle of every operation-data sensor, and
# these refusals are transient, so one retry is worth the extra request.
SERVICE_DATA_RETRY_DELAY = timedelta(seconds=5)

# Operation data is requested for active operation-data entities and costs a
# second request per poll. It stays on the local network, and on most modules
# its block carries no set-bits (see RacParser.status_request_to_byte) - but it
# is a setAirconStat, so it takes the module's 60-second write lock all the
# same, and while we hold that lock no one else can control the unit at all.
# On a module that needs its state carried (#329) the block is a full command
# and the request really does write.
#
# The lock's deadline is `now + 60`, where `now` is the `timestamp` field of
# the request that took it - the module has no RTC and reads its clock from
# whatever the asking client stamps (see _async_write_lock_delay). Stamping the
# request SERVICE_DATA_STAMP_BACKDATE in the past therefore makes it take a lock
# that expires SERVICE_DATA_STAMP_BACKDATE sooner: at 55s back the lock runs 5
# of its 60 seconds, leaving the other 55 of every poll free for the app or the
# IR remote to get a write in. That is what keeps an enabled operation-data
# entity from locking the Smart M-Air app out for good (#294) while still asking
# on every poll. Confirmed against a real module. Detecting the other client
# cannot substitute for the free window:
# a refused write changes nothing the module reports back, so a client we never
# let through is a client we never see (see ForeignWriterWatch.detect).
SERVICE_DATA_REQUEST_INTERVAL = MIN_TIME_BETWEEN_UPDATES

# A guard against a second request landing in the same poll, not a skip of
# alternate polls (SERVICE_DATA_STAMP_BACKDATE in coordinator.py is what frees the window now). Kept below
# one poll interval so every poll still asks, but far enough under it that a
# poll answering a few milliseconds faster than the one before it - polls are
# stamped when they finish, not when they were due - does not read as too soon
# and drop the cycle.
SERVICE_DATA_MIN_SPACING = SERVICE_DATA_REQUEST_INTERVAL * 0.75
# ...but it does matter *where* in the cycle it lands. Issued straight off the
# back of a poll it reached the module about a second after the getAirconStat
# (consolidation delay plus the minimum spacing between requests), and modules
# answer a second request that soon with HTTP 501 "Not supported this command"
# often enough to lose whole cycles of operation data - roughly one poll in
# seven on an affected unit, sometimes several minutes in a row. Offsetting it
# into the quiet middle of the cycle keeps the cadence but stops it from
# crowding the poll. Measured against the poll interval, not the request
# interval: what has to stay clear is the poll, and the polls in between are
# just as much in the way as the one the request was scheduled from.
SERVICE_DATA_REQUEST_OFFSET = MIN_TIME_BETWEEN_UPDATES / 2

# ...but half a cycle is a guess, and an expensive one. What we hold when the
# request goes out is that old, and everything that happened in between is
# invisible: a command from the remote in that gap is neither seen nor
# attributable afterwards, because our own write moves both `expires` and
# `updatedBy` past it. How much distance a module actually needs differs
# between installations, so measure it per device instead of assuming the
# worst everywhere: start at the safe end, walk down while requests keep
# succeeding, and jump back up the moment one is refused for being too close.
SERVICE_DATA_OFFSET_MIN = timedelta(seconds=5)
SERVICE_DATA_OFFSET_STEP = timedelta(seconds=5)
# Down slowly, up sharply: a lost cycle costs every operation-data sensor a
# reading, while sitting one step wider than necessary costs only freshness.
SERVICE_DATA_OFFSET_GOOD_CYCLES = 5

# How many requests may come back answered but empty before we accept that this
# unit does not have the operation-data channel at all. Ten, and only counting
# requests the module accepted: on the unit this was written for (#329) not one
# reading has ever arrived, in any beta, with either shape of frame - so every
# minute spent asking is a write that takes the unit's lock for nothing.
#
# Not persisted, unlike the frame shape. Relearning that costs the user a unit
# that clears its settings; relearning this costs ten requests, and leaving it
# in memory means a module that starts answering is picked up again on the next
# reload instead of being written off for good.
SERVICE_DATA_UNANSWERED_LIMIT: Final = 10

# The unit answers these segments only when asked, so they are carried across
# the polls in between (see carry_forward() below) - but not
# indefinitely. A unit that keeps refusing the request would otherwise leave
# entities reporting a frozen number indistinguishable from a live one, which
# is worse for automations built on them than an honest gap. A code keeps its
# value for SERVICE_DATA_EXPIRY_FACTOR of its own intervals plus the short
# steps of the ladder (see service_data_expiry()); this is that span for a code
# the table does not know. The short steps are added because the oldest a value
# gets before the next request is its interval up to the refusal, plus the
# pauses, plus one poll - a short cluster of refusals must not turn sensors
# unknown.
SERVICE_DATA_EXPIRY_FACTOR: Final = 3
SERVICE_DATA_MAX_AGE = (
    SERVICE_DATA_EXPIRY_FACTOR * SERVICE_DATA_REQUEST_INTERVAL
    + SERVICE_DATA_SHORT_PAUSE_SPAN
)

# How often each code is worth reading. Fast-moving values and those feeding
# energy or efficiency figures every poll; slow ones less often, so the slots
# they leave free go to research codes. Adding a code is one line here.
SERVICE_DATA_INTERVAL_FAST: Final = timedelta(seconds=60)
SERVICE_DATA_INTERVAL_MEDIUM: Final = timedelta(seconds=120)
SERVICE_DATA_INTERVAL_SLOW: Final = timedelta(seconds=300)
SERVICE_DATA_INTERVALS: Final[dict[int, timedelta]] = {
    SERVICE_DATA_COMPRESSOR_FREQ: SERVICE_DATA_INTERVAL_FAST,
    SERVICE_DATA_OPERATING_CURRENT: SERVICE_DATA_INTERVAL_FAST,
    SERVICE_DATA_EEV_PULSES: SERVICE_DATA_INTERVAL_FAST,
    SERVICE_DATA_INDOOR_COIL_RAW: SERVICE_DATA_INTERVAL_FAST,
    SERVICE_DATA_INDOOR_COIL_OUTLET_RAW: SERVICE_DATA_INTERVAL_FAST,
    SERVICE_DATA_HOT_GAS_TEMP: SERVICE_DATA_INTERVAL_FAST,
    # A defrost lasts only a few minutes, so the outdoor coil is read every poll.
    SERVICE_DATA_OUTDOOR_COIL_RAW: SERVICE_DATA_INTERVAL_FAST,
    SERVICE_DATA_HUMIDITY: SERVICE_DATA_INTERVAL_MEDIUM,
    # A hot start lasts about two to six minutes, so anything slower can miss it.
    SERVICE_DATA_HOT_START: SERVICE_DATA_INTERVAL_FAST,
    SERVICE_DATA_DISCHARGE_SUPERHEAT_RAW: SERVICE_DATA_INTERVAL_SLOW,
    SERVICE_DATA_PROTECTION_RAW: SERVICE_DATA_INTERVAL_SLOW,
    SERVICE_DATA_SILENT_OPERATION: SERVICE_DATA_INTERVAL_SLOW,
    # Constant for a given mode and setpoint, so there is little to catch;
    # carry_forward() asks again as soon as either changes.
    SERVICE_DATA_INTERNAL_SETPOINT: SERVICE_DATA_INTERVAL_SLOW,
}

# The learned request size is stored per config entry. A delayed save restarts
# its timer on every call, so with a request a minute it would never fire:
# the store is touched on a change and then every SIZE_SAVE_EVERY requests.
SIZE_STORE_VERSION: Final = 1
SIZE_SAVE_DELAY: Final = 60
SIZE_SAVE_EVERY: Final = 30

# Where a code sits in the request order, in intervals overdue: the codes the
# climate entity's hvac_action reads (SERVICE_DATA_PIGGYBACK_CODES) count as
# this much more overdue than they are, so a small request size drops sensors
# before it drops the heating/cooling state. A bonus, not a rule: a code more
# than this far behind still goes first, so no sensor starves.
SERVICE_DATA_PIGGYBACK_BONUS: Final = 1.0

# A code is due once it is within this much of its interval. Polls are stamped
# when they finish and the answer lands some seconds into the cycle, so a code
# read every 60s is a few seconds younger than 60s at the next poll as often as
# not; demanding the full interval would skip every second poll for it.
SERVICE_DATA_DUE_TOLERANCE: Final = MIN_TIME_BETWEEN_UPDATES / 2


def _unit_on(airco: Aircon | None) -> bool:
    """Whether the last reading has the unit switched on."""
    return airco is not None and bool(airco.Operation)


# Codes that are only worth asking while a condition holds, as a predicate on
# the last reading. Codes without an entry are always eligible.
SERVICE_DATA_ONLY_WHEN: Final[dict[int, Callable[[Aircon | None], bool]]] = {
    SERVICE_DATA_HOT_START: hot_start_possible,
    # The unit has no internal setpoint to report while it is off.
    SERVICE_DATA_INTERNAL_SETPOINT: _unit_on,
}

# Codes whose condition above reads another code, which therefore has to be
# requested whenever the first one is subscribed, enabled sensor or not.
SERVICE_DATA_DEPENDS_ON: Final[dict[int, tuple[int, ...]]] = {}


# Codes the climate entity's hvac_action reads. It must never cause a request
# of its own: every operation-data request takes the unit's 60-second write
# lock and locks other clients out. They are asked only inside a request that
# goes out anyway, for an enabled sensor or an armed temperature override.
SERVICE_DATA_PIGGYBACK_CODES: Final = (
    SERVICE_DATA_HOT_START,
    SERVICE_DATA_INDOOR_COIL_RAW,
)


def service_data_interval(code: int) -> timedelta:
    """How often a code is read; the poll interval for one the table lacks."""
    return SERVICE_DATA_INTERVALS.get(code, SERVICE_DATA_REQUEST_INTERVAL)


# How far a unit that refuses a code's requests more often than the rest may
# push that code's interval (see ServiceDataRefusals.stretch()). A hot start
# lasts two to six minutes, so asking less often than every two would let
# hvac_action miss it; every other code may wait up to four of its intervals,
# but never more than ten minutes, which keeps its value useful for the
# energy and efficiency figures built on it.
SERVICE_DATA_STRETCH_CAP_DEFAULT_FACTOR: Final = 4
SERVICE_DATA_STRETCH_CAP_DEFAULT_MAX: Final = timedelta(minutes=10)
SERVICE_DATA_STRETCH_CAP: Final[dict[int, timedelta]] = {
    SERVICE_DATA_HOT_START: timedelta(seconds=120),
}


def service_data_effective_interval(code: int, stretch: int = 1) -> timedelta:
    """A code's interval for a unit that has stretched it by `stretch`.

    Never below the code's own interval and never above its cap.
    """
    base = service_data_interval(code)
    cap = SERVICE_DATA_STRETCH_CAP.get(
        code,
        min(
            base * SERVICE_DATA_STRETCH_CAP_DEFAULT_FACTOR,
            SERVICE_DATA_STRETCH_CAP_DEFAULT_MAX,
        ),
    )
    return max(base, min(base * stretch, cap))


def service_data_expiry(
    code: int, stretch: int = 1, rotation: float = 1.0
) -> timedelta:
    """How long a code's last value may be carried before it reads unknown.

    Follows the stretched interval, so a code asked less often does not go
    unknown between its answers. `rotation` is how many times its interval the
    code really waits because more codes are due than one request carries (see
    ServiceDataChannel.rotation()): a smaller request size must slow the sensors
    down, not turn them unknown between their turns.
    """
    return (
        SERVICE_DATA_EXPIRY_FACTOR
        * service_data_effective_interval(code, stretch)
        * max(rotation, 1.0)
        + SERVICE_DATA_SHORT_PAUSE_SPAN
    )


# The fields of the internal setpoint reading (0x05).
INTERNAL_SETPOINT_FIELDS: Final = ("InternalSetpoint", "InternalSetpointRaw")

# These codes answer on at least one tested unit, meaning unknown.
RESEARCH_SERVICE_DATA_CODES: Final = (
    0x0D,
    0x10,
    0x14,
    0x15,
    0x1C,
    0x1D,
    0x21,
    0x22,
    0x23,
    0x2A,
    0x32,
    0x34,
    0x35,
    0x3E,
    0x45,
    0x7B,
    0x84,
    0x86,
    0x88,
    0x8D,
    0xA0,
    0xA1,
    0xA3,
    0xA4,
    0xA5,
    0xB0,
    0xD2,
    0xD5,
    0x05,  # the setpoint the unit works with internally
)
RESEARCH_CONTEXT: Final = "research_data"

# The operation-data fields that belong to the outdoor unit rather than to the
# indoor unit asked: every indoor unit on one outdoor unit reads them with the
# same value (wf-rac-module-reference.md, 5.4).
OUTDOOR_UNIT_FIELDS: Final = (
    "CompressorFrequency",
    "CompressorFrequencyRaw",
    "OperatingCurrent",
    "OperatingCurrentRaw",
    "HotGasTemp",
    "HotGasTempRaw",
    "OutdoorCoilTemp",
    "OutdoorCoilRaw",
)
OUTDOOR_UNIT_CODES: Final = frozenset(
    SERVICE_DATA_CODE_BY_FIELD[field] for field in OUTDOOR_UNIT_FIELDS
)


@dataclass(frozen=True)
class OutdoorUnitCode:
    """Listener context an outdoor unit holds on the member it reads from.

    While an indoor unit belongs to an outdoor unit, the outdoor-unit codes its
    own sensors subscribe are not requested from it (see
    Device._subscribed_service_data_codes); this context is what still makes
    the one member the outdoor unit reads from ask for them.
    """

    code: int


# Research codes asked in every request once they answer, instead of waiting
# for their turn in the rotation: 0x0D shows a state for about two to six
# minutes after some heating starts, shorter than one trip through the rotation.
RESEARCH_PINNED_CODES: Final = (0x0D,)


# A single code is written off only after this many refusals: result 11 is
# also what a request gets while another client holds the write lock.
RESEARCH_REFUSALS_TO_DROP: Final = 2
RESEARCH_BATCH_SIZE: Final = SERVICE_DATA_BUDGET


class ResearchData:
    """Which research codes a unit answers, and what they said last.

    A unit that does not know one requested code refuses the whole request,
    so a code is tried alone before it may join a batch: untested -> ok, or
    refused once it was turned down alone often enough. A refused batch puts
    its codes back to untested. Memory only - a reload starts over.
    """

    def __init__(self) -> None:
        """Start with every candidate untested."""
        self.states: dict[int, str] = dict.fromkeys(
            RESEARCH_SERVICE_DATA_CODES, "untested"
        )
        self.values: dict[int, tuple[int, int, int]] = {}
        self.seen: dict[int, datetime] = {}
        self._refusals: dict[int, int] = {}
        self._rotation = 0

    def request_codes(
        self, slots: int = RESEARCH_BATCH_SIZE, *, allow_untested: bool = True
    ) -> tuple[int, ...]:
        """Pinned codes, then one untested code or a rotating batch.

        At most `slots` codes, the room the regular codes leave in the
        request. An untested code is only tried when nothing else in the
        request is unproven (`allow_untested`), so a refusal has one suspect;
        an answering pinned code is proven and does not count.
        """
        if slots <= 0:
            return ()
        pinned = self._pinned_ok()[:slots]
        slots -= len(pinned)
        untested = [code for code, state in self.states.items() if state == "untested"]
        if untested and allow_untested and slots:
            return (*pinned, untested[0])
        ok = [
            code
            for code, state in self.states.items()
            if state == "ok" and code not in pinned
        ]
        if not ok or not slots:
            return pinned
        count = min(slots, len(ok))
        start = self._rotation % len(ok)
        self._rotation += count
        return (*pinned, *(ok + ok)[start : start + count])

    def _pinned_ok(self) -> tuple[int, ...]:
        return tuple(
            code for code in RESEARCH_PINNED_CODES if self.states.get(code) == "ok"
        )

    def note_answer(self, airco: Aircon) -> None:
        """Keep every research segment the frame carried."""
        now = dt_util.utcnow()
        for code, value in airco.ServiceDataRaw.items():
            if code not in self.states:
                continue
            self.values[code] = value
            self.seen[code] = now
            self.states[code] = "ok"
            self._refusals.pop(code, None)

    def note_refused(self, requested: tuple[int, ...]) -> None:
        """Count a refusal against a lone code; a batch goes back to untested.

        Answering pinned codes are not suspects, unless nothing else was asked.
        """
        pinned = self._pinned_ok()
        suspects = tuple(code for code in requested if code not in pinned)
        if suspects:
            requested = suspects
        if len(requested) == 1:
            code = requested[0]
            self._refusals[code] = self._refusals.get(code, 0) + 1
            if self._refusals[code] >= RESEARCH_REFUSALS_TO_DROP:
                self.states[code] = "refused"
            return
        for code in requested:
            self.states[code] = "untested"


# SERVICE_DATA_DERIVED_FROM (pywfrac) pairs each converted field with its raw
# field. A conversion can fail while its segment arrives perfectly well - the
# coil and hot-gas temperatures are only calibrated over part of the byte range
# (see RacParser._coil_temp and RacParser._hot_gas_temp) - and carrying the
# last convertible value forward would then freeze a stale temperature on
# screen for as long as the unit stays out of range. Which is a whole heating
# season, and it is exactly what a frozen reading must never look like. So when
# the raw field arrived, its temperature is not carried: no value is the honest
# answer. The same holds for humidity, where the sensorless answer 30 converts
# to no value, and for counting a segment as an answer at all: the raw field is
# set whenever the segment arrived.


def _iso(timestamp: float) -> str:
    return dt_util.utc_from_timestamp(timestamp).isoformat()


def _percent(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.0%}"


def _answer_was_lost(ex: Exception) -> bool:
    """Whether the module took the request and then lost or garbled the answer.

    A timeout, a reset or a body that is no JSON, but not a connection that
    never opened: a module that is away says nothing about the request.
    """
    if isinstance(ex, WfRacMalformedResponseError):
        return True
    if not isinstance(ex, WfRacError):
        # KeyError, TypeError, ValueError: an answer that did not parse.
        return True
    return ex.__cause__ is not None and not isinstance(
        ex.__cause__, ClientConnectorError
    )


def create_size_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The store a config entry keeps its learned request size in."""
    return Store(
        hass, SIZE_STORE_VERSION, f"{DOMAIN}.request_size.{entry_id}", private=True
    )


async def async_remove_stored_size(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the stored request size of an entry that is being removed."""
    await create_size_store(hass, entry_id).async_remove()


def service_data_unanswered_issue_id(entry_id: str) -> str:
    """Repair-issue id for a unit that answers operation-data requests empty."""
    return f"service_data_unanswered_{entry_id}"


def service_data_refused_issue_id(entry_id: str) -> str:
    """Repair-issue id for a unit that keeps refusing operation-data requests."""
    return f"service_data_refused_{entry_id}"


class ServiceDataChannel:
    """Timing and health of one unit's operation-data channel."""

    def __init__(
        self, device: Device, size_store: Store[dict[str, Any]] | None = None
    ) -> None:
        """Bind the channel to its coordinator; the store keeps the learned size."""
        self._device = device
        self._task: asyncio.Task[None] | None = None
        self._last_request: datetime | None = None
        self._last_response: datetime | None = None
        self._expired = False
        self._unanswered = 0
        self._unsupported = False
        # None until the adaptation has moved it, so the ceiling stays a
        # single source of truth.
        self._offset: timedelta | None = None
        self._good_cycles = 0
        # Per code: when its segment last arrived, and whether the module has
        # ever answered it. Memory only - a reload starts over.
        self._read: dict[int, datetime] = {}
        self._refusals = ServiceDataRefusals()
        # How many codes one request may carry on this unit, learned from the
        # refusals and kept per firmware (see note_firmware()).
        self._size = RequestSizeLimit()
        self._size_store = size_store
        self._stored_size: dict[str, Any] | None = None
        self._size_firmware: str | None = None
        self._size_unsaved = 0
        # What this load has asked of the unit since setup: memory only.
        self._load_since = dt_util.utcnow()
        self._load_requests = 0
        self._load_codes = 0
        self._load_refused = 0
        self._overdue: set[int] = set()
        self._humidity_sensor_seen = False
        # Circuit breaker: consecutive refused requests, and until when the
        # channel stays quiet because of them. Memory only - a reload asks
        # again, which is also what clears a lock-out the user ended by
        # power-cycling the unit.
        self._refusal_streak = 0
        self._paused_until: datetime | None = None

    @property
    def paused(self) -> bool:
        """Whether the channel is standing down after a refusal."""
        return self._paused_until is not None and dt_util.utcnow() < self._paused_until

    def breaker_state(self) -> dict[str, int | str | bool | None]:
        """The circuit breaker's state, for the diagnostics."""
        return {
            "pause_level": min(self._refusal_streak, len(SERVICE_DATA_PAUSE_LADDER)),
            "paused_until": (
                None if self._paused_until is None else self._paused_until.isoformat()
            ),
            "consecutive_refusals": self._refusal_streak,
            "override_released": self._device.external_temperature.suspended,
        }

    def _holds_unproven(
        self, regular_codes: tuple[int, ...], research_codes: tuple[int, ...]
    ) -> bool:
        """Whether a request held a code the unit has never answered."""
        return self._refusals.has_unproven(regular_codes) or any(
            self._device.research_data.states.get(code) != "ok"
            for code in research_codes
        )

    def _note_request_refused(self, *, during_pause: bool, unproven: bool) -> None:
        """Back off after a refused request, one step further each time.

        Not before the unit has answered once: a module that has never
        reported anything is the first-answer case handled elsewhere, and
        pausing it would hide the one request that could prove it works. Nor
        for a request that held a code the unit never answered: a unit
        without that code refuses the whole request, which the per-code
        suspicion above already isolates, and is no lock-out.

        A refused carrier-only request means even the minimal frame is not
        accepted, so the override is released - the unit goes back to its own
        sensor instead of regulating on a value that can no longer be
        refreshed.
        """
        if self._last_response is None or unproven:
            return
        self._refusal_streak += 1
        level = min(self._refusal_streak, len(SERVICE_DATA_PAUSE_LADDER))
        pause = SERVICE_DATA_PAUSE_LADDER[level - 1]
        self._paused_until = dt_util.utcnow() + pause
        name = self._device.device_name
        feed = self._device.external_temperature
        if during_pause and feed.needs_frame:
            feed.suspend()
            _LOGGER.info(
                "[%s] refused even the request carrying the room temperature "
                "from the indoor temperature source; the unit is back on its "
                "own sensor until it answers again",
                name,
            )
        if level < len(SERVICE_DATA_PAUSE_LADDER):
            _LOGGER.debug(
                "[%s] refused an operation-data request; pausing the channel "
                "for %.0f seconds",
                name,
                pause.total_seconds(),
            )
            return
        if self._refusal_streak == len(SERVICE_DATA_PAUSE_LADDER):
            _LOGGER.info(
                "[%s] keeps refusing operation-data requests; its diagnostic "
                "sensors stay unknown and it is asked only once an hour now. "
                "Power-cycling the unit clears the lock-out",
                name,
            )
            ir.async_create_issue(
                self._device.hass,
                DOMAIN,
                service_data_refused_issue_id(self._device.entry_id),
                data={"entry_id": self._device.entry_id},
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="service_data_refused",
                translation_placeholders={"device_name": name},
            )

    def _note_request_answered(self, *, during_pause: bool) -> None:
        """Lift the pause and re-arm the override once a request is answered.

        An answer to the carrier-only request sent during a pause says nothing
        about the full request, so it leaves the ladder alone.
        """
        if during_pause or (self._refusal_streak == 0 and self._paused_until is None):
            return
        if self._refusal_streak >= len(SERVICE_DATA_PAUSE_LADDER):
            _LOGGER.info(
                "[%s] answers operation-data requests again",
                self._device.device_name,
            )
            ir.async_delete_issue(
                self._device.hass,
                DOMAIN,
                service_data_refused_issue_id(self._device.entry_id),
            )
        else:
            _LOGGER.debug(
                "[%s] answers operation-data requests again",
                self._device.device_name,
            )
        self._refusal_streak = 0
        self._paused_until = None
        self._device.external_temperature.resume()

    @property
    def supported(self) -> bool:
        """Whether this unit answers operation-data requests at all.

        False only after SERVICE_DATA_UNANSWERED_LIMIT requests it accepted and
        answered without a single segment. The sensors fed by that channel say
        unavailable rather than unknown then: unknown means "no reading right
        now", and this is "there will not be one". The same
        goes for a unit the user switched operation data off for.
        """
        return not self._unsupported and self._device.service_data_enabled

    @property
    def last_response(self) -> datetime | None:
        """When a segment last arrived, or None if none ever has."""
        return self._last_response

    @property
    def task(self) -> asyncio.Task[None] | None:
        """The request in flight, if one is."""
        return self._task

    def forget_task(self) -> None:
        """Drop the reference to a request that is over."""
        self._task = None

    def adopt_task(self, task: asyncio.Task[None]) -> None:
        """Take the background task the coordinator just started."""
        self._task = task

    def due(self) -> bool:
        """Whether a request may be started now, stamping it if so.

        Stamped here rather than when the request actually goes out, so the
        offset shifts the request within the cycle instead of stretching the
        interval between requests.
        """
        if self._task is not None and not self._task.done():
            # A retry from the previous cycle is still in flight; piling a
            # second request on top is exactly the crowding this avoids.
            return False
        now = dt_util.utcnow()
        if (
            self._last_request is not None
            and now - self._last_request < SERVICE_DATA_MIN_SPACING
        ):
            return False
        self._last_request = now
        return True

    def mark_overdue(self, code: int) -> None:
        """Ask for this code at the next poll, whatever its interval says."""
        self._overdue.add(code)

    def interval(self, code: int) -> timedelta:
        """How often this unit is asked for the code, stretch included."""
        return service_data_effective_interval(code, self._refusals.stretch(code))

    def expiry(self, code: int) -> timedelta:
        """How long this unit's last value for the code is carried."""
        return service_data_expiry(code, self._refusals.stretch(code), self.rotation())

    @property
    def limit(self) -> int:
        """How many codes one request may carry on this unit now."""
        return self._size.limit

    async def async_load(self) -> None:
        """Read the stored request size; note_firmware() decides whether it applies."""
        if self._size_store is None:
            return
        try:
            stored = await self._size_store.async_load()
        except Exception:  # noqa: BLE001 - a damaged file must not stop the setup
            return
        if isinstance(stored, dict):
            self._stored_size = stored

    async def async_flush(self) -> None:
        """Write the request size now, ahead of an unload."""
        if self._size_store is not None and self._size_firmware is not None:
            await self._size_store.async_save(self._size_to_store())

    def _size_to_store(self) -> dict[str, Any]:
        return {"firmware": self._size_firmware, "size": self._size.to_dict()}

    def _schedule_size_save(self) -> None:
        self._size_unsaved = 0
        if self._size_store is not None and self._size_firmware is not None:
            self._size_store.async_delay_save(self._size_to_store, SIZE_SAVE_DELAY)

    def note_firmware(self, firmware: str) -> None:
        """Tie the learned request size to the firmware the unit reports.

        The first call takes over what is stored if it was learned on this
        firmware; a different one, now or later, starts over: the limit is a
        property of the firmware, and a new one may well lift it.
        """
        if not firmware or firmware == self._size_firmware:
            return
        first = self._size_firmware is None
        stored, self._stored_size = self._stored_size, None
        self._size_firmware = firmware
        if first and stored is not None and stored.get("firmware") == firmware:
            self._size = RequestSizeLimit.from_dict(stored.get("size"))
            _LOGGER.debug(
                "[%s] restored the operation-data request size limit %d",
                self._device.device_name,
                self._size.limit,
            )
            return
        if not first or stored is not None:
            _LOGGER.debug(
                "[%s] firmware changed; learning the operation-data request size again",
                self._device.device_name,
            )
            self._size = RequestSizeLimit()
            self._refusals.restart_stretch_evidence()
        self._schedule_size_save()

    def budget_summary(self) -> dict[str, Any]:
        """The learned request size, for the diagnostics."""
        summary = self._size.summary()
        summary["firmware"] = self._size_firmware
        summary["sizes"] = {str(size): row for size, row in summary["sizes"].items()}
        if summary["next_probe_at"] is not None:
            summary["next_probe_at"] = _iso(summary["next_probe_at"])
        if summary["last_change"] is not None:
            summary["last_change"]["at"] = _iso(summary["last_change"]["at"])
        return summary

    def load_summary(self) -> dict[str, Any]:
        """What this integration has asked of the unit since setup."""
        hours = (dt_util.utcnow() - self._load_since).total_seconds() / 3600
        return {
            "since": self._load_since.isoformat(),
            "requests": self._load_requests,
            "codes": self._load_codes,
            "refused": self._load_refused,
            "requests_per_hour": (
                round(self._load_requests / hours, 2) if hours > 0 else None
            ),
            "codes_per_hour": round(self._load_codes / hours, 2) if hours > 0 else None,
        }

    def rotation(self) -> float:
        """How many of its intervals a code waits when not all due codes fit.

        The codes subscribed ask for REQUEST_INTERVAL / interval each per poll;
        when that adds up to more than the request size allows, the rotation by
        overdue ratio spreads the shortfall over all of them alike.
        """
        airco = self._device.airco
        demand = 0.0
        for code in self._device.subscribed_service_data_codes():
            only_when = SERVICE_DATA_ONLY_WHEN.get(code)
            if self._refusals.is_suspended(code) or (
                only_when is not None and not only_when(airco)
            ):
                continue
            demand += min(1.0, SERVICE_DATA_REQUEST_INTERVAL / self.interval(code))
        return max(1.0, demand / self._size.limit)

    def stretch_summary(self) -> dict[str, dict[str, float | int | None]]:
        """Per code: stretch factor, refusal rates and effective interval."""
        return {
            f"0x{code:02X}": {
                "factor": info.factor,
                "interval_seconds": self.interval(code).total_seconds(),
                "rate_with": info.rate_with,
                "rate_without": info.rate_without,
                "requests": info.requests,
            }
            for code, info in self._refusals.stretch_summary().items()
        }

    def _ratio(self, code: int, now: datetime) -> float:
        """How many of its intervals the code has waited; infinite if never read."""
        if code in self._overdue or code not in self._read:
            return float("inf")
        return (now - self._read[code]) / self.interval(code)

    @staticmethod
    def _bonus(code: int) -> float:
        return (
            SERVICE_DATA_PIGGYBACK_BONUS
            if code in SERVICE_DATA_PIGGYBACK_CODES
            else 0.0
        )

    def _is_due(self, code: int, now: datetime) -> bool:
        if code in self._overdue or code not in self._read:
            return True
        return now - self._read[code] >= (
            self.interval(code) - SERVICE_DATA_DUE_TOLERANCE
        )

    def note_request(
        self,
        requested: Iterable[int],
        *,
        refused: bool,
        settled: bool = False,
    ) -> None:
        """Record how a request fared, so a code the unit dislikes is asked less.

        Debug-logs each change of a code's interval with the rates behind it.
        `settled` says the request held only proven, unstretched codes and went
        out while the channel was not paused; only those count for the request
        size, because a refusal in any other is already pinned on a code.
        """
        requested = tuple(requested)
        self._load_requests += 1
        self._load_codes += len(requested)
        self._load_refused += refused
        self._note_size(len(requested), refused=refused, settled=settled)
        for code in self._refusals.note_request(requested, refused=refused):
            info = self._refusals.stretch_summary()[code]
            _LOGGER.debug(
                "[%s] operation-data code 0x%02X is now asked every %.0fs "
                "(x%d): refused %s of requests with it, %s without",
                self._device.device_name,
                code,
                self.interval(code).total_seconds(),
                info.factor,
                _percent(info.rate_with),
                _percent(info.rate_without),
            )

    def _note_size(self, size: int, *, refused: bool, settled: bool) -> None:
        change = self._size.note_request(
            size,
            refused=refused,
            settled=settled,
            now=dt_util.utcnow().timestamp(),
        )
        if settled:
            self._size_unsaved += 1
        if change is None:
            if self._size_unsaved >= SIZE_SAVE_EVERY:
                self._schedule_size_save()
            return
        # The code stretches were judged under the old size.
        self._refusals.restart_stretch_evidence()
        self._schedule_size_save()
        _LOGGER.debug(
            "[%s] operation-data request size limit %d -> %d (%s): refused %s "
            "of requests at the old limit, %s of smaller ones",
            self._device.device_name,
            change.old,
            change.new,
            change.reason,
            _percent(change.rate_big),
            _percent(change.rate_small),
        )

    def is_settled(
        self, regular_codes: Iterable[int], research_codes: Iterable[int]
    ) -> bool:
        """Whether a request with these codes tells anything about its size."""
        return self._refusals.is_settled(regular_codes) and all(
            self._device.research_data.states.get(code) == "ok"
            for code in research_codes
        )

    def select(
        self,
        subscribed: Iterable[int],
        airco: Aircon | None,
        *,
        need_frame: bool = False,
    ) -> tuple[int, ...]:
        """The codes this poll's request carries, sorted, at most the size limit.

        The due codes with the largest ratio of age to interval go first; the
        codes hvac_action reads count as SERVICE_DATA_PIGGYBACK_BONUS intervals
        more overdue, which only matters once the request size cannot carry
        every due code. A
        code the module has never answered rides only if the request holds no
        other unproven code, and a suspect only if it holds none at all, so a
        refusal can be pinned on one code. `need_frame` is for an armed
        external temperature override, which rides on the request: with
        nothing due it still takes the most overdue code rather than leaving
        the poll without one.
        """
        # Ages are taken at the moment the request goes out, not now: it waits
        # out the offset after the poll, and the previous answer arrived that
        # same offset after the previous poll. Measured from the poll, a 60 s
        # code read at the last request is only 60 s minus the offset old and
        # falls out of every second request once the offset reaches half a poll.
        now = dt_util.utcnow() + self.offset
        candidates = [
            code
            for code in subscribed
            if not self._refusals.is_suspended(code)
            and (
                (only_when := SERVICE_DATA_ONLY_WHEN.get(code)) is None
                or only_when(airco)
            )
        ]
        by_overdue = sorted(
            candidates, key=lambda c: (-self._ratio(c, now) - self._bonus(c), c)
        )
        due = (code for code in by_overdue if self._is_due(code, now))
        chosen = list(self._refusals.admit(due, self._size.limit))
        if not chosen and need_frame:
            fallback = by_overdue or sorted(subscribed)
            chosen = fallback[:1]
        return tuple(sorted(chosen))

    def has_unproven(self, codes: Iterable[int]) -> bool:
        """Whether a request with these codes holds one the module never answered."""
        return self._refusals.has_unproven(codes)

    def note_refused(self, requested: Iterable[int]) -> None:
        """Pin a refused request on its unproven codes, if it had any.

        A unit that does not know one requested code refuses the whole request,
        so a code only counts against itself when it was the one the module had
        not answered before. Several unproven codes become suspects instead and
        are then asked one at a time. Refused alone twice, a code is suspended.
        """
        for code in self._refusals.note_refused(requested):
            # Debug: a unit without the code is normal, not a fault - the
            # sensor staying unknown is the visible part.
            _LOGGER.debug(
                "[%s] refused operation-data code 0x%02X on its own twice; not "
                "asking for it again until the integration reloads",
                self._device.device_name,
                code,
            )

    def _note_read(self, code: int, now: datetime) -> None:
        """Record that a code's segment arrived."""
        self._read[code] = now
        self._refusals.note_answered(code)
        self._overdue.discard(code)

    def _age_of(self, code: int, now: datetime) -> timedelta | None:
        """How old a code's value is; None if nothing has ever arrived."""
        stamp = self._read.get(code, self._last_response)
        return None if stamp is None else now - stamp

    @property
    def offset(self) -> timedelta:
        """How long after a poll the operation-data request goes out."""
        if self._offset is None:
            return SERVICE_DATA_REQUEST_OFFSET
        return self._offset

    def widen_offset(self) -> None:
        """Put more distance between the poll and the request after a refusal.

        Doubling rather than stepping: a refused request costs every
        operation-data sensor a reading, and several in a row is what an
        offset that is much too short looks like, so overshooting once is
        cheaper than creeping up on it.
        """
        if self.offset >= SERVICE_DATA_REQUEST_OFFSET:
            return
        self._good_cycles = 0
        self._offset = min(self.offset * 2, SERVICE_DATA_REQUEST_OFFSET)
        _LOGGER.debug(
            "Moving the operation-data request for [%s] to %.0fs after the "
            "poll: the module refused it where it was",
            self._device.device_name,
            self.offset.total_seconds(),
        )

    def note_offset_survived(self) -> None:
        """Move the request back towards the poll while requests keep landing.

        Closer is better for everything except crowding: what the request
        carries, and what any judgement about who changed the unit rests on,
        is as old as the last poll.
        """
        if self.offset <= SERVICE_DATA_OFFSET_MIN:
            return
        self._good_cycles += 1
        if self._good_cycles < SERVICE_DATA_OFFSET_GOOD_CYCLES:
            return
        self._good_cycles = 0
        self._offset = max(
            self.offset - SERVICE_DATA_OFFSET_STEP, SERVICE_DATA_OFFSET_MIN
        )
        _LOGGER.debug(
            "Moving the operation-data request for [%s] to %.0fs after the "
            "poll: %s cycles without a refusal",
            self._device.device_name,
            self.offset.total_seconds(),
            SERVICE_DATA_OFFSET_GOOD_CYCLES,
        )

    def shift_anchor(self, by: timedelta) -> None:
        """Move the age anchor forward past a stand-down we chose ourselves.

        Without this the readings would expire on the very first poll after
        resuming: the gap is one we chose, so counting it against the expiry
        would throw away values that are perfectly good and about to be
        refreshed anyway.
        """
        if self._last_response is not None:
            self._last_response += by
        for code in self._read:
            self._read[code] += by

    def note_whether_anything_answered(self, answered_before: datetime | None) -> None:
        """Give up on a unit that takes the request and answers nothing.

        Answering with no segment at all is not a refusal - the module accepted
        the frame and replied - so nothing else in the request path notices it.
        On the unit this was written for that is every request ever sent, which
        leaves five sensors permanently unknown and a write going out every
        minute to keep them that way.
        """
        if self._unsupported:
            return
        if self._last_response != answered_before:
            self._unanswered = 0
            return
        self._unanswered += 1
        if self._unanswered < SERVICE_DATA_UNANSWERED_LIMIT:
            return
        self._unsupported = True
        _LOGGER.warning(
            "[%s] has answered %s operation-data requests without reporting a "
            "single value. This unit does not have that channel, so it will "
            "not be asked again and its compressor, current, temperature and "
            "EEV sensors are now unavailable. Nothing else is affected",
            self._device.device_name,
            SERVICE_DATA_UNANSWERED_LIMIT,
        )
        ir.async_create_issue(
            self._device.hass,
            DOMAIN,
            service_data_unanswered_issue_id(self._device.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="service_data_unanswered",
            translation_placeholders={"device_name": self._device.device_name},
        )
        self._device.async_update_listeners()

    def carry_forward(self, new_airco: Aircon) -> None:
        """Carry the extension segments forward, as home/leave mode is.

        Same rationale as HomeLeaveMode.carry_forward(): the unit
        reports these extension segments exactly once, so without this the
        sensors would flash the real value for one update cycle and then
        revert to unknown.

        Unlike home/leave mode this expires, per code: see
        service_data_expiry(). Time spent standing down for another client is
        not counted against that age, though - see Device.foreign_activity.
        The expiry guards against a value frozen by a unit that stopped
        answering, which is indistinguishable from a live one; a pause we
        chose ourselves is neither indistinguishable nor a fault, and External
        Control says so while it lasts. Dropping perfectly good readings for it
        would be a worse answer than carrying them a few minutes longer.
        """
        current = self._device.airco
        if current is None:
            return
        self._device.settle_service_data_pause()
        self._accept_real_humidity_30(new_airco)
        now = dt_util.utcnow()
        arrived = {
            code for code in new_airco.ServiceDataRaw if code in SERVICE_DATA_CODES
        }
        arrived.update(
            SERVICE_DATA_CODE_BY_FIELD[name]
            for name in SERVICE_DATA_FIELDS
            if getattr(new_airco, name) is not None
        )
        if arrived:
            self._last_response = now
            for code in arrived:
                self._note_read(code, now)
            if self._expired:
                self._expired = False
                _LOGGER.info(
                    "Operation data from [%s] is being reported again",
                    self._device.device_name,
                )
        dropped: list[timedelta] = []
        setpoint_outdated = self._internal_setpoint_outdated(current, new_airco)
        for name in SERVICE_DATA_FIELDS:
            if getattr(new_airco, name) is not None:
                continue
            if setpoint_outdated and name in INTERNAL_SETPOINT_FIELDS:
                continue
            source = SERVICE_DATA_DERIVED_FROM.get(name)
            if source is not None and getattr(new_airco, source) is not None:
                # Segment arrived, value unusable: the raw field is set while the
                # converted one is not (SERVICE_DATA_DERIVED_FROM).
                continue
            code = SERVICE_DATA_CODE_BY_FIELD[name]
            if not self._device.foreign_activity:
                age = self._age_of(code, now)
                if age is None or age > self.expiry(code):
                    # Nothing fresh for too long - leave the field unset so
                    # the entity reports unknown rather than a value that
                    # stopped being true.
                    if getattr(current, name) is not None:
                        dropped.append(self.expiry(code))
                    continue
            setattr(new_airco, name, getattr(current, name))
        if dropped:
            self._note_expired(min(dropped))
        elif (
            self._last_response is None
            and self._last_request is not None
            and now - self._last_request > SERVICE_DATA_MAX_AGE
        ):
            # Before the first response there is nothing to lose yet; the
            # first request is the anchor then, so a module that never answers
            # is still reported, once, rather than silently leaving the sensors
            # unknown.
            self._note_expired(SERVICE_DATA_MAX_AGE)

    def _internal_setpoint_outdated(self, current: Aircon, new_airco: Aircon) -> bool:
        """Whether the carried internal setpoint no longer matches the unit.

        It belongs to one mode and one setpoint; compared with another it would
        read as a wrong compensation. Dropping it also makes the next request
        ask for it, whatever its interval says. A reading that arrived with
        the new state is the one that matches it.
        """
        if new_airco.InternalSetpointRaw is not None or (
            current.Operation,
            current.OperationMode,
            current.PresetTemp,
        ) == (new_airco.Operation, new_airco.OperationMode, new_airco.PresetTemp):
            return False
        if current.InternalSetpointRaw is not None:
            _LOGGER.debug(
                "[%s] mode or setpoint changed; reading the internal setpoint again",
                self._device.device_name,
            )
        self.mark_overdue(SERVICE_DATA_INTERNAL_SETPOINT)
        return True

    def _accept_real_humidity_30(self, new_airco: Aircon) -> None:
        """Show 30 % once the unit has proved it has a humidity sensor.

        A unit without the sensor answers a constant 30, so the parser turns
        30 into no value. A unit with one reads 30 too, in dry heating air,
        and that reading is real. Any other valid value tells the two apart;
        until one has arrived since setup, 30 stays unknown.
        """
        if new_airco.IndoorHumidity is not None:
            self._humidity_sensor_seen = True
        elif self._humidity_sensor_seen and new_airco.IndoorHumidityRaw == 30:
            new_airco.IndoorHumidity = 30

    def _note_expired(self, limit: timedelta) -> None:
        """Warn once, when the operation-data sensors actually go unknown.

        A refused request costs a cycle and nothing else, so it stays on debug:
        at roughly one an hour per unit it would otherwise be a permanent
        warning about a module behaviour no one can act on. Running out of
        values is the part a user can see, and it is worth exactly one line -
        with a matching one when they come back.

        Every occurrence measured so far coincided with network maintenance
        (a controller update, an access point restarting), not with anything
        the unit did, so the message points there rather than at the air
        conditioner.
        """
        if self._expired:
            return
        self._expired = True
        # Info, like its recovery: Home Assistant's rule for an outage is one
        # line when it starts and one when it ends, both at info.
        _LOGGER.info(
            "No operation data from [%s] for over %.0fs; its compressor, "
            "current, temperature and EEV sensors now report unknown. A "
            "network interruption is the usual cause - check whether other "
            "devices dropped out at the same time",
            self._device.device_name,
            limit.total_seconds(),
        )

    def _note_outdoor_readings(self, requested: tuple[int, ...]) -> None:
        """Pass the outdoor-unit readings just received on for grouping.

        Only when the request asked for all of them: a reading carried forward
        from an earlier answer would be compared as if it were current.
        """
        airco = self._device.airco
        if (
            airco is None
            or self._last_response is None
            or not OUTDOOR_UNIT_CODES.issubset(requested)
        ):
            return
        get_tracker(self._device.hass).note(
            self._device.entry_id,
            fingerprint_of(
                airco.CompressorFrequencyRaw,
                airco.OperatingCurrentRaw,
                airco.HotGasTempRaw,
                airco.OutdoorCoilRaw,
                airco.OutdoorTemp,
            ),
            self._last_response,
        )

    async def async_request(
        self,
        service_data_codes: tuple[int, ...],
        research_codes: tuple[int, ...] = (),
    ) -> None:
        """Ask the unit for operation-data segments.

        Offset from the poll and retried once if the unit refuses it (see
        SERVICE_DATA_REQUEST_OFFSET). Sends directly rather than through
        async_queue_command() so the refusal is visible here: a queued command
        is flushed by a detached task that deliberately swallows its errors.
        """
        during_pause = self.paused
        await asyncio.sleep(self.offset.total_seconds())
        # What the frame carries depends on the module: no set-bits at all
        # without the #329 quirk, a full command with it (see
        # RacParser.status_request_to_byte). Byte 5 goes out either way,
        # having no set-bit to leave out, which is how an active external
        # temperature override stays alive between commands - and what makes
        # this request a write in the strict sense, for which the backdated
        # timestamp below gives back part of the lock.
        if (
            self._device.status_request_carries_state
            and not await self._device.async_read_before_echo()
        ):
            return
        if not self._device.status_request_is_allowed():
            # Re-checked after the sleep, not only when the request was
            # scheduled: the offset is up to half a minute, and the unit going
            # off inside it is exactly the window this protects.
            _LOGGER.debug(
                "Skipping the operation-data request for [%s]: it is either "
                "not sent to this unit at all, or the unit is off and the "
                "request would carry that state back to it",
                self._device.device_name,
            )
            return
        params = {AirconCommands.ServiceDataStatusRequest: service_data_codes}
        timestamp_offset = -round(
            self._device.service_data_stamp_backdate().total_seconds()
        )
        # _carry_forward_service_data() moves this whenever a segment arrives,
        # so comparing it across the request says whether this one was answered
        # - which the state itself cannot, the previous reading being carried
        # forward into it.
        answered_before = self.last_response
        regular_codes = tuple(c for c in service_data_codes if c not in research_codes)
        # Judged before the request: its answer is what proves a new code.
        settled = not during_pause and self.is_settled(regular_codes, research_codes)
        for attempt in (1, 2):
            try:
                await self._device.set_airco(
                    params,
                    log_failure=False,
                    timestamp_offset=timestamp_offset,
                    is_status_request=True,
                    retry_when_locked=False,
                )
                if attempt > 1:
                    _LOGGER.debug("Service data request succeeded on retry")
                if regular_codes:
                    self.note_whether_anything_answered(answered_before)
                if research_codes and self._device.airco is not None:
                    self._device.research_data.note_answer(self._device.airco)
                # One record per request, after its segments were noted. A
                # request answered on the retry counts once, as answered: the
                # first attempt's refusal (HTTP-level, "too close to another
                # request") says nothing about the codes in it.
                self.note_request(service_data_codes, refused=False, settled=settled)
                if self.last_response != answered_before:
                    self._note_outdoor_readings(service_data_codes)
                self.note_offset_survived()
                self._note_request_answered(during_pause=during_pause)
                # Notify, but deliberately not through async_set_updated_data():
                # that resets the refresh timer, and this runs half a cycle
                # after the poll - every cycle - so it would push the next poll
                # to 90s and keep doing so, silently turning the documented
                # 60s cadence into something else. Listeners get the fresh
                # state (set_airco() has already stored it) without the
                # schedule moving.
                self._device.async_update_listeners()
                # Not an else block: the two handlers below are what decide
                # whether the loop runs again, and splitting the success path
                # away from them would put that decision in two places.
                return  # noqa: TRY300
            except WfRacWriteRefusedError as ex:  # noqa: PERF203
                # The unit's answer to a code it does not know - or a foreign
                # write lock, which the refusal limits allow for.
                unproven = self._holds_unproven(regular_codes, research_codes)
                if research_codes:
                    self._device.research_data.note_refused(research_codes)
                self.note_refused(regular_codes)
                # Only this refusal (result 11, the unit declining the content)
                # is evidence against a code; a refusal for timing that
                # survives the retry is not recorded.
                self.note_request(service_data_codes, refused=True, settled=settled)
                self._note_request_refused(during_pause=during_pause, unproven=unproven)
                # Someone else may hold the write lock. Unlike a user command
                # this is not worth contesting: give the cycle up immediately
                # rather than retrying into a lock we would only be renewing
                # for ourselves if we won it. set_airco()'s own wait-and-retry
                # is off for this call (retry_when_locked=False), or the
                # refusal would arrive here already contested.
                _LOGGER.debug(
                    "Service data request declined for [%s], skipping this cycle: %s",
                    self._device.device_name,
                    ex,
                )
                return
            except WfRacCommandError as ex:
                if attempt == 1:
                    # A refusal here is the module saying the request came too
                    # close to something else, which is exactly what the offset
                    # is for - so widen it, whether or not the retry gets
                    # through.
                    self.widen_offset()
                    _LOGGER.debug("Service data request refused (%s); retrying", ex)
                    await asyncio.sleep(SERVICE_DATA_RETRY_DELAY.total_seconds())
                    # A carrying frame writes the state it is built from, and
                    # the read before the first attempt is a delay older now:
                    # a change made at the unit in between would be undone.
                    # A failed read, or a unit that went off, ends the cycle
                    # like a lost connection does - the poll reports those.
                    if self._device.status_request_carries_state and (
                        not await self._device.async_read_before_echo()
                        or not self._device.status_request_is_allowed()
                    ):
                        return
                    continue
                self._note_request_refused(
                    during_pause=during_pause,
                    unproven=self._holds_unproven(regular_codes, research_codes),
                )
                # Debug, not a warning: the module refuses these requests
                # transiently and a single skipped cycle changes nothing the
                # user can see - the values survive their expiry. The
                # warning belongs where they actually expire, see
                # _note_service_data_expired().
                _LOGGER.debug(
                    "Service data request refused twice, skipping this cycle "
                    "for [%s]: %s",
                    self._device.device_name,
                    ex,
                )
            except (WfRacError, KeyError, TypeError, ValueError) as ex:
                # Unreachable or unparseable: the poll itself reports that, and
                # this request is an optional extra on top of it. Still logged:
                # with an external temperature source this request is what
                # carries the override, and a lost one shows up only as the
                # unit falling back to its own sensor.
                if _answer_was_lost(ex):
                    # A request the module took and then lost or garbled is
                    # how an overloaded unit shows it, long before it refuses
                    # one outright. It counts against the request size only:
                    # it names no code.
                    self._note_size(
                        len(service_data_codes), refused=True, settled=settled
                    )
                _LOGGER.debug(
                    "Service data request failed for [%s], skipping this cycle: %s: %s",
                    self._device.device_name,
                    type(ex.__cause__ or ex).__name__,
                    ex,
                )
                return
        # Entities keep their previous operation-data values on a skipped cycle
        # (see _carry_forward_service_data), so there is nothing to push here.
