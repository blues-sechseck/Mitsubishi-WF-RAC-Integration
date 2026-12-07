"""Which operation-data codes each poll asks for, and what a refusal costs.

The request is capped at a budget of segments; each code has an interval, the
most overdue due codes go first, research fills the slots left over, and a
code the unit does not know is suspended instead of taking the request down.
"""

import base64
from datetime import timedelta
import logging
from unittest.mock import AsyncMock

import pytest
from pywfrac import (
    SERVICE_DATA_BUDGET,
    SERVICE_DATA_CODES,
    SERVICE_DATA_COMPRESSOR_FREQ,
    SERVICE_DATA_DISCHARGE_SUPERHEAT_RAW,
    SERVICE_DATA_EEV_PULSES,
    SERVICE_DATA_HOT_GAS_TEMP,
    SERVICE_DATA_HOT_START,
    SERVICE_DATA_HUMIDITY,
    SERVICE_DATA_INDOOR_COIL_RAW,
    SERVICE_DATA_INTERNAL_SETPOINT,
    SERVICE_DATA_REFUSALS_TO_SUSPEND,
    SERVICE_DATA_RELAX_AFTER,
    SERVICE_DATA_SILENT_OPERATION,
    Aircon,
    AirconCommands,
    WfRacWriteRefusedError,
)

from custom_components.mitsubishi_wf_rac import (
    coordinator as coordinator_module,
    service_data as service_data_module,
)
from custom_components.mitsubishi_wf_rac.const import CONF_SERVICE_DATA_REQUESTS, DOMAIN
from custom_components.mitsubishi_wf_rac.service_data import (
    RESEARCH_CONTEXT,
    RESEARCH_SERVICE_DATA_CODES,
    SERVICE_DATA_INTERVALS,
    service_data_effective_interval,
    service_data_expiry,
    service_data_refused_issue_id,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

FAST = SERVICE_DATA_COMPRESSOR_FREQ  # 60 s
MEDIUM = SERVICE_DATA_HUMIDITY  # 120 s
SLOW = SERVICE_DATA_DISCHARGE_SUPERHEAT_RAW  # 300 s


def _read_ago(channel, code: int, seconds: float) -> None:
    channel._note_read(code, dt_util.utcnow() - timedelta(seconds=seconds))


def _read_before_send(channel, code: int, seconds: float) -> None:
    """Read `seconds` before the moment this poll's request goes out."""
    sent = dt_util.utcnow() + channel.offset
    channel._note_read(code, sent - timedelta(seconds=seconds))


def _prove(channel, *codes: int) -> None:
    for code in codes:
        channel._refusals.note_answered(code)


def _suspend(channel, code: int) -> None:
    # A refusal only counts once the unit has answered something.
    _prove(channel, SERVICE_DATA_SILENT_OPERATION)
    for _ in range(SERVICE_DATA_REFUSALS_TO_SUSPEND):
        channel.note_refused((code,))


# --- selection ---------------------------------------------------------------


def test_the_table_only_names_codes_the_parser_decodes():
    # 0x0C is decoded but not asked: the status bit shows the defrost.
    assert set(SERVICE_DATA_INTERVALS) == set(SERVICE_DATA_CODES) - {0x0C}


def test_most_overdue_ratio_goes_first_and_never_read_codes_lead(
    platform_device, monkeypatch
):
    monkeypatch.setattr(service_data_module, "SERVICE_DATA_BUDGET", 2)
    channel = platform_device.service_data
    _read_before_send(channel, FAST, 200)  # ratio 3.3
    _read_before_send(channel, MEDIUM, 300)  # ratio 2.5
    _read_before_send(channel, SLOW, 400)  # ratio 1.3
    _prove(channel, FAST, MEDIUM, SLOW, SERVICE_DATA_HOT_GAS_TEMP)
    codes = [FAST, MEDIUM, SLOW]

    assert channel.select(codes, None) == (FAST, MEDIUM)
    # A code never read is maximally overdue and beats them all.
    assert channel.select([*codes, SERVICE_DATA_HOT_GAS_TEMP], None) == (
        FAST,
        SERVICE_DATA_HOT_GAS_TEMP,
    )


def test_the_request_never_exceeds_the_budget(platform_device):
    channel = platform_device.service_data
    codes = list(range(0x20, 0x20 + SERVICE_DATA_BUDGET + 3))
    _prove(channel, *codes)

    chosen = channel.select(codes, platform_device.airco)

    assert len(chosen) == SERVICE_DATA_BUDGET
    assert chosen == tuple(sorted(codes[:SERVICE_DATA_BUDGET]))


def test_the_codes_left_out_of_a_full_request_lead_the_next(platform_device):
    channel = platform_device.service_data
    # None read yet. Defrost and hot start are held back by their conditions,
    # so they are not among the codes competing for the slots here.
    held_back = {SERVICE_DATA_HOT_START, SERVICE_DATA_INTERNAL_SETPOINT}
    codes = [c for c in SERVICE_DATA_INTERVALS if c not in held_back]
    assert len(codes) == SERVICE_DATA_BUDGET + 1
    _prove(channel, *codes)

    first = channel.select(codes, platform_device.airco)
    for code in first:
        _read_before_send(channel, code, 0)
    second = channel.select(codes, platform_device.airco)

    (left_out,) = set(codes) - set(first)
    assert left_out in second


def test_with_ten_or_fewer_due_codes_everything_goes_sorted(platform_device):
    channel = platform_device.service_data
    held_back = {SERVICE_DATA_HOT_START, SERVICE_DATA_INTERNAL_SETPOINT}
    codes = sorted(c for c in SERVICE_DATA_CODES if c not in held_back)[
        :SERVICE_DATA_BUDGET
    ]

    assert channel.select(reversed(codes), platform_device.airco) == tuple(codes)


@pytest.mark.parametrize(
    ("code", "age", "due"),
    [
        # A 60 s code read at the previous poll is a few seconds off 60 s old,
        # either way; it must be asked every poll, not every second one.
        (FAST, 56, True),
        (FAST, 64, True),
        (FAST, 31, True),
        (FAST, 29, False),
        (MEDIUM, 61, False),
        (MEDIUM, 91, True),
        (SLOW, 240, False),
        (SLOW, 271, True),
    ],
)
def test_a_code_is_due_within_half_a_poll_of_its_interval(
    platform_device, code, age, due
):
    channel = platform_device.service_data
    _read_before_send(channel, code, age)
    _prove(channel, code)

    assert (code in channel.select([code], platform_device.airco)) is due


@pytest.mark.parametrize("offset", [5, 25, 30])
def test_a_fast_code_rides_every_poll_whatever_the_offset(platform_device, offset):
    channel = platform_device.service_data
    channel._offset = timedelta(seconds=offset)
    _prove(channel, FAST)
    # Answered two seconds after the previous request, which went out the
    # offset after the previous poll; this poll is a minute after that one.
    channel._note_read(
        FAST,
        dt_util.utcnow()
        - timedelta(seconds=60)
        + channel.offset
        + timedelta(seconds=2),
    )

    assert channel.select([FAST], platform_device.airco) == (FAST,)


def test_slow_codes_ride_every_second_and_fifth_poll(platform_device):
    channel = platform_device.service_data
    codes = [FAST, MEDIUM, SLOW]
    _prove(channel, *codes)
    for code in codes:
        _read_before_send(channel, code, 0)

    asked: dict[int, int] = dict.fromkeys(codes, 0)
    for poll in range(1, 11):
        # Each poll lands a minute after the last, give or take a few seconds.
        gap = 60 + (3 if poll % 2 else -3)
        for code in codes:
            channel._read[code] -= timedelta(seconds=gap)
        for code in channel.select(codes, platform_device.airco):
            asked[code] += 1
            _read_before_send(channel, code, 0)

    assert asked == {FAST: 10, MEDIUM: 5, SLOW: 2}


def test_an_overdue_mark_beats_the_interval_until_the_code_is_read(platform_device):
    channel = platform_device.service_data
    _read_ago(channel, SERVICE_DATA_SILENT_OPERATION, 1)
    _prove(channel, SERVICE_DATA_SILENT_OPERATION)
    assert channel.select([SERVICE_DATA_SILENT_OPERATION], None) == ()

    channel.mark_overdue(SERVICE_DATA_SILENT_OPERATION)
    assert channel.select([SERVICE_DATA_SILENT_OPERATION], None) == (
        SERVICE_DATA_SILENT_OPERATION,
    )

    _read_ago(channel, SERVICE_DATA_SILENT_OPERATION, 0)
    assert channel.select([SERVICE_DATA_SILENT_OPERATION], None) == ()


def test_a_condition_can_hold_a_code_back(platform_device, monkeypatch):
    monkeypatch.setitem(
        service_data_module.SERVICE_DATA_ONLY_WHEN,
        SERVICE_DATA_EEV_PULSES,
        lambda _: False,
    )
    channel = platform_device.service_data

    assert channel.select([SERVICE_DATA_EEV_PULSES, FAST], None) == (FAST,)


# --- override carrier --------------------------------------------------------


def test_a_carrier_is_chosen_when_nothing_is_due(platform_device):
    channel = platform_device.service_data
    _read_before_send(channel, SERVICE_DATA_INDOOR_COIL_RAW, 1)
    _prove(channel, SERVICE_DATA_INDOOR_COIL_RAW)

    codes = [SERVICE_DATA_INDOOR_COIL_RAW]
    assert channel.select(codes, None) == ()
    assert channel.select(codes, None, need_frame=True) == (
        SERVICE_DATA_INDOOR_COIL_RAW,
    )


def test_a_suspended_carrier_still_rides_when_the_override_needs_a_frame(
    platform_device,
):
    channel = platform_device.service_data
    _suspend(channel, SERVICE_DATA_INDOOR_COIL_RAW)

    assert channel.select([SERVICE_DATA_INDOOR_COIL_RAW], None) == ()
    assert channel.select([SERVICE_DATA_INDOOR_COIL_RAW], None, need_frame=True) == (
        SERVICE_DATA_INDOOR_COIL_RAW,
    )


# --- the request as the coordinator builds it ---------------------------------


@pytest.fixture
def requests(platform_device, monkeypatch):
    """Cycle driver: every poll is due and set_airco answers like a unit would."""
    monkeypatch.setattr(
        service_data_module, "SERVICE_DATA_REQUEST_OFFSET", timedelta(milliseconds=1)
    )
    monkeypatch.setattr(
        service_data_module, "SERVICE_DATA_OFFSET_MIN", timedelta(milliseconds=1)
    )
    monkeypatch.setattr(platform_device.service_data, "due", lambda: True)
    refuse: set[int] = set()

    async def answer(params, **_kwargs):
        codes = params[AirconCommands.ServiceDataStatusRequest]
        if refuse & set(codes):
            raise WfRacWriteRefusedError("result 11")
        for code in codes:
            platform_device.service_data._note_read(code, dt_util.utcnow())
        platform_device.service_data._last_response = dt_util.utcnow()

    platform_device.set_airco = AsyncMock(side_effect=answer)

    async def run(count: int) -> list[tuple[int, ...]]:
        sent = []
        for _ in range(count):
            platform_device.maybe_request_service_data()
            task = platform_device.service_data.task
            if task is not None:
                await task
            call = platform_device.set_airco.await_args
            sent.append(
                call.args[0][AirconCommands.ServiceDataStatusRequest] if call else ()
            )
            platform_device.set_airco.reset_mock()
            # The next poll is a minute on.
            for code in platform_device.service_data._read:
                platform_device.service_data._read[code] -= timedelta(seconds=60)
        return sent

    run.refuse = refuse
    return run


async def test_research_fills_the_free_slots_and_no_regular_cycle_is_lost(
    platform_device, monkeypatch, requests
):
    monkeypatch.setattr(
        platform_device,
        "async_contexts",
        lambda: {SERVICE_DATA_COMPRESSOR_FREQ, RESEARCH_CONTEXT},
    )
    _prove(platform_device.service_data, SERVICE_DATA_COMPRESSOR_FREQ)
    for code in RESEARCH_SERVICE_DATA_CODES:
        platform_device.research_data.states[code] = "ok"

    sent = await requests(6)

    assert all(request[0] == SERVICE_DATA_COMPRESSOR_FREQ for request in sent)
    assert all(len(request) == SERVICE_DATA_BUDGET for request in sent)
    assert len({code for request in sent for code in request[1:]}) > SERVICE_DATA_BUDGET


async def test_an_untested_research_code_waits_for_proven_regular_codes(
    platform_device, monkeypatch, requests
):
    monkeypatch.setattr(
        platform_device,
        "async_contexts",
        lambda: {SERVICE_DATA_COMPRESSOR_FREQ, RESEARCH_CONTEXT},
    )

    # The coil reading the climate entity rides along is not the suspect here.
    _prove(platform_device.service_data, SERVICE_DATA_INDOOR_COIL_RAW)

    sent = await requests(2)

    # First the regular codes, until the unit has answered them...
    assert sent[0] == (SERVICE_DATA_COMPRESSOR_FREQ, SERVICE_DATA_INDOOR_COIL_RAW)
    # ...then one untested research code beside them, a single suspect.
    assert sent[1] == (
        SERVICE_DATA_COMPRESSOR_FREQ,
        SERVICE_DATA_INDOOR_COIL_RAW,
        RESEARCH_SERVICE_DATA_CODES[0],
    )


async def test_a_code_the_unit_refuses_no_longer_takes_the_request_down(
    platform_device, monkeypatch, requests, caplog
):
    caplog.set_level(logging.DEBUG, logger=service_data_module.__name__)
    monkeypatch.setattr(
        platform_device,
        "async_contexts",
        lambda: {SERVICE_DATA_COMPRESSOR_FREQ, SERVICE_DATA_HUMIDITY},
    )
    requests.refuse.add(SERVICE_DATA_HUMIDITY)
    _prove(platform_device.service_data, SERVICE_DATA_INDOOR_COIL_RAW)

    sent = await requests(6)

    regular = (SERVICE_DATA_COMPRESSOR_FREQ, SERVICE_DATA_INDOOR_COIL_RAW)
    assert sent[0] == (*regular, SERVICE_DATA_HUMIDITY)
    # Both are suspects after the shared refusal and go one at a time.
    assert sent[1] == regular
    assert sent[-1] == regular
    assert platform_device.service_data._refusals.is_suspended(SERVICE_DATA_HUMIDITY)
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]
    assert any("0xAD" in r.message for r in caplog.records)
    # The readable sensor kept reading throughout.
    assert not platform_device.service_data.has_unproven([SERVICE_DATA_COMPRESSOR_FREQ])


async def test_an_armed_override_keeps_a_code_in_every_poll(
    platform_device, monkeypatch, requests
):
    monkeypatch.setattr(
        platform_device, "async_contexts", lambda: {SERVICE_DATA_INDOOR_COIL_RAW}
    )
    platform_device.external_temperature._override = 22.0
    _prove(platform_device.service_data, SERVICE_DATA_INDOOR_COIL_RAW)

    # The reading is brand new each time - nothing is due by interval.
    sent = []
    for _ in range(3):
        platform_device.service_data._note_read(
            SERVICE_DATA_INDOOR_COIL_RAW, dt_util.utcnow()
        )
        sent += await requests(1)
        platform_device.service_data._note_read(
            SERVICE_DATA_INDOOR_COIL_RAW, dt_util.utcnow()
        )

    # Which code carries the frame is the unit's most overdue one - the
    # piggyback dependency may be it - but one always does.
    assert [len(codes) for codes in sent] == [1] * 3


async def test_without_an_override_nothing_due_sends_nothing(
    platform_device, monkeypatch, requests
):
    monkeypatch.setattr(
        platform_device, "async_contexts", lambda: {SERVICE_DATA_INDOOR_COIL_RAW}
    )
    _prove(platform_device.service_data, SERVICE_DATA_INDOOR_COIL_RAW)
    platform_device.service_data._note_read(
        SERVICE_DATA_INDOOR_COIL_RAW, dt_util.utcnow()
    )

    platform_device.maybe_request_service_data()

    platform_device.set_airco.assert_not_awaited()


# --- refusal bookkeeping -----------------------------------------------------
# The rules themselves are pywfrac's (ServiceDataRefusals); what is left here
# is that the channel feeds it and honours what it says.


def test_a_code_refused_alone_twice_is_no_longer_selected(platform_device, caplog):
    caplog.set_level(logging.DEBUG, logger=service_data_module.__name__)
    channel = platform_device.service_data
    _prove(channel, FAST)

    channel.note_refused((FAST, MEDIUM))
    channel.note_refused((FAST, MEDIUM))

    assert channel.select([FAST, MEDIUM], None) == (FAST,)
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]
    assert any("0xad" in r.message.lower() for r in caplog.records)


def test_an_answer_lifts_a_suspension(platform_device):
    channel = platform_device.service_data
    _suspend(channel, MEDIUM)

    answer = Aircon()
    answer.ServiceDataRaw[MEDIUM] = (0x10, 0x01, 0xFF)
    channel.carry_forward(answer)

    assert not channel._refusals.is_suspended(MEDIUM)
    assert not channel.has_unproven([MEDIUM])


# --- per-code expiry ---------------------------------------------------------


def test_the_expiry_is_three_intervals_of_the_code_plus_the_refusal_hold():
    assert service_data_expiry(FAST) == timedelta(seconds=480)
    assert service_data_expiry(MEDIUM) == timedelta(seconds=660)
    assert service_data_expiry(SLOW) == timedelta(seconds=1200)
    assert service_data_expiry(0x20) == service_data_module.SERVICE_DATA_MAX_AGE


async def test_a_slow_code_survives_the_age_that_expires_a_fast_one(platform_device):
    channel = platform_device.service_data
    platform_device._airco.CompressorFrequency = 40.0
    platform_device._airco.DischargeSuperheatRaw = 12
    past_fast = service_data_expiry(FAST).total_seconds() + 1
    _read_ago(channel, FAST, past_fast)
    _read_ago(channel, SLOW, past_fast)

    new_airco = Aircon()
    channel.carry_forward(new_airco)

    assert new_airco.CompressorFrequency is None
    assert new_airco.DischargeSuperheatRaw == 12


async def test_a_slow_code_expires_after_three_of_its_own_intervals_and_the_hold(
    platform_device,
):
    channel = platform_device.service_data
    platform_device._airco.DischargeSuperheatRaw = 12
    _read_ago(channel, SLOW, service_data_expiry(SLOW).total_seconds() + 1)

    new_airco = Aircon()
    channel.carry_forward(new_airco)

    assert new_airco.DischargeSuperheatRaw is None
    assert channel._expired is True


async def test_a_fresh_code_does_not_keep_the_others_alive(platform_device):
    channel = platform_device.service_data
    platform_device._airco.CompressorFrequency = 40.0
    platform_device._airco.HotGasTemp = 50.0
    stale = service_data_expiry(FAST).total_seconds() + 1
    _read_ago(channel, FAST, stale)
    _read_ago(channel, service_data_module.SERVICE_DATA_HOT_GAS_TEMP, stale)

    new_airco = Aircon()
    new_airco.OperatingCurrent = 1.0  # a different code arrived
    channel.carry_forward(new_airco)

    assert new_airco.CompressorFrequency is None
    assert new_airco.HotGasTemp is None


# --- stretch: a code the unit refuses more often is asked less often ---------


def _stretch(channel, code: int, factor: int) -> None:
    """Drive the unit's record until `code` is stretched to `factor`."""
    other = SERVICE_DATA_SILENT_OPERATION
    _prove(channel, code, other)
    for i in range(2000):
        if channel._refusals.stretch(code) >= factor:
            return
        channel.note_request((code, other), refused=i % 4 == 0)
        channel.note_request((other,), refused=False)
    raise AssertionError("stretch not reached")


def test_the_effective_interval_is_capped_per_code():
    assert service_data_effective_interval(FAST) == timedelta(seconds=60)
    assert service_data_effective_interval(FAST, 2) == timedelta(seconds=120)
    assert service_data_effective_interval(FAST, 8) == timedelta(seconds=240)
    assert service_data_effective_interval(SLOW, 8) == timedelta(minutes=10)
    hot = SERVICE_DATA_HOT_START
    assert service_data_effective_interval(hot, 8) == timedelta(seconds=120)


def test_a_stretched_code_is_asked_less_often(platform_device):
    channel = platform_device.service_data
    _stretch(channel, FAST, 4)
    assert channel.interval(FAST) == timedelta(seconds=240)
    _read_before_send(channel, FAST, 100)
    assert FAST not in channel.select([FAST], platform_device.airco)
    _read_before_send(channel, FAST, 221)
    assert FAST in channel.select([FAST], platform_device.airco)


def test_a_hot_start_is_never_asked_less_often_than_every_two_minutes(
    platform_device, monkeypatch
):
    monkeypatch.setattr(service_data_module, "SERVICE_DATA_ONLY_WHEN", {})
    channel = platform_device.service_data
    hot = SERVICE_DATA_HOT_START
    _stretch(channel, hot, 8)
    assert channel.interval(hot) == timedelta(seconds=120)
    _read_before_send(channel, hot, 40)
    assert hot not in channel.select([hot], None)
    _read_before_send(channel, hot, 121)
    assert hot in channel.select([hot], None)


async def test_the_expiry_follows_the_stretch(platform_device):
    channel = platform_device.service_data
    _stretch(channel, FAST, 4)
    assert channel.expiry(FAST) == service_data_expiry(FAST, 4)
    assert channel.expiry(FAST) > service_data_expiry(FAST)
    platform_device._airco.CompressorFrequency = 40.0
    _read_ago(channel, FAST, service_data_expiry(FAST).total_seconds() + 1)

    new_airco = Aircon()
    channel.carry_forward(new_airco)

    assert new_airco.CompressorFrequency == 40.0


def test_a_clean_run_brings_the_interval_back(platform_device):
    channel = platform_device.service_data
    _stretch(channel, FAST, 4)
    for _ in range(SERVICE_DATA_RELAX_AFTER * 2):
        channel.note_request((FAST, SERVICE_DATA_SILENT_OPERATION), refused=False)
    assert channel.interval(FAST) == timedelta(seconds=60)


def test_the_stretch_summary_names_the_code_and_its_interval(platform_device):
    channel = platform_device.service_data
    _stretch(channel, FAST, 2)
    summary = channel.stretch_summary()[f"0x{FAST:02X}"]
    assert summary["factor"] >= 2
    assert summary["interval_seconds"] == channel.interval(FAST).total_seconds()


async def test_a_refused_request_is_recorded_once(platform_device):
    channel = platform_device.service_data
    _prove(channel, SERVICE_DATA_SILENT_OPERATION)
    channel.note_request((FAST,), refused=True)
    assert channel._refusals.stretch_summary()[FAST].requests == 1


# --- silent operation -------------------------------------------------------


async def test_an_unconfirmed_silent_switch_is_read_again_at_the_next_poll(
    platform_device, monkeypatch
):
    monkeypatch.setattr(coordinator_module, "SILENT_OPERATION_READBACK_DELAY", 0)
    stat = base64.b64encode(bytes(21 + 18 + 1 + 4 + 2)).decode()
    platform_device._api.send_airco_command = AsyncMock(return_value=stat)

    with pytest.raises(Exception, match="."):
        await platform_device.async_set_silent_operation(True)

    assert SERVICE_DATA_SILENT_OPERATION in platform_device.service_data._overdue


# --- the circuit breaker ------------------------------------------------------


class _Clock:
    """Wall time the breaker reads; asyncio's own clock keeps running."""

    def __init__(self) -> None:
        self.now = dt_util.utcnow()

    def tick(self, by: timedelta) -> None:
        self.now += by


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(dt_util, "utcnow", lambda: fake.now)
    return fake


@pytest.fixture
def breaker(platform_device, monkeypatch, requests, clock):
    """A unit that has answered before, subscribed to one fast code."""
    monkeypatch.setattr(platform_device, "async_contexts", lambda: {FAST})
    _prove(platform_device.service_data, FAST, SERVICE_DATA_INDOOR_COIL_RAW)
    platform_device.service_data._last_response = dt_util.utcnow()
    return platform_device.service_data


def _issue(platform_device):
    return ir.async_get(platform_device.hass).async_get_issue(
        DOMAIN, service_data_refused_issue_id(platform_device.entry_id)
    )


async def test_a_refused_full_request_is_followed_by_a_probe_at_the_normal_cadence(
    breaker, platform_device, requests
):
    """Without an external temperature source nothing else would send a frame
    after a refusal; the probe is what finds out the unit answers again."""
    assert not platform_device.external_temperature.needs_frame
    requests.refuse.add(FAST)

    assert await requests(1) == [(FAST, SERVICE_DATA_INDOOR_COIL_RAW)]
    assert breaker.probing
    assert await requests(1) == [(SERVICE_DATA_INDOOR_COIL_RAW,)]
    assert breaker.breaker_state()["consecutive_refusals"] == 1


async def test_an_answered_probe_is_followed_by_the_full_request(breaker, requests):
    """The streak survives the probe: only an answered full request clears it,
    or a unit refusing every full request would never be locked out."""
    requests.refuse.add(FAST)
    await requests(1)

    assert await requests(1) == [(SERVICE_DATA_INDOOR_COIL_RAW,)]
    assert not breaker.probing
    assert breaker.breaker_state()["consecutive_refusals"] == 1
    assert breaker.breaker_state()["probe_refusals"] == 0

    requests.refuse.clear()
    assert await requests(1) == [(FAST, SERVICE_DATA_INDOOR_COIL_RAW)]
    assert breaker.breaker_state()["consecutive_refusals"] == 0
    assert not breaker.probing


async def test_a_unit_that_answers_probes_but_refuses_full_requests_is_locked_out(
    breaker, platform_device, requests
):
    """Probes alone must not keep the unit busy forever with requests that are
    turned down every time."""
    requests.refuse.add(FAST)

    for _ in range(service_data_module.SERVICE_DATA_LOCKOUT_REFUSALS - 1):
        assert await requests(1) == [(FAST, SERVICE_DATA_INDOOR_COIL_RAW)]
        assert await requests(1) == [(SERVICE_DATA_INDOOR_COIL_RAW,)]
        assert not breaker.locked_out
        assert _issue(platform_device) is None
    await requests(1)

    assert breaker.locked_out
    assert _issue(platform_device) is not None
    assert await requests(2) == [(), ()]


async def test_thirty_refused_probes_lock_the_unit_out_until_the_hour_is_up(
    breaker, platform_device, requests, clock
):
    """A unit that refuses even the minimal request is left alone for an hour,
    then asked with the full request again; an answer clears the repair."""
    requests.refuse.update({FAST, SERVICE_DATA_INDOOR_COIL_RAW})
    await requests(1)
    for _ in range(service_data_module.SERVICE_DATA_LOCKOUT_PROBES - 1):
        assert await requests(1) == [(SERVICE_DATA_INDOOR_COIL_RAW,)]
        assert not breaker.locked_out
        assert _issue(platform_device) is None
    await requests(1)

    assert breaker.locked_out
    issue = _issue(platform_device)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "service_data_refused"
    assert issue.data == {"entry_id": platform_device.entry_id}
    assert await requests(3) == [(), (), ()]

    requests.refuse.clear()
    clock.tick(timedelta(minutes=60, seconds=1))
    assert not breaker.locked_out
    assert await requests(1) == [(FAST, SERVICE_DATA_INDOOR_COIL_RAW)]
    assert _issue(platform_device) is None
    assert breaker.breaker_state()["locked_until"] is None
    assert breaker.breaker_state()["consecutive_refusals"] == 0


async def test_a_refused_request_after_the_lockout_locks_out_again_quietly(
    breaker, platform_device, requests, clock, caplog
):
    """The user is told once; a lock-out that merely continues is not news."""
    requests.refuse.update({FAST, SERVICE_DATA_INDOOR_COIL_RAW})
    await requests(1)
    await requests(service_data_module.SERVICE_DATA_LOCKOUT_PROBES)
    assert breaker.locked_out
    caplog.clear()

    clock.tick(timedelta(minutes=60, seconds=1))
    assert await requests(1) == [(FAST, SERVICE_DATA_INDOOR_COIL_RAW)]

    assert breaker.locked_out
    assert breaker._locked_until - dt_util.utcnow() == timedelta(minutes=60)
    assert "asked only once an hour" not in caplog.text
    assert await requests(1) == [()]


async def test_the_carrier_alone_goes_out_during_a_lockout_and_ends_nothing(
    armed, breaker, platform_device, requests, clock
):
    """The override keeps its carrier, but an answer to it says nothing about
    the full request."""
    requests.refuse.add(FAST)
    for _ in range(service_data_module.SERVICE_DATA_LOCKOUT_REFUSALS):
        await requests(1)
        await requests(1)
    assert breaker.locked_out
    requests.refuse.clear()

    assert await requests(3) == [(SERVICE_DATA_INDOOR_COIL_RAW,)] * 3
    assert breaker.locked_out
    assert _issue(platform_device) is not None
    assert not armed.suspended


async def test_no_probe_goes_out_without_a_source_during_a_lockout(breaker, requests):
    requests.refuse.update({FAST, SERVICE_DATA_INDOOR_COIL_RAW})
    await requests(1)
    await requests(service_data_module.SERVICE_DATA_LOCKOUT_PROBES)

    assert breaker.locked_out
    assert await requests(2) == [(), ()]


async def test_the_override_is_released_after_the_third_refused_probe_and_resumed(
    armed, breaker, requests
):
    """Regulating on a value that cannot be refreshed is worse than handing
    the unit back to its own sensor."""
    requests.refuse.update({FAST, SERVICE_DATA_INDOOR_COIL_RAW})
    await requests(1)
    for _ in range(service_data_module.SERVICE_DATA_SUSPEND_AFTER_PROBES - 1):
        await requests(1)
        assert not armed.suspended
    await requests(1)

    assert armed.suspended
    assert armed.wire_value is None
    assert breaker.breaker_state()["override_released"] is True
    assert not breaker.locked_out

    requests.refuse.clear()
    assert await requests(1) == [(SERVICE_DATA_INDOOR_COIL_RAW,)]
    assert not armed.suspended
    assert armed.wire_value == 22.0
    assert breaker.breaker_state()["probe_refusals"] == 0


async def test_a_cluster_of_refusals_followed_by_an_answer_shows_no_gap(
    breaker, platform_device, requests
):
    """A unit that refuses a few times in a row and answers again must not
    blank its sensors meanwhile."""
    platform_device._airco.CompressorFrequency = 40.0
    _read_ago(breaker, FAST, 61)
    requests.refuse.add(FAST)
    await requests(1)
    requests.refuse.update({SERVICE_DATA_INDOOR_COIL_RAW})
    await requests(3)

    new_airco = Aircon()
    breaker.carry_forward(new_airco)
    assert new_airco.CompressorFrequency == 40.0
    assert not breaker._expired

    requests.refuse.clear()
    await requests(1)
    assert await requests(1) == [(FAST, SERVICE_DATA_INDOOR_COIL_RAW)]
    assert breaker.breaker_state()["consecutive_refusals"] == 0
    assert not breaker.locked_out


async def test_refusals_before_the_first_answer_do_not_start_probing(
    platform_device, monkeypatch, requests
):
    monkeypatch.setattr(platform_device, "async_contexts", lambda: {FAST})
    platform_device.service_data._refusals.note_answered(FAST)
    requests.refuse.add(FAST)

    await requests(2)

    assert not platform_device.service_data.probing
    assert not platform_device.service_data.locked_out


async def test_a_refusal_of_a_code_never_answered_does_not_start_probing(
    breaker, monkeypatch, platform_device, requests
):
    monkeypatch.setattr(platform_device, "async_contexts", lambda: {FAST, MEDIUM})
    requests.refuse.add(MEDIUM)

    await requests(1)

    assert not breaker.probing


@pytest.fixture
def armed(platform_device, monkeypatch, breaker):
    """The same unit with an override riding on the indoor coil segment."""
    monkeypatch.setattr(
        platform_device,
        "async_contexts",
        lambda: {FAST, SERVICE_DATA_INDOOR_COIL_RAW},
    )
    platform_device.external_temperature._override = 22.0
    return platform_device.external_temperature


async def test_a_refused_carrier_releases_the_override_until_answered(
    armed, breaker, requests, clock
):
    requests.refuse.update({FAST, SERVICE_DATA_INDOOR_COIL_RAW})
    await requests(1)
    for _ in range(service_data_module.SERVICE_DATA_SUSPEND_AFTER_PROBES):
        assert await requests(1) == [(SERVICE_DATA_INDOOR_COIL_RAW,)]
    assert armed.suspended
    assert armed.wire_value is None
    assert not armed.needs_frame
    assert armed.override == 22.0
    assert breaker.breaker_state()["override_released"] is True

    requests.refuse.clear()
    await requests(1)

    assert not armed.suspended
    assert armed.wire_value == 22.0
    assert breaker.breaker_state()["probe_refusals"] == 0


async def test_the_option_off_stops_every_request_and_hands_the_unit_back(
    armed, breaker, platform_device, requests
):
    assert await requests(1) == [(FAST, SERVICE_DATA_INDOOR_COIL_RAW)]
    assert armed.wire_value == 22.0

    platform_device.hass.config_entries.async_update_entry(
        platform_device.config_entry, options={CONF_SERVICE_DATA_REQUESTS: False}
    )

    assert await requests(2) == [(), ()]
    assert not platform_device.service_data_supported
    assert armed.blocked
    assert armed.wire_value is None
    assert not armed.needs_frame


async def test_the_option_back_on_resumes_requests(
    breaker, platform_device, requests, clock
):
    """The reload that saving the options causes builds the channel afresh, so
    the breaker starts at zero; what is checked here is that requests flow."""
    entry = platform_device.config_entry
    platform_device.hass.config_entries.async_update_entry(
        entry, options={CONF_SERVICE_DATA_REQUESTS: False}
    )
    assert await requests(1) == [()]

    platform_device.hass.config_entries.async_update_entry(
        entry, options={CONF_SERVICE_DATA_REQUESTS: True}
    )
    fresh = service_data_module.ServiceDataChannel(platform_device)
    platform_device.service_data = fresh
    fresh._last_response = dt_util.utcnow()
    _prove(fresh, FAST, SERVICE_DATA_INDOOR_COIL_RAW)

    assert fresh.breaker_state()["consecutive_refusals"] == 0
    assert platform_device.service_data_supported
    assert len((await requests(1))[0]) > 0
