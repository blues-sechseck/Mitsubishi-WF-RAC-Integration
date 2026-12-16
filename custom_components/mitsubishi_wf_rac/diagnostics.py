"""Diagnostics support for Mitsubishi WF-RAC."""

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

from . import MitsubishiWfRacConfigEntry
from .const import CONF_MEMBERS
from .outdoor import OutdoorUnit, is_outdoor_unit_entry, owner_entry
from .outdoor_group import get_tracker
from .sensor import is_prerelease_build

# These values let a third party identify or control a unit, so diagnostic
# downloads must remain safe to attach to public issue reports.
TO_REDACT = {"operator_id", "operatorId", "device_id", "airco_id", "host"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MitsubishiWfRacConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    if is_outdoor_unit_entry(entry):
        unit: OutdoorUnit = entry.runtime_data.unit  # type: ignore[attr-defined]
        # The whole system in one download: every member exactly as its own
        # entry would report it, so one report covers a multi-split.
        members: dict[str, Any] = {}
        for member_id in unit.members:
            member = hass.config_entries.async_get_entry(member_id)
            if member is None:
                members[member_id] = {"state": "removed"}
            elif getattr(member, "runtime_data", None) is None or (
                member.state is not ConfigEntryState.LOADED
            ):
                members[member_id] = {
                    "title": member.title,
                    "state": member.state.value,
                }
            else:
                members[member_id] = await _indoor_unit_diagnostics(hass, member)
        return async_redact_data(
            {
                "config_entry": {"version": entry.version},
                "outdoor_unit": unit.as_dict(),
                "members": members,
            },
            TO_REDACT,
        )
    return async_redact_data(await _indoor_unit_diagnostics(hass, entry), TO_REDACT)


def _outdoor_unit_block(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any] | None:
    """The outdoor unit an indoor unit is configured under, and its siblings."""
    owner = owner_entry(hass, entry.entry_id)
    if owner is None:
        return None
    siblings = (
        sibling.title
        for sibling_id in owner.data.get(CONF_MEMBERS, ())
        if sibling_id != entry.entry_id
        and (sibling := hass.config_entries.async_get_entry(sibling_id)) is not None
    )
    return {
        "title": owner.title,
        "entry_id": owner.entry_id,
        "siblings": list(siblings),
    }


def _outdoor_group_block(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Detected agreement of this unit's outdoor readings with the others'.

    Members of an outdoor unit no longer ask for these readings, so a verdict
    that involves one of them stops moving once it is assigned. Those are not
    listed as findings; the configured membership is named instead.
    """
    owner = owner_entry(hass, entry.entry_id)
    units: list[dict[str, Any]] = []
    for other_id, stats in get_tracker(hass).summary(entry.entry_id).items():
        other = hass.config_entries.async_get_entry(other_id)
        other_owner = owner_entry(hass, other_id)
        item: dict[str, Any] = {
            "title": other.title if other else "(removed)",
            "assigned": other_owner.title if other_owner else None,
        }
        if owner is None and other_owner is None:
            item.update(
                matches=stats.matches,
                mismatches=stats.mismatches,
                distinct_compressor_values=len(stats.frequencies),
                verdict=stats.verdict,
            )
        units.append(item)
    return {"assigned": owner.title if owner else None, "units": units}


async def _indoor_unit_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Diagnostics of one module entry, before redaction."""
    device = entry.runtime_data.device

    diagnostics = {
        "config_entry": {
            "data": dict(entry.data),
            "options": dict(entry.options),
            "version": entry.version,
        },
        "device": {
            "available": device.last_update_success,
            "connection_method": device.connection_method,
            # Branch and MCU too: version numbers only compare within one
            # branch, and the wireless number alone does not name it.
            "firmware": device.firmware,
            "wireless_firmware_version": device.wireless_firmware_version,
            "latest_wireless_firmware_version": (
                device.latest_wireless_firmware_version
            ),
            "firmware_update_available": device.firmware_update_available,
            "firmware_update_check_enabled": device.firmware_update_check_enabled,
            "num_accounts": device.num_accounts,
            # V2 firmware refuses writes in the old format with result 20;
            # this says which format the integration is using and whether it
            # only got there by trying the other one.
            "account_management": device.api.account_management_version.name,
            "account_management_fallback_used": (
                device.api.account_management_fallback_used
            ),
            "updated_by": device.updated_by,
            "account_expires": device.account_expires,
            # Polls an operation-data answer stood in for since setup.
            "polls_skipped": device.polls_skipped,
            "led_status": device.led_status,
            "auto_heating": device.auto_heating,
            "port": device.port,
            # Whether the setpoint shown is half a degree above the whole
            # degree the unit holds, the half being carried by the fed room
            # temperature.
            "half_step_active": device.external_temperature.half_step is not None,
        },
        # Refusals only reach the log at debug level, so this is where a
        # report shows whether the unit has been declining commands.
        "result_codes": device.result_codes,
        # Why operation data may be paused right now: the ladder step, when it
        # ends and how many requests in a row were refused.
        "service_data_breaker": device.service_data.breaker_state(),
        # Codes the unit refuses more often than the rest, and how far each
        # one's interval has been stretched because of it.
        "service_data_stretch": device.service_data.stretch_summary(),
        # How many codes one request may carry on this unit: learned from its
        # refusals, so a report says what the system tolerates.
        "service_data_budget": device.service_data.budget_summary(),
        # What this integration has asked of the unit since it was set up.
        "service_data_load": device.service_data.load_summary(),
        # Other units whose outdoor-unit readings agree with this one's, which
        # shows whether they hang on the same outdoor unit.
        "outdoor_group": _outdoor_group_block(hass, entry),
        "outdoor_unit": _outdoor_unit_block(hass, entry),
        "aircon": asdict(device.airco),
        # Kept across restarts: the raw frames around every detected defrost
        # and which signal fired, to check the detection against other units.
        "defrost_trace": device.defrost_trace.as_dict(),
    }
    if await is_prerelease_build(hass):
        diagnostics["research"] = {
            f"0x{code:02X}": {
                "state": state,
                "bytes": device.research_data.values.get(code),
                "seen": device.research_data.seen.get(code),
            }
            for code, state in device.research_data.states.items()
        }

    return diagnostics
