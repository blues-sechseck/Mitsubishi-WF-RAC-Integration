"""The WF-RAC sensor integration."""  # pylint: disable=invalid-name

from dataclasses import dataclass
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.typing import ConfigType

from .account_slots import registration_full_issue_id
from .card import async_announce_card, async_register_card
from .const import (
    CONF_AIRCO_ID,
    CONF_AVAILABILITY_CHECK,
    CONF_AVAILABILITY_RETRY_LIMIT,
    CONF_CARRY_POWER_STATE,
    CONF_CONNECTION_METHOD,
    CONF_FIRMWARE_UPDATE_CHECK,
    CONF_OPERATOR_ID,
    CONF_OVERSHOOT_COOL,
    CONF_OVERSHOOT_DRY,
    CONF_OVERSHOOT_HEAT,
    CONF_POWER_SENSOR,
    CONF_STATUS_REQUEST_MODE,
    DOMAIN,
    OVERSHOOT_MAX,
    STATUS_REQUEST_ECHO,
    STATUS_REQUEST_STOPPED,
    STATUS_REQUEST_STOPPED_LEGACY,
    STATUS_REQUEST_STRICT,
)
from .coordinator import AVAILABILITY_FAILURE_LIMIT_MIN, Device
from .defrost_trace import async_remove_stored_trace
from .deprecations import (
    async_delete_deprecated_entity_issues,
    async_schedule_deprecated_entity_issues,
)
from .foreign_writers import (
    report_status_request_unsupported,
    request_stops_unit_issue_id,
    status_request_unsupported_issue_id,
)
from .outdoor import (
    OutdoorUnit,
    async_release_members,
    is_outdoor_unit_entry,
    notify_indoor_unit_changed,
)
from .outdoor_discovery import async_setup_outdoor_discovery
from .outdoor_group import get_tracker
from .power_estimate import PowerEstimate
from .reduced_status import (
    async_remove_unsupported_entities,
    external_temperature_unsupported_issue_id,
    report_external_temperature_unsupported,
)
from .service_data import (
    async_remove_stored_size,
    service_data_refused_issue_id,
    service_data_unanswered_issue_id,
)
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]


# A shared outdoor unit talks to no module: readings, plus the button that
# resets its own energy total. Nothing here is ever sent to a module.
OUTDOOR_UNIT_PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR]


@dataclass
class MitsubishiWfRacData:
    """Class for storing runtime data."""

    device: Device


@dataclass
class OutdoorUnitData:
    """Runtime data of a shared outdoor unit's entry (see outdoor.py)."""

    unit: OutdoorUnit
    # Only with a power sensor in the options (power_estimate.py).
    estimate: PowerEstimate | None = None


type MitsubishiWfRacConfigEntry = ConfigEntry[MitsubishiWfRacData]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration's entity service actions.

    They live here rather than in the platforms so a config entry that fails
    to set up - an unreachable device at startup, say - doesn't take the
    actions down with it.
    """
    async_setup_services(hass)
    async_setup_outdoor_discovery(hass)
    await async_register_card(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entry."""

    if is_outdoor_unit_entry(entry):
        # Created at the current version and holding none of the keys the
        # steps below rewrite.
        return True

    if entry.version == 1:
        new_data = entry.data.copy()
        new_options = {
            CONF_HOST: new_data.pop(CONF_HOST),
            CONF_AVAILABILITY_CHECK: False,
            CONF_AVAILABILITY_RETRY_LIMIT: 3,
        }

        hass.config_entries.async_update_entry(
            entry, data=new_data, options=new_options, version=2
        )
    if entry.version == 2:
        # Nothing to change here any more; the v3 -> v4 step below clears
        # what this step once wrote.
        hass.config_entries.async_update_entry(entry, version=3)
    if entry.version == 3:
        new_options = dict(entry.options)
        new_options.pop("availability_retry", None)
        # The v1 -> v2 step above hard-set CONF_AVAILABILITY_CHECK to False at a
        # time when the flag was dead code (see create_device_from_entry), so
        # every entry predating v2 has been running with no retry tolerance at
        # all: one failed poll marks the device unavailable. The WF-RAC module
        # reassociates on its own roughly once an hour, which a 60s poll
        # interval turns into a visible outage. Turn the check on, and lift
        # limits below 2, which are equivalent to it being off (Device.
        # the tolerance needs limit-1 consecutive failures to ride out).
        new_options[CONF_AVAILABILITY_CHECK] = True
        if new_options.get(CONF_AVAILABILITY_RETRY_LIMIT, 3) < 2:
            new_options[CONF_AVAILABILITY_RETRY_LIMIT] = 3

        hass.config_entries.async_update_entry(entry, options=new_options, version=4)
    if entry.version == 4:
        # Drop the on/off toggle and put a floor under the retry limit. The
        # toggle was never a defensible choice - the module's hourly
        # reassociation makes some tolerance always right, and switching it off
        # was arithmetically identical to a limit of 1. Raising the limit is a
        # real choice on a weak link, so the number stays; only values below
        # AVAILABILITY_FAILURE_LIMIT_MIN are lifted, which is what the v3 -> v4
        # step above was already having to do by hand.
        new_options = dict(entry.options)
        new_options.pop(CONF_AVAILABILITY_CHECK, None)
        new_options[CONF_AVAILABILITY_RETRY_LIMIT] = max(
            AVAILABILITY_FAILURE_LIMIT_MIN,
            new_options.get(
                CONF_AVAILABILITY_RETRY_LIMIT, AVAILABILITY_FAILURE_LIMIT_MIN
            ),
        )

        hass.config_entries.async_update_entry(entry, options=new_options, version=5)
    if entry.version == 5:
        # Move the host back into entry.data, where connection-critical data
        # belongs. It has lived in options since v2 so the options dialog
        # could edit it, which the reconfigure flow does now - and options
        # was the wrong home for a second reason: the discovery helper that
        # refreshes a changed address (_abort_if_unique_id_configured with
        # updates=) only ever merges into entry.data, so a unit that moved to
        # a new IP had the refresh written to a key setup never reads, and
        # kept being polled at the old address.
        new_data = dict(entry.data)
        new_options = dict(entry.options)
        if CONF_HOST in new_options:
            new_data[CONF_HOST] = new_options.pop(CONF_HOST)

        hass.config_entries.async_update_entry(
            entry, data=new_data, options=new_options, version=6
        )
    if entry.version == 6:
        # Entries added by hand never got a unique id: the manual step checked
        # for a duplicate airco itself instead of registering one. Without it
        # zeroconf cannot recognise the entry, so a unit that moved was offered
        # as a new discovery and its address was never refreshed. The module
        # announces itself as <mac>.local and the airco id is that same MAC, so
        # this is the identity discovery already matches on - lower case,
        # because the two sides supply it in whatever case they read it.
        hass.config_entries.async_update_entry(
            entry, unique_id=entry.data[CONF_AIRCO_ID].lower(), version=7
        )
    if entry.version == 7:
        # The room temperature handed to the unit used to be encoded with the
        # SPI-bus projects' constant, which lands every value half a kelvin
        # warmer at the unit than the manufacturer's own table says - the
        # table the unit echoes the byte back through and the app displays
        # it with (#218). pywfrac now encodes through that table, so the same
        # figure in these fields would move the unit by half a kelvin on
        # upgrade. Shifting a stored figure by that constant keeps the byte
        # the unit receives identical: cooling and dry are subtracted from the
        # reading, heating is added, so the signs differ. A field left at 0
        # stays at 0 - it meant "hand the unit the reading as it is", and that
        # is now the reading the unit was always meant to get. The result is
        # kept on the 0.25 K grid and inside the field's range.
        new_options = dict(entry.options)
        for key, shift in (
            (CONF_OVERSHOOT_COOL, -0.5),
            (CONF_OVERSHOOT_DRY, -0.5),
            (CONF_OVERSHOOT_HEAT, 0.5),
        ):
            value = new_options.get(key)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and value
            ):
                shifted = round((value + shift) * 4) / 4
                new_options[key] = max(-OVERSHOOT_MAX, min(OVERSHOOT_MAX, shifted))

        hass.config_entries.async_update_entry(entry, options=new_options, version=8)
    if entry.minor_version < 2:
        # Entity and device identities are built from the lower-cased airco id,
        # as every comparison elsewhere ignores its case; entry.data keeps the
        # id as reported because that is what the unit is sent. The climate entity is the unit itself and takes that id as its
        # unique id, as the entry does; entity_ids stay.
        raw_id: str = entry.data[CONF_AIRCO_ID]
        lower_id = raw_id.lower()
        old_climate_id = f"{DOMAIN}-{raw_id}-climate"
        registry = er.async_get(hass)

        @callback
        def _migrate_unique_id(
            entity_entry: er.RegistryEntry,
        ) -> dict[str, str] | None:
            if entity_entry.unique_id == old_climate_id:
                new_unique_id = lower_id
            elif raw_id != lower_id and raw_id in entity_entry.unique_id:
                new_unique_id = entity_entry.unique_id.replace(raw_id, lower_id)
            else:
                return None
            if new_unique_id == entity_entry.unique_id:
                return None
            # An id that is taken stays as it is: a collision would raise and
            # abort the whole migration.
            if registry.async_get_entity_id(
                entity_entry.domain, entity_entry.platform, new_unique_id
            ):
                _LOGGER.warning(
                    "Not renaming [%s]: unique id [%s] is already in use",
                    entity_entry.entity_id,
                    new_unique_id,
                )
                return None
            return {"new_unique_id": new_unique_id}

        await er.async_migrate_entries(hass, entry.entry_id, _migrate_unique_id)

        if raw_id != lower_id:
            device_registry = dr.async_get(hass)
            old_identifier = (DOMAIN, raw_id)
            new_identifier = (DOMAIN, lower_id)
            device = device_registry.async_get_device(identifiers={old_identifier})
            if device is not None and entry.entry_id in device.config_entries:
                if device_registry.async_get_device(identifiers={new_identifier}):
                    _LOGGER.warning(
                        "Not renaming device [%s]: identifier [%s] is already in use",
                        device.id,
                        lower_id,
                    )
                else:
                    device_registry.async_update_device(
                        device.id,
                        new_identifiers=(device.identifiers - {old_identifier})
                        | {new_identifier},
                    )

        hass.config_entries.async_update_entry(entry, minor_version=2)

    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: MitsubishiWfRacConfigEntry
) -> bool:
    """Establish connection with mitsubishi-wf-rac."""
    if is_outdoor_unit_entry(entry):
        return await _async_setup_outdoor_unit(hass, entry)
    device: str = entry.data[CONF_HOST]
    if entry.data.get(CONF_STATUS_REQUEST_MODE) == STATUS_REQUEST_STOPPED_LEGACY:
        # Learned state, not configuration, so no entry version for it -
        # rewritten here so the diagnostics stop saying "silent".
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_STATUS_REQUEST_MODE: STATUS_REQUEST_STOPPED},
        )
    _device = await create_device_from_entry(entry, hass)
    # Before the first poll, so that its frames land after the stored ones.
    await _device.defrost_trace.async_load()
    await _device.service_data.async_load()

    # update() reports a failure in its return value rather than raising, so
    # an unreachable device gets HA's retry-with-backoff here.
    if not await _device.update():
        # No positional message: HomeAssistantError only renders the
        # translation when it is constructed without one.
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"device": device},
        )

    # Persist the discovered connection method (http/https) so we can skip
    # protocol discovery (and its potential extra round-trip) after the next
    # restart. Writing entry.data here is safe on its own: nothing listens for
    # entry updates any more, the options flow reloads itself instead.
    method = _device.connection_method
    if method and entry.data.get(CONF_CONNECTION_METHOD) != method:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CONNECTION_METHOD: method}
        )
        _LOGGER.debug(
            "Persisted connection method [%s] for device [%s]", method, device
        )

    entry.runtime_data = MitsubishiWfRacData(_device)

    async def _handle_stop(_event: Event) -> None:
        """Hand an armed external temperature override back on the way down.

        Only on Home Assistant stopping and on the entry being disabled or
        removed, deliberately not on every unload: an unload is also what a
        reload is, and saving the options reloads the entry - clearing the
        override there would put the unit back on its own sensor for a moment
        on every settings change. These are the cases where nothing of ours
        writes again, which is what leaves the value standing at the unit.
        """
        await _device.async_hand_back_room_sensor()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _handle_stop)
    )

    # Before the platforms: they leave these entities out, which would leave
    # whatever an earlier run registered behind as permanently unknown.
    if _device.reduced_status_block:
        async_remove_unsupported_entities(hass, entry.entry_id, _device.airco_id_lower)
    if _device.reduced_status_block and _device.external_temperature.source_configured:
        report_external_temperature_unsupported(
            hass, entry.entry_id, _device.device_name
        )
    else:
        ir.async_delete_issue(
            hass, DOMAIN, external_temperature_unsupported_issue_id(entry.entry_id)
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # After the platforms, so the device an outdoor unit links to exists.
    notify_indoor_unit_changed(hass, entry.entry_id, _device)

    entry.async_on_unload(
        async_schedule_deprecated_entity_issues(
            hass, entry.entry_id, _device.airco_id_lower
        )
    )

    if not _device.service_data_enabled:
        ir.async_delete_issue(
            hass, DOMAIN, service_data_refused_issue_id(entry.entry_id)
        )
    if (
        _device.status_request_mode == STATUS_REQUEST_STOPPED
        or not _device.service_data_enabled
    ):
        if _device.status_request_mode == STATUS_REQUEST_STOPPED and (
            _device.service_data_enabled
        ):
            # Raised again here because the repair was not persistent when it
            # was first raised, and an entry that learned this before the
            # change has none to show after its restart (#416). Not for a unit
            # the user switched off: the repair's wording is about the unit
            # changing its own settings.
            report_status_request_unsupported(hass, entry.entry_id, _device.device_name)
        if _device.external_temperature.source_configured:
            # The previous run may have left the source's last value standing
            # at the unit, and a blocked feed never sends it again. Once per
            # setup, after the first poll above has given the command its
            # state; the source keeps its value on our side.
            entry.async_create_background_task(
                hass,
                _device.async_hand_back_room_sensor(clear=False),
                f"{DOMAIN} hand back room sensor {entry.entry_id}",
            )

    entry.async_create_background_task(
        hass,
        _device.async_read_home_leave_mode_once(),
        f"{DOMAIN} home leave mode {entry.entry_id}",
    )

    return True


async def _async_setup_outdoor_unit(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a shared outdoor unit.

    Never not ready: its members may load later, or not at all, and it
    attaches to each as it comes up (SIGNAL_INDOOR_UNIT_CHANGED).
    """
    unit = OutdoorUnit(hass, entry)
    unit.async_start()
    estimate: PowerEstimate | None = None
    if entry.options.get(CONF_POWER_SENSOR):
        estimate = PowerEstimate(hass, unit, entry.options)
        estimate.async_start()
    entry.runtime_data = OutdoorUnitData(unit, estimate)
    await hass.config_entries.async_forward_entry_setups(entry, OUTDOOR_UNIT_PLATFORMS)
    await async_announce_card(hass)
    return True


async def create_device_from_entry(entry: ConfigEntry, hass: HomeAssistant) -> Device:
    """Build the coordinator for a config entry."""
    # A removed entry may never have migrated, leaving its host in options.
    device: str = entry.data.get(CONF_HOST) or entry.options[CONF_HOST]
    # The entry title, not a stored name: that is what Home Assistant's own
    # rename changes, and a name kept in entry.data would quietly ignore it.
    name: str = entry.title
    device_id: str = entry.data[CONF_DEVICE_ID]
    operator_id: str = entry.data[CONF_OPERATOR_ID]
    port: int = entry.data[CONF_PORT]
    airco_id: str = entry.data[CONF_AIRCO_ID]
    # Off unless the user explicitly opted in via the options flow - this is
    # the only outbound internet call in the integration (see
    # coordinator.py's _maybe_check_firmware_update()).
    firmware_update_check_enabled: bool = entry.options.get(
        CONF_FIRMWARE_UPDATE_CHECK, False
    )
    # Floored in Device itself, so an entry that predates the v4 -> v5
    # migration can't run with less tolerance than the module needs.
    availability_failure_limit: int = entry.options.get(
        CONF_AVAILABILITY_RETRY_LIMIT, AVAILABILITY_FAILURE_LIMIT_MIN
    )
    connection_method: str | None = entry.data.get(CONF_CONNECTION_METHOD)
    # Not migrated in async_migrate_entry: this is learned state, not
    # configuration, and an entry that has never met the fault simply has
    # neither key. The old one is honoured where it exists so a beta tester
    # who already paid for the discovery does not pay again.
    status_request_mode: str = entry.data.get(
        CONF_STATUS_REQUEST_MODE,
        STATUS_REQUEST_ECHO
        if entry.data.get(CONF_CARRY_POWER_STATE, False)
        else STATUS_REQUEST_STRICT,
    )
    return Device(
        hass,
        entry,
        name,
        device,
        port,
        device_id,
        operator_id,
        airco_id,
        availability_failure_limit=availability_failure_limit,
        firmware_update_check_enabled=firmware_update_check_enabled,
        connection_method=connection_method,
        status_request_mode=status_request_mode,
    )


async def async_unload_entry(
    hass: HomeAssistant, entry: MitsubishiWfRacConfigEntry
) -> bool:
    """Handle unload of entry."""

    if is_outdoor_unit_entry(entry):
        unloaded = await hass.config_entries.async_unload_platforms(
            entry, OUTDOOR_UNIT_PLATFORMS
        )
        data = getattr(entry, "runtime_data", None)
        if unloaded and isinstance(data, OutdoorUnitData):
            if data.estimate is not None:
                data.estimate.async_stop()
            data.unit.async_stop()
        if unloaded and entry.disabled_by is not None:
            # Disabled, not reloaded: nothing is coming back to read for
            # the members, so they get their copies back.
            async_release_members(hass, entry)
        return unloaded

    # Before the entities go: an outdoor unit reading from this module holds
    # listeners on its coordinator, which would keep it polling.
    notify_indoor_unit_changed(hass, entry.entry_id, None)

    # Unload entities for this entry/device.
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    # The coordinator can hold a listener of its own (the carrier for an armed
    # external temperature override), which would outlive the entry and keep
    # its refresh timer running. Only tear it down once the entities are
    # really gone: if unloading the platforms failed they stay loaded, and a
    # stopped coordinator would leave them on an entry that never updates
    # again. An entry whose setup never stored its runtime data has no
    # coordinator to shut down at all.
    if unload_ok and (data := getattr(entry, "runtime_data", None)) is not None:
        if entry.disabled_by is not None:
            # Disabling is the one unload that is not followed by a setup: see
            # _handle_stop() for why a reload must not do this.
            await data.device.async_hand_back_room_sensor()
        await data.device.async_shutdown()

    if unload_ok:
        get_tracker(hass).remove(entry.entry_id)
        _LOGGER.info("Unloaded entry for device [%s]", entry.title)
    else:
        _LOGGER.warning("Failed to unload entry for device [%s]", entry.title)
        # Still loaded, so an outdoor unit may go on reading from it.
        if (data := getattr(entry, "runtime_data", None)) is not None:
            notify_indoor_unit_changed(hass, entry.entry_id, data.device)

    return unload_ok


async def async_remove_entry(
    hass: HomeAssistant, entry: MitsubishiWfRacConfigEntry
) -> None:
    """Handle removal of an entry."""

    if is_outdoor_unit_entry(entry):
        # No module behind it: no account slot to release, no stored trace.
        async_release_members(hass, entry)
        return

    # Operator and device ids are shared by every entry of one airco, so
    # releasing the account here would free the survivor's slot.
    airco_id: str = entry.data[CONF_AIRCO_ID]
    slot_in_use = any(
        other.entry_id != entry.entry_id
        and other.data.get(CONF_AIRCO_ID, "").lower() == airco_id.lower()
        for other in hass.config_entries.async_entries(DOMAIN)
    )
    temp_device = None if slot_in_use else await create_device_from_entry(entry, hass)
    # Before the account goes, and before the issues are cleared: the frame is
    # sent under that account, and a send that finds it missing registers
    # again and may raise the account-table issue anew. The entry is gone with
    # its state, so there is nothing to tell whether the unit holds a value of
    # ours - the frame is sent whenever it answers.
    if temp_device is not None and await temp_device.update():
        await temp_device.async_hand_back_room_sensor(force=True)

    await async_remove_stored_trace(hass, entry.entry_id)
    await async_remove_stored_size(hass, entry.entry_id)
    ir.async_delete_issue(hass, DOMAIN, registration_full_issue_id(entry.entry_id))
    ir.async_delete_issue(hass, DOMAIN, request_stops_unit_issue_id(entry.entry_id))
    ir.async_delete_issue(
        hass, DOMAIN, status_request_unsupported_issue_id(entry.entry_id)
    )
    ir.async_delete_issue(
        hass, DOMAIN, service_data_unanswered_issue_id(entry.entry_id)
    )
    ir.async_delete_issue(hass, DOMAIN, service_data_refused_issue_id(entry.entry_id))
    ir.async_delete_issue(
        hass, DOMAIN, external_temperature_unsupported_issue_id(entry.entry_id)
    )

    async_delete_deprecated_entity_issues(hass, airco_id.lower())

    if temp_device is None:
        _LOGGER.debug(
            "Keeping the controller slot on airco [%s]: still in use", airco_id
        )
        return

    # delete_account() returns None for everything short of a confirmed
    # release, which is what decides between the two lines.
    result = await temp_device.delete_account()
    if result is not None:
        _LOGGER.info("Released the controller slot on airco [%s]", temp_device.airco_id)
    else:
        _LOGGER.warning(
            "Could not release the controller slot on airco [%s]. Free it in "
            "the manufacturer's app if you want it back",
            temp_device.airco_id,
        )
