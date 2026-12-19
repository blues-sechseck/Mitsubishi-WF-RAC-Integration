"""An outdoor unit: the readings that arrive through its indoor units.

The module's API has no notion of an outdoor unit. Each WF-RAC module is one
indoor unit, and compressor frequency, operating current, discharge
temperature, the outdoor coil and the outdoor air temperature come back from
every one of them with the same value (wf-rac-module-reference.md, 5.4). That
is three or four copies of one sensor, none of them marked as the shared one.

An outdoor unit is a config entry of its own that lists the indoor units
connected to it - several on a multi-split, one on a single-split, where it
only moves the readings to a device of their own. It talks to no module. It listens to the coordinators of its
members and reads from one of them, the source, picked anew whenever a member
updates:

- a member that can be asked for operation data right now ranks above one
  that cannot (switched off by option, paused, standing down for another
  client, or a module that is not asked while its unit is off);
- among those, a unit that is running ranks above one that is not;
- the current source is kept until another member ranks strictly higher, so
  the readings do not hop between modules whose polls are a few seconds apart.

The operation-data codes the outdoor unit's entities need are subscribed on
the source only. Once the per-indoor-unit copies of these sensors are
disabled, a single module is asked for them instead of all - each request
takes that module's 60-second write lock.
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

from pywfrac import SERVICE_DATA_CODE_BY_FIELD, Aircon, defrost_detected

from homeassistant.components.climate.const import HVACMode
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_COMPRESSOR_FREQUENCY,
    ATTR_COMPRESSOR_FREQUENCY_RAW,
    ATTR_HOT_GAS_TEMP,
    ATTR_HOT_GAS_TEMP_RAW,
    ATTR_OPERATING_CURRENT,
    ATTR_OPERATING_CURRENT_RAW,
    ATTR_OUTDOOR_COIL_RAW,
    ATTR_OUTDOOR_COIL_TEMP,
    ATTR_OUTSIDE_TEMPERATURE,
    CONF_AIRCO_ID,
    CONF_ENTRY_TYPE,
    CONF_MEMBERS,
    CONF_OUTDOOR_OFFSET,
    DOMAIN,
    ENTRY_TYPE_OUTDOOR_UNIT,
    HVAC_TRANSLATION,
    SIGNAL_INDOOR_UNIT_CHANGED,
    SIGNAL_OUTDOOR_MEMBERSHIP,
)
from .coordinator import Device
from .service_data import OutdoorUnitCode

_LOGGER = logging.getLogger(__name__)

# Ranks a member can have as a source. Zero means it has nothing to give.
# Being askable for operation data outweighs running: a running unit that
# cannot be asked has none of the readings this is about.
_RANK_UNAVAILABLE = 0
_RANK_ANSWERING = 1
_RANK_RUNNING = 1
_RANK_CAN_REQUEST = 2


# An indoor unit's sensors that copy the outdoor unit's readings. While the
# unit belongs to an outdoor unit they are hidden; the ones carrying operation
# data also read through the outdoor unit instead of asking their own module.
# Outdoor temperature arrives with every poll and costs no request, so it is
# only hidden. Cool/heat status and defrost stay as they are: a unit that is
# off reports unknown there, and blueprints read that per unit.
MIRRORED_SENSOR_TYPES = (
    ATTR_COMPRESSOR_FREQUENCY,
    ATTR_COMPRESSOR_FREQUENCY_RAW,
    ATTR_OPERATING_CURRENT,
    ATTR_OPERATING_CURRENT_RAW,
    ATTR_HOT_GAS_TEMP,
    ATTR_HOT_GAS_TEMP_RAW,
    ATTR_OUTDOOR_COIL_TEMP,
    ATTR_OUTDOOR_COIL_RAW,
)
# The energy counters are per-indoor-unit but each one reports the whole
# outdoor unit's consumption on a multi-split (#441), so summing them double
# counts. The outdoor unit carries one copy instead; the per-head copies are
# hidden like the other outdoor readings. The unique-id tails of the two
# sensors and their reset button, under this integration's own prefix.
HIDDEN_ENERGY_SENSOR_TYPES = ("energy", "energy-total")
ENERGY_RESET_BUTTON_KEY = "reset-energy-total"
HIDDEN_SENSOR_TYPES = (
    *MIRRORED_SENSOR_TYPES,
    ATTR_OUTSIDE_TEMPERATURE,
    *HIDDEN_ENERGY_SENSOR_TYPES,
)


def membership_signal(entry_id: str) -> str:
    """Dispatcher signal an indoor unit's copies listen to."""
    return f"{SIGNAL_OUTDOOR_MEMBERSHIP}_{entry_id}"


def _wanted_direction(airco: Aircon) -> str | None:
    """The direction this unit is set to run, matching cool_hot_judge's words.

    Taken from the user-set mode, which the outdoor unit cannot override:
    heat heats, cool and dry cool. Auto has no fixed direction, so the unit's
    own pick is read back (CoolHotJudge, true meaning heating). Fan only, and
    anything that names no direction, return None.
    """
    mode = airco.OperationMode
    if mode == HVAC_TRANSLATION[HVACMode.HEAT]:
        return "heating"
    if mode in (HVAC_TRANSLATION[HVACMode.COOL], HVAC_TRANSLATION[HVACMode.DRY]):
        return "cooling"
    if mode == HVAC_TRANSLATION[HVACMode.AUTO]:
        return "heating" if airco.CoolHotJudge else "cooling"
    return None


def waiting_for_outdoor_unit(device: Device) -> bool | None:
    """Whether the shared outdoor unit is running the other way for a sibling.

    On a multi-split the compressor serves one direction at a time. A unit set
    to the other direction is powered on but held back: its compressor-demand
    bit is off (it is not the one being served) while the outdoor unit runs the
    opposite way. Unknown without an outdoor unit to compare against, or while
    the outdoor unit's direction has not been seen yet; false when this unit is
    off, only moving air, being served, or set to the direction the outdoor unit
    is already running.
    """
    unit = device.outdoor_unit
    if unit is None:
        return None
    airco = device.airco
    if airco is None or not airco.Operation or airco.CompressorRunning:
        return False
    wanted = _wanted_direction(airco)
    if wanted is None:
        return False
    outdoor = unit.cool_hot_judge()
    if outdoor is None:
        return None
    return wanted != outdoor


def owner_entry(hass: HomeAssistant, entry_id: str) -> ConfigEntry | None:
    """The outdoor unit entry an indoor unit entry belongs to, if any."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if is_outdoor_unit_entry(entry) and entry_id in entry.data.get(
            CONF_MEMBERS, ()
        ):
            return entry
    return None


def _apply_hidden(
    registry: er.EntityRegistry, entity_id: str | None, hidden: bool
) -> None:
    """Hide an entity we are taking over, or give back one we hid.

    Only hidden_by is touched, and only ever set where nobody hid the entity
    and cleared where we did: a user's own hiding or disabling stands.
    """
    if entity_id is None or (registered := registry.async_get(entity_id)) is None:
        return
    if hidden and registered.hidden_by is None:
        registry.async_update_entity(
            entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION
        )
    elif not hidden and registered.hidden_by is er.RegistryEntryHider.INTEGRATION:
        registry.async_update_entity(entity_id, hidden_by=None)


def _set_copies_hidden(hass: HomeAssistant, entry_id: str, hidden: bool) -> None:
    """Hide an indoor unit's copies, or give back the ones we hid."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or is_outdoor_unit_entry(entry):
        return
    airco_id = str(entry.data.get(CONF_AIRCO_ID, "")).lower()
    if not airco_id:
        return
    registry = er.async_get(hass)
    for kind in HIDDEN_SENSOR_TYPES:
        _apply_hidden(
            registry,
            registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}-{airco_id}-{kind}-sensor"
            ),
            hidden,
        )
    # The reset button is a button, not a sensor; it follows the total it resets.
    _apply_hidden(
        registry,
        registry.async_get_entity_id(
            "button", DOMAIN, f"{DOMAIN}-{airco_id}-{ENERGY_RESET_BUTTON_KEY}"
        ),
        hidden,
    )


@callback
def async_release_members(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Give an outdoor unit's members their copies back.

    For an outdoor unit that is removed or disabled. A plain unload - a
    restart, a reload - keeps them hidden: the outdoor unit comes back.
    """
    for entry_id in entry.data.get(CONF_MEMBERS, ()):
        owner = owner_entry(hass, entry_id)
        if owner is None or owner.entry_id == entry.entry_id:
            _set_copies_hidden(hass, entry_id, False)


def is_outdoor_unit_entry(entry: ConfigEntry) -> bool:
    """Whether a config entry is a shared outdoor unit rather than a module."""
    return entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_OUTDOOR_UNIT


def outdoor_unit_identifier(entry_id: str) -> tuple[str, str]:
    """Device registry identifier of the outdoor unit an entry stands for."""
    return (DOMAIN, f"outdoor-{entry_id}")


def _loaded_device(hass: HomeAssistant, entry_id: str) -> Device | None:
    """The coordinator of a member entry, if that entry is set up."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    device = getattr(getattr(entry, "runtime_data", None), "device", None)
    return device if isinstance(device, Device) else None


def _registered_device(
    registry: dr.DeviceRegistry, entry_id: str, identifier: tuple[str, str]
) -> dr.DeviceEntry | None:
    """The device an entry registered under an identifier.

    Looked up through the entry: the registry's lookup by identifier alone is
    deprecated, and its replacement does not exist on the oldest Home
    Assistant this integration supports.
    """
    for device in dr.async_entries_for_config_entry(registry, entry_id):
        if identifier in device.identifiers:
            return device
    return None


class OutdoorUnit:
    """Reads the outdoor-unit-level values from whichever member has them."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Remember the members; nothing is attached before async_start()."""
        self.hass = hass
        self.entry = entry
        self.members: tuple[str, ...] = tuple(entry.data.get(CONF_MEMBERS, ()))
        self._devices: dict[str, Device] = {}
        self._member_unsubs: dict[str, CALLBACK_TYPE] = {}
        self._source: Device | None = None
        # When the current source was chosen, so a reading it carried over from
        # a previous turn as the source is not shown until a fresh one arrives.
        self._source_since: datetime | None = None
        # The codes our entities need, held on one member: _subscribed_on.
        self._code_unsubs: dict[int, CALLBACK_TYPE] = {}
        self._subscribed_on: Device | None = None
        self._listeners: dict[CALLBACK_TYPE, tuple[CALLBACK_TYPE, int | None]] = {}
        self._unsub_signal: CALLBACK_TYPE | None = None
        # Last direction a member with compressor demand reported.
        self._last_direction: str | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """The outdoor unit's own device, parent of its members' devices."""
        return DeviceInfo(
            identifiers={outdoor_unit_identifier(self.entry.entry_id)},
            manufacturer="Mitsubishi Heavy Industries",
            name=self.entry.title,
        )

    @property
    def source(self) -> Device | None:
        """The member the readings currently come from."""
        return self._source

    def loaded_members(self) -> list[Device]:
        """The members that are loaded, in the order they were picked."""
        return [
            self._devices[entry_id]
            for entry_id in self.members
            if entry_id in self._devices
        ]

    @property
    def available(self) -> bool:
        """Whether any member has something to give."""
        return any(self._rank(device) for device in self._devices.values())

    # -- lifecycle ---------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Attach to the members that are loaded, and to the ones that follow."""
        device_registry = dr.async_get(self.hass)
        # Spelled out rather than unpacking device_info, which newer Home
        # Assistant versions no longer allow.
        device_registry.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={outdoor_unit_identifier(self.entry.entry_id)},
            manufacturer="Mitsubishi Heavy Industries",
            name=self.entry.title,
        )
        self._unsub_signal = async_dispatcher_connect(
            self.hass, SIGNAL_INDOOR_UNIT_CHANGED, self._async_member_changed
        )
        for entry_id in self.members:
            # Also for a member that is not loaded yet: the registry
            # entries outlive it, and a dashboard is built off them.
            _set_copies_hidden(self.hass, entry_id, True)
            if (device := _loaded_device(self.hass, entry_id)) is not None:
                self._attach(entry_id, device)
        self._unlink_former_members()
        self._remember_direction()
        self._select_source()

    @callback
    def async_stop(self) -> None:
        """Let go of every member; their coordinators outlive this entry."""
        if self._unsub_signal is not None:
            self._unsub_signal()
            self._unsub_signal = None
        for entry_id in list(self._member_unsubs):
            self._detach(entry_id)
        self._source = None
        self._sync_subscriptions()

    @callback
    def _async_member_changed(self, entry_id: str, device: Device | None) -> None:
        """A module entry finished setting up, or is about to unload."""
        if entry_id not in self.members:
            return
        self._detach(entry_id)
        if device is not None:
            self._attach(entry_id, device)
        self._remember_direction()
        self._select_source()
        self._notify()

    def _attach(self, entry_id: str, device: Device) -> None:
        self._devices[entry_id] = device
        self._member_unsubs[entry_id] = device.async_add_listener(
            self._async_member_updated
        )
        self._link(entry_id, device)
        device.outdoor_unit = self
        _set_copies_hidden(self.hass, entry_id, True)
        async_dispatcher_send(self.hass, membership_signal(entry_id))

    def _own_device(self, registry: dr.DeviceRegistry) -> dr.DeviceEntry | None:
        return _registered_device(
            registry,
            self.entry.entry_id,
            outdoor_unit_identifier(self.entry.entry_id),
        )

    def _detach(self, entry_id: str) -> None:
        if (unsub := self._member_unsubs.pop(entry_id, None)) is not None:
            unsub()
        device = self._devices.pop(entry_id, None)
        if device is None:
            return
        if device is self._source:
            self._source = None
            self._sync_subscriptions()
        if device.outdoor_unit is self:
            device.outdoor_unit = None
            async_dispatcher_send(self.hass, membership_signal(entry_id))

    def _link(self, entry_id: str, device: Device) -> None:
        """Put a member's device underneath the outdoor unit's."""
        registry = dr.async_get(self.hass)
        parent = self._own_device(registry)
        child = _registered_device(registry, entry_id, (DOMAIN, device.airco_id_lower))
        if parent is None or child is None or child.via_device_id == parent.id:
            return
        registry.async_update_device(child.id, via_device_id=parent.id)

    def _unlink_former_members(self) -> None:
        """Release devices that were members before the list was edited."""
        registry = dr.async_get(self.hass)
        parent = self._own_device(registry)
        if parent is None:
            return
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id in self.members:
                continue
            owner = owner_entry(self.hass, entry.entry_id)
            if owner is None or owner.entry_id == self.entry.entry_id:
                _set_copies_hidden(self.hass, entry.entry_id, False)
            for child in dr.async_entries_for_config_entry(registry, entry.entry_id):
                if child.via_device_id == parent.id:
                    registry.async_update_device(child.id, via_device_id=None)

    # -- source selection --------------------------------------------------

    @staticmethod
    def _rank(device: Device) -> int:
        """How good a source a member is right now; zero means not at all."""
        if not device.last_update_success or device.airco is None:
            return _RANK_UNAVAILABLE
        rank = _RANK_ANSWERING
        if (
            not device.reduced_status_block
            and device.service_data_supported
            and not device.service_data.paused
            and not device.foreign_activity
            and device.status_request_is_allowed()
        ):
            rank += _RANK_CAN_REQUEST
        if device.airco.Operation:
            rank += _RANK_RUNNING
        return rank

    def _ranked(self) -> list[Device]:
        """Members with something to give: the source first, then the best."""
        ranked = sorted(
            (device for device in self._devices.values() if self._rank(device)),
            key=self._rank,
            reverse=True,
        )
        if self._source in ranked:
            ranked.remove(self._source)
            ranked.insert(0, self._source)
        return ranked

    def _select_source(self) -> None:
        """Keep the source unless another member ranks strictly higher."""
        current = self._source
        current_rank = self._rank(current) if current is not None else 0
        best, best_rank = current, current_rank
        # In the order the members were picked, so a tie has one answer.
        for entry_id in self.members:
            device = self._devices.get(entry_id)
            if device is None:
                continue
            rank = self._rank(device)
            if rank > best_rank:
                best, best_rank = device, rank
        if best_rank == _RANK_UNAVAILABLE:
            best = None
        if best is not current:
            _LOGGER.debug(
                "Outdoor unit [%s] now reads from [%s] (was [%s])",
                self.entry.title,
                best.device_name if best is not None else None,
                current.device_name if current is not None else None,
            )
            self._source = best
            self._source_since = dt_util.utcnow() if best is not None else None
        self._sync_subscriptions()

    def _sync_subscriptions(self) -> None:
        """Hold the codes our entities need on the source, and nowhere else.

        A coordinator asks its module for the codes its listeners carry as
        context, so these listeners are what makes the source request them.
        They do nothing when called: the plain member listener already covers
        every update.
        """
        wanted = (
            {code for _, code in self._listeners.values() if code is not None}
            if self._source is not None
            else set()
        )
        if self._subscribed_on is not self._source:
            for unsub in self._code_unsubs.values():
                unsub()
            self._code_unsubs = {}
            self._subscribed_on = self._source
        for code in set(self._code_unsubs) - wanted:
            self._code_unsubs.pop(code)()
        if self._source is None:
            return
        for code in wanted - set(self._code_unsubs):
            self._code_unsubs[code] = self._source.async_add_listener(
                _noop, context=OutdoorUnitCode(code)
            )

    # -- listeners ---------------------------------------------------------

    @callback
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, code: int | None = None
    ) -> CALLBACK_TYPE:
        """Call update_callback on every change; code is requested meanwhile."""

        @callback
        def remove() -> None:
            self._listeners.pop(remove, None)
            self._sync_subscriptions()

        self._listeners[remove] = (update_callback, code)
        self._sync_subscriptions()
        return remove

    @callback
    def _async_member_updated(self) -> None:
        self._remember_direction()
        self._select_source()
        self._notify()

    def _notify(self) -> None:
        for update_callback, _ in list(self._listeners.values()):
            update_callback()

    # -- readings ----------------------------------------------------------

    def value(self, field: str) -> Any:
        """An operation-data field from the source, or unknown if it has none.

        No fallback to another member: operation data is only requested from
        the source, so a reading another member happens to carry can be minutes
        old, and showing that as the outdoor unit's current value would be
        wrong. When the source has not answered this code yet, unknown is the
        honest answer.

        That holds just after a source hop as well. A member is only asked for
        these codes while it is the source, so a member chosen anew may still
        carry its last value from when it was the source before - held by
        carry_forward until it expires. It is shown only once its code has been
        answered since this member became the source; before that, unknown.
        """
        source = self._source
        if source is None or source.airco is None:
            return None
        code = SERVICE_DATA_CODE_BY_FIELD.get(field)
        if code is not None and not self._answered_since_hop(source, code):
            return None
        return getattr(source.airco, field, None)

    def _answered_since_hop(self, source: Device, code: int) -> bool:
        """Whether the source has answered the code since it was chosen."""
        if self._source_since is None:
            return True
        answered = source.service_data.read_time(code)
        return answered is not None and answered >= self._source_since

    def outdoor_temperature(self) -> float | None:
        """Outdoor air temperature, with the offset of the member it is from."""
        for device in self._ranked():
            if (value := device.airco.OutdoorTemp) is not None:
                offset = device.options.get(CONF_OUTDOOR_OFFSET, 0.0)
                return float(value) + float(offset)
        return None

    def cool_hot_judge(self) -> str | None:
        """The direction the outdoor unit runs in, or None if not known yet.

        An indoor unit's CoolHotJudge bit is that unit's own wish, not the
        outdoor unit's state: in a mode conflict the losing head reports its
        own, opposite direction while the outdoor unit runs the other way. Only
        a head the compressor is serving (compressor demand, content[9] & 0x02,
        on a unit that is running and not fan only) tells the outdoor unit's
        direction. While none has demand the last direction seen from one is
        kept, because the outdoor unit holds its mode while it idles: the
        indoor unit that started first fixes it. Before any head has had
        demand since this outdoor unit started, the answer is None.
        """
        self._remember_direction()
        return self._last_direction

    def _remember_direction(self) -> None:
        """Keep the direction of a member that currently has demand."""
        for device in self._ranked():
            airco = device.airco
            if (
                airco.Operation
                and airco.OperationMode != HVAC_TRANSLATION[HVACMode.FAN_ONLY]
                and airco.CompressorRunning
            ):
                self._last_direction = "heating" if airco.CoolHotJudge else "cooling"
                return

    def defrosting(self) -> bool | None:
        """Whether any member sees a defrost; unknown if none can tell."""
        verdicts = [defrost_detected(device.airco) for device in self._ranked()]
        if any(verdict is True for verdict in verdicts):
            return True
        if any(verdict is False for verdict in verdicts):
            return False
        return None

    def as_dict(self) -> dict[str, Any]:
        """State for the diagnostics download."""
        return {
            "members": [
                {
                    "title": device.device_name,
                    "rank": self._rank(device),
                    "source": device is self._source,
                }
                for device in self._devices.values()
            ],
            "members_configured": len(self.members),
            "source": self._source.device_name if self._source else None,
            "codes_subscribed": sorted(self._code_unsubs),
            "last_direction": self._last_direction,
            "readings": {
                field: self.value(field)
                for field in (
                    "CompressorFrequency",
                    "OperatingCurrent",
                    "HotGasTemp",
                    "OutdoorCoilTemp",
                )
            },
            "outdoor_temperature": self.outdoor_temperature(),
        }


@callback
def _noop() -> None:
    """Listener that only exists for the context it carries."""


class OutdoorUnitEntity(Entity):
    """Base for entities of a shared outdoor unit."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    # The operation-data code this entity needs requested, if any.
    _code: int | None = None

    def __init__(self, unit: OutdoorUnit, key: str) -> None:
        """Tie the entity to its outdoor unit."""
        self._unit = unit
        self._attr_unique_id = f"{DOMAIN}-outdoor-{unit.entry.entry_id}-{key}"
        self._attr_device_info = unit.device_info
        self._update_state()

    @property
    def available(self) -> bool:
        """Unavailable while no member answers."""
        return self._unit.available

    def _update_state(self) -> None:
        """Read this entity's value from the outdoor unit."""
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        """Start following the outdoor unit once the entity is enabled."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._unit.async_add_listener(self._handle_update, self._code)
        )

    @callback
    def _handle_update(self) -> None:
        self._update_state()
        self.async_write_ha_state()


def notify_indoor_unit_changed(
    hass: HomeAssistant, entry_id: str, device: Device | None
) -> None:
    """Tell outdoor units that a module entry came up (device) or goes away."""
    async_dispatcher_send(hass, SIGNAL_INDOOR_UNIT_CHANGED, entry_id, device)
