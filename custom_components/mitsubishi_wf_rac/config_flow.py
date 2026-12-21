"""Config flow for WF-RAC."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
import logging
from typing import Any
from uuid import uuid4

from pywfrac import RESULT_CODES, AccountManagementVersion, Repository, WfRacError

# HA 2026.10 types flow and service schemas against probatio. voluptuous
# stays until the floor in hacs.json reaches that release, so the call
# sites handing it over carry a type: ignore.
import voluptuous as vol

from homeassistant import config_entries, exceptions
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import (
    CONF_BASE,
    CONF_DEVICE_ID,
    CONF_FORCE_UPDATE,
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow, section
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.helpers.translation import async_get_translations

from .account_slots import result_code
from .const import (
    AC_CERT_FILENAME,
    CONF_AIRCO_ID,
    CONF_AVAILABILITY_RETRY_LIMIT,
    CONF_ENERGY_SENSOR,
    CONF_ENTRY_TYPE,
    CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET,
    CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE,
    CONF_EXTERNAL_TEMPERATURE_SOURCE,
    CONF_FAN_POWER_MAX,
    CONF_FAN_POWER_MIN,
    CONF_FIRMWARE_UPDATE_CHECK,
    CONF_INDOOR_OFFSET,
    CONF_MEMBERS,
    CONF_OPERATOR_ID,
    CONF_OUTDOOR_OFFSET,
    CONF_OVERSHOOT_COOL,
    CONF_OVERSHOOT_DRY,
    CONF_OVERSHOOT_HEAT,
    CONF_POWER_SENSOR,
    CONF_PREDICTIVE_HEATING,
    CONF_PREDICTIVE_HEATING_MAX,
    CONF_SERVICE_DATA_REQUESTS,
    CONF_TARGET_OFFSET,
    CONF_TARGET_OFFSET_COOL,
    CONF_TARGET_OFFSET_HEAT,
    DEFAULT_FAN_POWER_MAX,
    DEFAULT_FAN_POWER_MIN,
    DEFAULT_PORT,
    DOMAIN,
    ENTRY_TYPE_OUTDOOR_UNIT,
    OVERSHOOT_MAX,
)
from .coordinator import AVAILABILITY_FAILURE_LIMIT_MIN
from .outdoor import is_outdoor_unit_entry, owner_entry
from .outdoor_discovery import (
    DISCOVERY_JOIN,
    DISCOVERY_KIND,
    DISCOVERY_MEMBERS,
    DISCOVERY_OUTDOOR_UNIT,
    join_unique_id,
    new_unique_id,
)
from .predictive_heating import DEFAULT_MAX_PREDICTIVE_OFFSET, MAX_PREDICTIVE_OFFSET

_LOGGER = logging.getLogger(__name__)

# Form-only keys: sections group the fields in the dialog, they are not
# options themselves and never reach entry.options - see async_step_init.
SECTION_INDOOR_TEMPERATURE_SOURCE = "indoor_temperature_source"
SECTION_PREDICTIVE_HEATING = "predictive_heating"
SECTION_SETPOINT_OFFSETS = "setpoint_offsets"
SECTION_SENSOR_OFFSETS = "sensor_offsets"

# A single-split has one indoor unit on its outdoor unit, and may still
# want the outdoor unit's readings on a device of their own.
OUTDOOR_UNIT_MIN_MEMBERS = 1
# Two indoor units that look alike are what makes an outdoor unit worth offering.
OUTDOOR_GROUP_MIN_MEMBERS = 2


class WfRacConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    # Has to match the highest version async_migrate_entry produces. Home
    # Assistant skips migration entirely once entry.version equals this, so a
    # new step that is not reflected here never runs.
    VERSION = 8
    MINOR_VERSION = 2
    DOMAIN = DOMAIN

    def __init__(self) -> None:
        """Start a flow with no identifiers generated yet."""
        self._discovery_info: dict[str, Any] = {}
        self._generated_operator_id: str | None = None
        self._generated_device_id: str | None = None
        self._outdoor_offer: dict[str, Any] = {}

    def is_matching(self, other_flow: WfRacConfigFlow) -> bool:
        """Return True if two flows are attempting to configure the same device."""
        # Compare based on unique IDs if available, otherwise compare context data
        if self.unique_id and other_flow.unique_id:
            return self.unique_id == other_flow.unique_id
        # For flows without unique IDs, consider them non-matching
        return False

    def _find_entry_matching(
        self, key: str, matches: Callable[[Any], bool]
    ) -> config_entries.ConfigEntry | None:
        """Returns the first entry where matches(entry.data[key]) returns True."""
        for entry in self._async_current_entries():
            if key in entry.data and matches(entry.data[key]):
                return entry
        return None

    async def _async_register_airco(
        self,
        hass: HomeAssistant,
        data: dict[str, Any],
        exclude_entry_id: str | None = None,
        allow_port_fallback: bool = False,
        expected_airco_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate the user input allows us to connect, and register with the airco device.

        allow_port_fallback belongs to discovery only: a port the module
        announced may be wrong, a port a person typed is their decision.

        expected_airco_id aborts before the registration request when some
        other unit answers - registering takes one of the few account slots
        the module has, and a reconfigure that lands on the wrong address has
        no business spending one.
        """
        if len(data[CONF_HOST]) < 3:
            raise InvalidHost

        if not data.get(CONF_FORCE_UPDATE):
            # Is this hostname or IP address already configured on a *different*
            # entry? During reconfigure, the entry being edited already owns
            # this host among its own options, so it must not flag itself.
            existing_entry = self._find_entry_matching(
                CONF_HOST, lambda h: h == data[CONF_HOST]
            )
            if existing_entry and existing_entry.entry_id != exclude_entry_id:
                raise HostAlreadyConfigured(error_name=existing_entry.title)

        repository = Repository(
            async_get_clientsession(hass),
            data[CONF_HOST],
            data[CONF_PORT],
            data[CONF_OPERATOR_ID],
            data[CONF_DEVICE_ID],
            cert_path=hass.config.path(AC_CERT_FILENAME),
        )

        try:
            airco_id = await repository.get_airco_id()
        except (
            WfRacError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            OSError,
        ) as query_failed:
            # A discovery announcement has been seen carrying a port the module
            # does not serve. The port is fixed in the firmware and not
            # user-settable, so rather than failing on a value the device
            # cannot have meant, try the one it always listens on. Only the
            # announced value is second-guessed - a port the user typed is
            # taken at face value.
            if not allow_port_fallback or data[CONF_PORT] == DEFAULT_PORT:
                raise CannotConnect(reason=str(query_failed)) from query_failed
            _LOGGER.warning(
                "No answer on announced port %s, retrying on %s. Please report "
                "this with the discovery details - the announced port is "
                "supposed to be %s on every firmware branch",
                data[CONF_PORT],
                DEFAULT_PORT,
                DEFAULT_PORT,
            )
            repository = Repository(
                async_get_clientsession(hass),
                data[CONF_HOST],
                DEFAULT_PORT,
                data[CONF_OPERATOR_ID],
                data[CONF_DEVICE_ID],
                cert_path=hass.config.path(AC_CERT_FILENAME),
            )
            try:
                airco_id = await repository.get_airco_id()
            except (
                WfRacError,
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                OSError,
            ) as retry_failed:
                raise CannotConnect(reason=str(retry_failed)) from retry_failed
            data[CONF_PORT] = DEFAULT_PORT

        data[CONF_AIRCO_ID] = airco_id
        if not airco_id:
            raise CannotConnect(reason="unknown reason")
        if expected_airco_id is not None:
            if airco_id.lower() != expected_airco_id.lower():
                raise AbortFlow("wrong_device")
        else:
            # The airco id is what zeroconf keys on (the module announces
            # itself as <mac>.local), so setting it here lets a discovery
            # recognise a hand-added entry and catches a unit reached at a
            # second address. Lower case on both sides: discovery reads it
            # from the hostname, every other path from the airconId.
            #
            # Before registering, not after: registering takes one of the
            # module's four account slots, and only the manufacturer's app
            # frees one. A reconfigure has its own guard above.
            await self.async_set_unique_id(airco_id.lower())
            self._abort_if_unique_id_configured()

        await self._async_choose_account_format(repository, airco_id)
        _LOGGER.debug("Registering this controller on airco [%s]", airco_id)
        try:
            result = await repository.update_account_info(
                airco_id, hass.config.time_zone
            )
            if (
                result_code(result) == 20
                and repository.account_management_version is AccountManagementVersion.V1
                and await self._async_switch_to_v2(repository)
            ):
                # 20 is how newer firmware refuses the old format; the
                # version rule missed this unit, so the MAC format gets the
                # one retry the old format had.
                result = await repository.update_account_info(
                    airco_id, hass.config.time_zone
                )
        except (
            WfRacError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            OSError,
        ) as register_failed:
            # Everything a wrong address can answer with counts as not
            # reaching the unit: a body that is not JSON (ValueError), one
            # that is JSON but not an object (AttributeError), or a TLS
            # handshake that never got that far (OSError).
            raise CannotConnect(reason=str(register_failed)) from register_failed
        if not result:
            raise CannotConnect(reason="no answer to the registration request")
        try:
            registration_result = int(result["result"])
        except (KeyError, TypeError, ValueError) as unreadable:
            raise CannotConnect(reason="unreadable registration answer") from unreadable
        if registration_result == 2:
            raise TooManyDevicesRegistered
        # Every other code the library knows says the registration did not
        # happen, so the form says so rather than storing an entry that cannot
        # poll.
        if registration_result != 0 and registration_result in RESULT_CODES:
            raise CannotConnect(reason=RESULT_CODES[registration_result])
        if registration_result != 0:
            # Not refused: the handler of the firmware we can read maps its
            # return value onto 0/1/2/11/12 and nothing else, so this is a
            # branch we have never seen. Taking it for a failure would leave a
            # unit that answers it unusable, so it is logged and let through -
            # and the log line is the evidence we do not have yet.
            _LOGGER.warning(
                "Airco [%s] answered the registration with result %s, which is "
                "not a code this integration knows. Setup continues. Please "
                "report this together with the module's firmware version",
                data[CONF_AIRCO_ID],
                registration_result,
            )

        return data

    @staticmethod
    async def _async_choose_account_format(
        repository: Repository, airco_id: str
    ) -> None:
        """Register in the format the unit's firmware calls for.

        Newer module firmware takes registrations and writes only under the
        unit's MAC (V2) and refuses the old format with result 20. Reading
        the status is not account-checked, so it can tell which one applies
        before a slot is spent. Anything unreadable leaves the old format.
        """
        try:
            status = await repository.async_get_status(airco_id)
        except (WfRacError, KeyError, TypeError, ValueError) as ex:
            _LOGGER.debug("Could not read the firmware before registering: %s", ex)
            return
        if repository.detect_account_management(status) is AccountManagementVersion.V2:
            await WfRacConfigFlow._async_switch_to_v2(repository)

    @staticmethod
    async def _async_switch_to_v2(repository: Repository) -> bool:
        """Put the repository on V2; False when the unit's MAC cannot be read."""
        try:
            mac = await repository.async_get_device_mac()
        except (WfRacError, KeyError, TypeError, ValueError) as ex:
            _LOGGER.debug("Could not read the unit's MAC: %s", ex)
            mac = None
        if not mac:
            repository.configure_account_management(AccountManagementVersion.V1)
            return False
        repository.configure_account_management(AccountManagementVersion.V2, mac)
        return True

    async def _async_fetch_operator_id(self) -> str:
        """Fetch UUID operator id if exists otherwise create it."""
        entry = self._find_entry_matching(CONF_OPERATOR_ID, bool)
        if entry:
            return str(entry.data[CONF_OPERATOR_ID])
        # Once per flow, not per submission: a registration whose answer was
        # lost has still taken one of the four slots.
        if self._generated_operator_id is None:
            self._generated_operator_id = f"hassio-{str(uuid4())[7:]}"
        return self._generated_operator_id

    async def _async_fetch_device_id(self) -> str:
        """Fetch unique device id if exists otherwise create it."""
        entry = self._find_entry_matching(CONF_DEVICE_ID, bool)
        if entry:
            return str(entry.data[CONF_DEVICE_ID])
        if self._generated_device_id is None:
            self._generated_device_id = f"homeassistant-device-{uuid4().hex[21:]}"
        return self._generated_device_id

    async def _async_create_common(
        self,
        step_id: str,
        build_schema: Callable[[], vol.Schema],
        user_input: dict[str, Any] | None = None,
        description_placeholders: dict[str, str] | None = None,
        allow_port_fallback: bool = False,
    ) -> ConfigFlowResult:
        """Create a new entry.

        The schema is built twice: a submission can leave the values it was
        checked against behind, and a form shown again has to suggest those
        rather than the ones that did not work.
        """
        data_schema = build_schema()
        errors: dict[str, str] = {}
        description_placeholders = description_placeholders or {}

        if user_input:
            description_placeholders["error_name"] = ""
            try:
                user_input[CONF_OPERATOR_ID] = await self._async_fetch_operator_id()
                user_input[CONF_DEVICE_ID] = await self._async_fetch_device_id()

                info = await self._async_register_airco(
                    self.hass, user_input, allow_port_fallback=allow_port_fallback
                )

                data_input = user_input.copy()
                data_input.pop(CONF_FORCE_UPDATE, None)
                options_input = {
                    CONF_AVAILABILITY_RETRY_LIMIT: AVAILABILITY_FAILURE_LIMIT_MIN,
                    CONF_FIRMWARE_UPDATE_CHECK: False,
                }

                # Named after the unit rather than asked for: config flows do
                # not collect entry names, and renaming is Home Assistant's
                # own. The last four characters of the airco id are enough to
                # tell two units apart and to match one against the label on
                # the module, while the whole id stays out of the device name
                # and the entity ids built from it.
                return self.async_create_entry(
                    title=f"WF-RAC {info[CONF_AIRCO_ID][-4:]}",
                    data=data_input,
                    options=options_input,
                )
            except KnownError as error:
                # An expected outcome of user input - a wrong address, a full
                # account table. It belongs in the form, not in the log as an
                # error with no reason in it.
                _LOGGER.debug("Create failed: %s", error)
                errors, placeholders = error.get_errors_and_placeholders(
                    data_schema.schema
                )
                for key, value in placeholders.items():
                    if isinstance(value, dict):
                        description_placeholders[key] = str(value)
                    else:
                        description_placeholders[key] = value
            except AbortFlow:
                # An abort is the flow working as intended - already
                # configured, already in progress - not an unexpected error.
                raise
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors[CONF_BASE] = "unexpected_error"

        return self.async_show_form(
            step_id=step_id,
            data_schema=build_schema(),  # type: ignore[arg-type]
            errors=errors,
            description_placeholders=description_placeholders,
        )

    @staticmethod
    def _field(
        user_input: dict[str, Any] | None,
        name: str,
        which: Callable[..., Any],
        default: Any = None,
    ) -> Any:
        """Helper for creating schema fields."""
        value = user_input.get(name, default) if user_input else default
        description = None
        if value is not None:
            description = {"suggested_value": value}
        if default is None:
            return which(name, description=description)
        # A suggestion only pre-fills: a cleared field leaves the key out of
        # user_input altogether, and the schema default keeps it present.
        return which(name, description=description, default=default)

    async def _outdoor_unit_default_name(self) -> str:
        """Suggested outdoor-unit name in the user's language.

        The entry title becomes the device name, and entity ids are derived
        from it once, so an English default would stay in a non-English
        setup's entity ids for good.
        """
        translations = await async_get_translations(
            self.hass, self.hass.config.language, "device", {DOMAIN}
        )
        return translations.get(
            f"component.{DOMAIN}.device.outdoor_unit.name", "Outdoor unit"
        )

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle adding device discovered by zeroconf."""

        description_placeholders = {
            "id": self._discovery_info[CONF_AIRCO_ID],
            "host": self._discovery_info[CONF_HOST],
            "port": self._discovery_info[CONF_PORT],
        }

        if user_input:
            user_input[CONF_HOST] = self._discovery_info[CONF_HOST]
            user_input.setdefault(CONF_PORT, self._discovery_info[CONF_PORT])

        def build_schema() -> vol.Schema:
            # Both halves of the field follow the port the flow is working
            # with: after a fallback, clearing the field has to land on the
            # port that answered rather than back on the announced one.
            port = (user_input or self._discovery_info)[CONF_PORT]
            field = partial(self._field, user_input)
            return vol.Schema(
                {
                    field(CONF_PORT, vol.Optional, port): cv.port,
                }
            )

        return await self._async_create_common(
            step_id="discovery_confirm",
            build_schema=build_schema,
            user_input=user_input,
            description_placeholders=description_placeholders,
            # A port corrected in the form is a decision, not an announcement.
            allow_port_fallback=not user_input
            or user_input[CONF_PORT] == self._discovery_info[CONF_PORT],
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow: a module's, or an outdoor unit's."""
        if is_outdoor_unit_entry(config_entry):
            return OutdoorUnitOptionsFlowHandler()
        return WfRacOptionsFlowHandler()

    def _indoor_unit_options(
        self, exclude_entry_id: str | None = None
    ) -> list[selector.SelectOptionDict]:
        """The module entries an outdoor unit can take as members.

        One that already belongs to another outdoor unit is left out: an
        indoor unit hangs on one outdoor unit.
        """
        taken: set[str] = set()
        for entry in self._async_current_entries():
            if is_outdoor_unit_entry(entry) and entry.entry_id != exclude_entry_id:
                taken.update(entry.data.get(CONF_MEMBERS, ()))
        return [
            selector.SelectOptionDict(value=entry.entry_id, label=entry.title)
            for entry in self._async_current_entries()
            if not is_outdoor_unit_entry(entry) and entry.entry_id not in taken
        ]

    @staticmethod
    def _members_selector(
        options: list[selector.SelectOptionDict],
    ) -> selector.SelectSelector:
        return selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=options,
                multiple=True,
                mode=selector.SelectSelectorMode.LIST,
            )
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle adding by hand: a module, or an outdoor unit over modules.

        The choice is only offered once there is an indoor unit an outdoor
        unit could be added for. A first setup gets the form it always got.
        """
        if (
            user_input is None
            and len(self._indoor_unit_options()) >= OUTDOOR_UNIT_MIN_MEMBERS
        ):
            return self.async_show_menu(
                step_id="user", menu_options=["airco", "outdoor_unit"]
            )
        return await self._async_step_airco("user", user_input)

    async def async_step_airco(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle adding a module after the menu."""
        return await self._async_step_airco("airco", user_input)

    async def async_step_outdoor_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Group indoor units under the outdoor unit they share."""
        options = self._indoor_unit_options()
        if len(options) < OUTDOOR_UNIT_MIN_MEMBERS:
            return self.async_abort(reason="not_enough_indoor_units")

        errors: dict[str, str] = {}
        if user_input is not None:
            if len(user_input[CONF_MEMBERS]) < OUTDOOR_UNIT_MIN_MEMBERS:
                errors[CONF_MEMBERS] = "too_few_members"
            else:
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={
                        CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
                        CONF_MEMBERS: list(user_input[CONF_MEMBERS]),
                    },
                )

        field = partial(self._field, user_input)
        return self.async_show_form(
            step_id="outdoor_unit",
            data_schema=vol.Schema(  # type: ignore[arg-type]
                {
                    field(
                        CONF_NAME, vol.Required, await self._outdoor_unit_default_name()
                    ): cv.string,
                    field(CONF_MEMBERS, vol.Required): self._members_selector(options),
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure_outdoor_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change which indoor units an outdoor unit groups."""
        reconfigure_entry = self._get_reconfigure_entry()
        options = self._indoor_unit_options(exclude_entry_id=reconfigure_entry.entry_id)
        known = {option["value"] for option in options}

        errors: dict[str, str] = {}
        if user_input is not None:
            if len(user_input[CONF_MEMBERS]) < OUTDOOR_UNIT_MIN_MEMBERS:
                errors[CONF_MEMBERS] = "too_few_members"
            else:
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data={
                        **reconfigure_entry.data,
                        CONF_MEMBERS: list(user_input[CONF_MEMBERS]),
                    },
                )

        # A member whose entry was deleted since is not offered again.
        current = {
            CONF_MEMBERS: [
                member
                for member in reconfigure_entry.data.get(CONF_MEMBERS, ())
                if member in known
            ]
        }
        field = partial(self._field, user_input or current)
        return self.async_show_form(
            step_id="reconfigure_outdoor_unit",
            data_schema=vol.Schema(  # type: ignore[arg-type]
                {field(CONF_MEMBERS, vol.Required): self._members_selector(options)}
            ),
            errors=errors,
        )

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle the offer of an outdoor unit for units that look grouped."""
        members = list(discovery_info[DISCOVERY_MEMBERS])
        joining = discovery_info[DISCOVERY_KIND] == DISCOVERY_JOIN
        owner_id: str | None = discovery_info.get(DISCOVERY_OUTDOOR_UNIT)
        await self.async_set_unique_id(
            join_unique_id(owner_id or "", members)
            if joining
            else new_unique_id(members)
        )
        self._abort_if_unique_id_configured()
        self._outdoor_offer = {
            DISCOVERY_OUTDOOR_UNIT: owner_id,
            DISCOVERY_MEMBERS: members,
        }
        if joining:
            return await self.async_step_discovery_outdoor_join()
        return await self.async_step_discovery_outdoor_unit()

    def _offered_members(self) -> list[config_entries.ConfigEntry]:
        """The offered indoor units that are still there and still unassigned."""
        entries = (
            self.hass.config_entries.async_get_entry(entry_id)
            for entry_id in self._outdoor_offer[DISCOVERY_MEMBERS]
        )
        return [
            entry
            for entry in entries
            if entry is not None
            and not is_outdoor_unit_entry(entry)
            and owner_entry(self.hass, entry.entry_id) is None
        ]

    async def async_step_discovery_outdoor_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm grouping indoor units that share an outdoor unit."""
        members = self._offered_members()
        if len(members) < OUTDOOR_GROUP_MIN_MEMBERS:
            return self.async_abort(reason="outdoor_offer_outdated")
        if user_input is not None:
            return self.async_create_entry(
                title=user_input[CONF_NAME],
                data={
                    CONF_ENTRY_TYPE: ENTRY_TYPE_OUTDOOR_UNIT,
                    CONF_MEMBERS: [member.entry_id for member in members],
                },
            )
        field = partial(self._field, user_input)
        return self.async_show_form(
            step_id="discovery_outdoor_unit",
            data_schema=vol.Schema(  # type: ignore[arg-type]
                {
                    field(
                        CONF_NAME, vol.Required, await self._outdoor_unit_default_name()
                    ): cv.string
                }
            ),
            description_placeholders={
                "members": ", ".join(sorted(member.title for member in members))
            },
        )

    async def async_step_discovery_outdoor_join(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding indoor units to the outdoor unit they share."""
        owner = self.hass.config_entries.async_get_entry(
            self._outdoor_offer[DISCOVERY_OUTDOOR_UNIT]
        )
        members = self._offered_members()
        if owner is None or not members:
            return self.async_abort(reason="outdoor_offer_outdated")
        if user_input is not None:
            return self.async_update_reload_and_abort(
                owner,
                data={
                    **owner.data,
                    CONF_MEMBERS: [
                        *owner.data.get(CONF_MEMBERS, ()),
                        *(member.entry_id for member in members),
                    ],
                },
                reason="reconfigure_successful",
            )
        return self.async_show_form(
            step_id="discovery_outdoor_join",
            description_placeholders={
                "outdoor_unit": owner.title,
                "members": ", ".join(sorted(member.title for member in members)),
            },
        )

    async def _async_step_airco(
        self, step_id: str, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and handle the form that adds a module by address."""

        def build_schema() -> vol.Schema:
            field = partial(self._field, user_input)
            return vol.Schema(
                {
                    field(CONF_HOST, vol.Required): cv.string,
                    field(CONF_PORT, vol.Optional, DEFAULT_PORT): cv.port,
                    field(CONF_FORCE_UPDATE, vol.Optional, False): cv.boolean,
                }
            )

        return await self._async_create_common(
            step_id=step_id, build_schema=build_schema, user_input=user_input
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle changing an existing entry's connection details (host/port)."""
        reconfigure_entry = self._get_reconfigure_entry()
        if is_outdoor_unit_entry(reconfigure_entry):
            return await self.async_step_reconfigure_outdoor_unit(user_input)
        current = {
            CONF_HOST: reconfigure_entry.data[CONF_HOST],
            CONF_PORT: reconfigure_entry.data[CONF_PORT],
        }

        field = partial(self._field, user_input or current)
        data_schema = vol.Schema(
            {
                field(CONF_HOST, vol.Required): cv.string,
                field(CONF_PORT, vol.Optional, DEFAULT_PORT): cv.port,
            }
        )

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}

        if user_input:
            try:
                data = dict(user_input)
                data[CONF_OPERATOR_ID] = reconfigure_entry.data[CONF_OPERATOR_ID]
                data[CONF_DEVICE_ID] = reconfigure_entry.data[CONF_DEVICE_ID]

                # The address may change, the unit behind it may not: every
                # entity's unique id is built from the airco id, so following
                # a typo to the next unit renames them all, orphans the
                # originals, and leaves discovery able to place neither.
                await self._async_register_airco(
                    self.hass,
                    data,
                    exclude_entry_id=reconfigure_entry.entry_id,
                    expected_airco_id=reconfigure_entry.data[CONF_AIRCO_ID],
                )

                new_data = {**reconfigure_entry.data, **data}

                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data=new_data,
                )
            except KnownError as error:
                errors, placeholders = error.get_errors_and_placeholders(
                    data_schema.schema
                )
                description_placeholders.update(
                    {k: str(v) for k, v in placeholders.items()}
                )
            except AbortFlow:
                # An abort is the flow working as intended - already
                # configured, already in progress - not an unexpected error.
                raise
            except Exception:  # pylint: disable=broad-except
                # Same outermost boundary as _async_create_common: a bug here
                # should surface as "unexpected_error", not crash the flow.
                _LOGGER.exception("Unexpected exception")
                errors[CONF_BASE] = "unexpected_error"

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=data_schema,  # type: ignore[arg-type]
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle zeroconf discovery."""

        # Lower case before anything is cut off it: DNS is case-insensitive,
        # and an announcement shouting .LOCAL. would otherwise keep the suffix
        # and never match the unit that is already configured.
        local_name = discovery_info.hostname.rstrip(".").lower()
        node_name = local_name.removesuffix(".local")
        host = discovery_info.host
        # An announcement without a port is still this module: the port is
        # fixed in the firmware, and a form field with nothing behind it
        # cannot be filled in or cleared.
        port = discovery_info.port or DEFAULT_PORT

        _LOGGER.debug(
            "zeroconf discovery: hostname=%r, host=%r, port=%r",
            discovery_info.hostname,
            discovery_info.host,
            discovery_info.port,
        )

        # One case on both sides: this id comes from the hostname and every
        # other path from the airconId the unit reports.
        await self.async_set_unique_id(node_name)
        configured = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN, node_name
        )
        if (
            configured is not None
            and configured.data.get(CONF_HOST) != host
            and _address_in_use(configured)
            and not await self._async_answers_at(configured, host)
        ):
            # An announcement is not proof the unit lives there: on networks
            # that bridge mDNS between segments, a module that moved to
            # another VLAN has been seen re-announced at its old address.
            # Writing that in takes a working unit offline until someone
            # reconfigures it by hand, so the entry keeps the address that
            # works.
            _LOGGER.debug(
                "Not moving [%s] to %s: nothing answers there as this unit",
                configured.title,
                host,
            )
            return self.async_abort(reason="already_configured")
        # The address only, so a module that moved gets followed: modules have
        # been seen announcing 5353 where the API port belongs.
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})

        info = {CONF_HOST: host, CONF_PORT: port}

        existing_entry = self._find_entry_matching(CONF_HOST, lambda h: h == host)
        if existing_entry:
            _LOGGER.debug("already configured!")
            return self.async_abort(reason="already_configured")

        info[CONF_AIRCO_ID] = node_name
        self._discovery_info = info

        return await self.async_step_discovery_confirm()

    async def _async_answers_at(
        self, entry: config_entries.ConfigEntry, host: str
    ) -> bool:
        """Return True if the entry's unit answers at host as itself.

        The address is unverified, only an mDNS announcement vouches for it,
        so the probe goes out with throwaway identifiers and nothing the
        entry holds leaves Home Assistant. getDeviceInfo does not read them.
        It asks for the airco id only and does not register, so no account
        slot is spent on an address that may be wrong. The entry's port, not
        the announced one - see
        test_a_rediscovery_refreshes_the_address_but_not_the_port.
        """
        owner = self._find_entry_matching(CONF_HOST, lambda h: h == host)
        if owner is not None and owner.entry_id != entry.entry_id:
            # Another configured unit holds that address, so it cannot be
            # this one. Not asking also keeps the request off a unit that is
            # being polled: the modules serve one connection at a time.
            return False
        repository = Repository(
            async_get_clientsession(self.hass),
            host,
            entry.data.get(CONF_PORT, DEFAULT_PORT),
            f"hassio-{str(uuid4())[7:]}",
            f"homeassistant-device-{uuid4().hex[21:]}",
            cert_path=self.hass.config.path(AC_CERT_FILENAME),
        )
        try:
            airco_id = await repository.get_airco_id()
        except (
            WfRacError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            OSError,
        ):
            return False
        return bool(airco_id) and airco_id.lower() == entry.unique_id


def _address_in_use(entry: config_entries.ConfigEntry) -> bool:
    """Return False if the entry's own address is known not to work.

    Refusing a move only protects an address that works. An entry still
    retrying its setup, or a loaded unit that stopped answering, has nothing
    to protect, and a unit that changed its address is exactly that case:
    the announcement is then the only way it gets found again.
    """
    if entry.state is config_entries.ConfigEntryState.SETUP_RETRY:
        return False
    if entry.state is config_entries.ConfigEntryState.LOADED:
        device = getattr(getattr(entry, "runtime_data", None), "device", None)
        if device is not None and not device.last_update_success:
            return False
    return True


class WfRacOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Base class for options handling.

    OptionsFlowWithReload rather than OptionsFlow: every option here is read
    once while the device is built (see create_device_from_entry), so a change
    only takes effect after a reload. An update listener must not be combined
    with the flow's own reloading methods - the two reload the entry twice and
    race each other.
    """

    def _own_entity_ids(self) -> list[str]:
        """Entity IDs this entry owns - the ones a source must never be."""
        registry = er.async_get(self.hass)
        return sorted(
            entry.entity_id
            for entry in er.async_entries_for_config_entry(
                registry, self.config_entry.entry_id
            )
        )

    @property
    def _source_configured(self) -> bool:
        """Whether a temperature source entity is picked for this entry."""
        return bool(self.config_entry.options.get(CONF_EXTERNAL_TEMPERATURE_SOURCE))

    @property
    def _reduced_status_block(self) -> bool:
        """Whether the loaded unit takes no room temperature from us (#431).

        Only known while the entry is loaded; otherwise the form stays as it
        is for every other unit.
        """
        data = getattr(self.config_entry, "runtime_data", None)
        return (
            self.config_entry.state is config_entries.ConfigEntryState.LOADED
            and data is not None
            and data.device.reduced_status_block
        )

    def _rendered_option_keys(self) -> set[str]:
        """The option keys this form shows for the current configuration.

        Deliberately derived from the saved options - the same input the
        schema is built from - rather than recorded while building it: the
        save path needs to know what the form could not have collected, and
        answering that from state carried between the two halves is one
        forgotten assignment away from silently dropping settings.
        """
        keys = {
            CONF_AVAILABILITY_RETRY_LIMIT,
            CONF_FIRMWARE_UPDATE_CHECK,
            CONF_SERVICE_DATA_REQUESTS,
            CONF_EXTERNAL_TEMPERATURE_SOURCE,
            CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE,
            CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET,
            CONF_TARGET_OFFSET,
            CONF_TARGET_OFFSET_COOL,
            CONF_TARGET_OFFSET_HEAT,
            CONF_INDOOR_OFFSET,
            CONF_OUTDOOR_OFFSET,
        }
        if self._reduced_status_block:
            # Nothing to offer a source for. One that is already set stays in
            # the form, or the repair that asks for its removal would send the
            # user to a place where it cannot be removed.
            keys -= {
                CONF_EXTERNAL_TEMPERATURE_SOURCE,
                CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE,
                CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET,
                CONF_OVERSHOOT_COOL,
                CONF_OVERSHOOT_DRY,
                CONF_OVERSHOOT_HEAT,
            }
            if self._source_configured:
                keys.add(CONF_EXTERNAL_TEMPERATURE_SOURCE)
        elif self._source_configured:
            keys |= {
                CONF_OVERSHOOT_COOL,
                CONF_OVERSHOOT_DRY,
                CONF_OVERSHOOT_HEAT,
                CONF_PREDICTIVE_HEATING,
                CONF_PREDICTIVE_HEATING_MAX,
            }
        return keys

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            # Sections hand their fields back nested under the section key,
            # while everything that reads an option reads it flat off
            # entry.options - so the shape is flattened straight back out and
            # the stored options stay exactly what they have always been.
            data: dict[str, Any] = {}
            for key, value in user_input.items():
                if isinstance(value, dict):
                    data.update(value)
                else:
                    data[key] = value
            # A field the form did not show cannot be collected from it, and
            # async_create_entry replaces the options wholesale rather than
            # merging - so an unrendered value has to be carried over by hand
            # or it is dropped. That is how the overshoot figures survive
            # removing the source that hides them. A field that was shown and
            # left empty is meant to be empty and is not carried over.
            rendered_keys = self._rendered_option_keys()
            if SECTION_PREDICTIVE_HEATING not in user_input:
                # The optional section can be omitted on an unrelated edit.
                rendered_keys -= {
                    CONF_PREDICTIVE_HEATING,
                    CONF_PREDICTIVE_HEATING_MAX,
                }
            for key, value in self.config_entry.options.items():
                if key not in rendered_keys:
                    data.setdefault(key, value)
            return self.async_create_entry(title="", data=data)

        options = self.config_entry.options

        def degrees(limit: float, step: float) -> selector.NumberSelector:
            """A correction in degrees, as a number box.

            A bare float leaves the step to the browser, which is a whole
            degree - and every field in this form is a correction that is read
            in fractions of one. The step is what the value can still change
            downstream, so each caller passes its own. Off-grid values already
            stored keep loading either way: the selector holds the range, not
            the step.
            """
            return selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=-limit,
                    max=limit,
                    step=step,
                    mode=selector.NumberSelectorMode.BOX,
                    unit_of_measurement=UnitOfTemperature.CELSIUS,
                )
            )

        # Half a degree, because that is the setpoint's own resolution - and
        # most units round that up to the next whole one anyway (see the
        # field's description), so a finer step here would promise a precision
        # the setpoint does not have.
        offset_range_validator = degrees(5.0, 0.5)
        # Negative allowed, though overshooting is what everyone has measured
        # so far: a unit that stops short of the setting instead needs the
        # correction the other way, and there is no reason to make that
        # impossible before anyone has looked.
        # A quarter degree is where this one stops mattering: the room
        # temperature byte it corrects carries 0.25 K steps, and the source
        # value entering that sum has already been snapped to the same grid
        # (see AircoClimate._external_temperature_from_source_state), so a
        # finer correction is rounded away for every reading rather than only
        # for some.
        overshoot_validator = degrees(OVERSHOOT_MAX, 0.25)

        def temperature_sensor() -> selector.EntitySelector:
            """The picker both sources share."""
            return selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="sensor",
                    device_class="temperature",
                    # This integration's own temperature sensors report the
                    # injected value back while an override is armed, so
                    # picking one would feed the override into itself - and
                    # with an overshoot set, walk it away from the room by
                    # that much per poll.
                    # EntitySelector rejects an excluded entity on submit, not
                    # just in the picker, so this is the enforcement and not
                    # only a convenience.
                    exclude_entities=self._own_entity_ids(),
                )
            )

        source_fields: dict[Any, Any] = {
            # Keep this optional without a default: an omitted source must
            # stay omitted, rather than becoming a falsey value that
            # unnecessarily changes the saved options shape.
            vol.Optional(
                CONF_EXTERNAL_TEMPERATURE_SOURCE,
                description={
                    "suggested_value": options.get(CONF_EXTERNAL_TEMPERATURE_SOURCE)
                },
            ): temperature_sensor(),
        }
        if not self._reduced_status_block:
            source_fields.update(
                {
                    # Takes over while the main source is unavailable or unusable. Same
                    # omitted-means-unset rule as the main source.
                    vol.Optional(
                        CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE,
                        description={
                            "suggested_value": options.get(
                                CONF_EXTERNAL_TEMPERATURE_FALLBACK_SOURCE
                            )
                        },
                    ): temperature_sensor(),
                    # For a fallback that measures somewhere else than the main source
                    # (another room, a different height); only used with a fallback.
                    vol.Optional(
                        CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET,
                        default=options.get(
                            CONF_EXTERNAL_TEMPERATURE_FALLBACK_OFFSET, 0.0
                        ),
                    ): degrees(10.0, 0.1),
                }
            )
        # Tied to the source picker on purpose, and not because the correction
        # needs one: ExternalTemperatureFeed.corrected() bends whatever value is
        # armed, including one set from the action. A source entity is what
        # makes the corrections worth offering - it is watched, so a reading
        # that goes unavailable or unusable clears the override and hands the
        # unit back to its own sensor, while a value armed from the action
        # stays until something clears it. Showing the fields without a source
        # would recommend the arrangement that has no fallback (#218). They
        # appear once a source is picked and saved - a form cannot rebuild
        # itself while it is open.
        if self._source_configured and not self._reduced_status_block:
            source_fields.update(
                {
                    # Cooling starts at the figure four units have measured:
                    # their thermostat band stops 0.25-0.75 K past the
                    # setting once the reading reaches the unit on the
                    # manufacturer's scale (#218), so the field opens on a
                    # number that is roughly right instead of on one that is
                    # certainly wrong. It is a pre-fill and nothing more: the
                    # correction applies once the form is saved, and the
                    # feed's overshoot still reads 0 until then, so nobody's
                    # regulation moves without them seeing the value first.
                    # Heating has looked symmetric around the setting wherever
                    # it has been measured, so there is no figure to offer -
                    # and the one dry measurement so far needed no correction
                    # beyond the scale itself, so dry opens on zero as a
                    # measured figure rather than a placeholder.
                    vol.Optional(
                        key, default=options.get(key, suggested)
                    ): overshoot_validator
                    for key, suggested in (
                        (CONF_OVERSHOOT_COOL, 0.5),
                        (CONF_OVERSHOOT_DRY, 0.0),
                        (CONF_OVERSHOOT_HEAT, 0.0),
                    )
                }
            )

        setpoint_fields: dict[Any, Any] = {
            vol.Optional(
                CONF_TARGET_OFFSET,
                default=options.get(CONF_TARGET_OFFSET, 0.0),
            ): offset_range_validator,
        }
        # target_offset_cool/heat are optional per-mode overrides that must
        # stay "unset" (None) unless the user explicitly fills them in - a
        # default= here would coerce a blank field to 0.0 and defeat the
        # fallback-to-target_offset resolution in climate.py. suggested_value
        # (not default=) pre-fills the displayed value without forcing one
        # when absent.
        setpoint_fields.update(
            {
                vol.Optional(
                    key,
                    description={"suggested_value": options.get(key)},
                ): vol.Any(None, offset_range_validator)
                for key in (CONF_TARGET_OFFSET_COOL, CONF_TARGET_OFFSET_HEAT)
            }
        )

        # A tenth here, unlike the fields above: these two correct a reading on
        # its way to being displayed, so nothing rounds them off afterwards.
        sensor_offset_validator = degrees(15.0, 0.1)
        sensor_fields: dict[Any, Any] = {
            vol.Optional(
                key,
                default=options.get(key, 0.0),
            ): sensor_offset_validator
            for key in (CONF_INDOOR_OFFSET, CONF_OUTDOOR_OFFSET)
        }

        sections: dict[Any, Any] = {}
        if not self._reduced_status_block or self._source_configured:
            sections[vol.Required(SECTION_INDOOR_TEMPERATURE_SOURCE)] = section(
                vol.Schema(source_fields),  # type: ignore[arg-type]
                {"collapsed": False},
            )
        if self._source_configured and not self._reduced_status_block:
            # A section default makes the frontend skip its fields' defaults.
            sections[vol.Optional(SECTION_PREDICTIVE_HEATING)] = section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_PREDICTIVE_HEATING,
                            default=options.get(CONF_PREDICTIVE_HEATING, False),
                        ): bool,
                        vol.Optional(
                            CONF_PREDICTIVE_HEATING_MAX,
                            default=options.get(
                                CONF_PREDICTIVE_HEATING_MAX,
                                DEFAULT_MAX_PREDICTIVE_OFFSET,
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.25,
                                max=MAX_PREDICTIVE_OFFSET,
                                step=0.25,
                                mode=selector.NumberSelectorMode.BOX,
                                unit_of_measurement=UnitOfTemperature.CELSIUS,
                            )
                        ),
                    }
                ),  # type: ignore[arg-type]
                {"collapsed": True},
            )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(  # type: ignore[arg-type]
                {
                    # Floor, not a free number: values below the minimum were
                    # the reason this option kept needing correcting in
                    # migrations. Raising it stays available for weak links.
                    vol.Required(
                        CONF_AVAILABILITY_RETRY_LIMIT,
                        default=options.get(
                            CONF_AVAILABILITY_RETRY_LIMIT,
                            AVAILABILITY_FAILURE_LIMIT_MIN,
                        ),
                    ): vol.All(
                        vol.Coerce(int), vol.Range(min=AVAILABILITY_FAILURE_LIMIT_MIN)
                    ),
                    vol.Required(
                        CONF_FIRMWARE_UPDATE_CHECK,
                        default=options.get(CONF_FIRMWARE_UPDATE_CHECK, False),
                    ): bool,
                    vol.Required(
                        CONF_SERVICE_DATA_REQUESTS,
                        default=options.get(CONF_SERVICE_DATA_REQUESTS, True),
                    ): bool,
                    **sections,
                    # Collapsed once a source is in use: the overshoot above is
                    # the right lever then, and these two stack with it if both
                    # are set. Still shown, because they keep working - what
                    # they correct is the unit's own sensor bias, which is out
                    # of the loop while the unit regulates on a supplied value.
                    vol.Required(SECTION_SETPOINT_OFFSETS): section(
                        vol.Schema(setpoint_fields),  # type: ignore[arg-type]
                        {"collapsed": self._source_configured},
                    ),
                    vol.Required(SECTION_SENSOR_OFFSETS): section(
                        vol.Schema(sensor_fields),  # type: ignore[arg-type]
                        {"collapsed": True},
                    ),
                },
            ),
        )


class OutdoorUnitOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Options of a shared outdoor unit: a meter to split across its members.

    With a reload, like the module's options: the estimate is built while the
    entry sets up (power_estimate.py), and so are its entities - which is also
    what removes them when the power sensor is cleared.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the meters and the idle fan's power range."""
        errors: dict[str, str] = {}
        if user_input is not None:
            lowest = user_input.get(CONF_FAN_POWER_MIN, DEFAULT_FAN_POWER_MIN)
            highest = user_input.get(CONF_FAN_POWER_MAX, DEFAULT_FAN_POWER_MAX)
            if user_input.get(CONF_ENERGY_SENSOR) and not user_input.get(
                CONF_POWER_SENSOR
            ):
                errors[CONF_POWER_SENSOR] = "energy_needs_power"
            elif lowest > highest:
                errors[CONF_FAN_POWER_MAX] = "fan_power_range"
            else:
                return self.async_create_entry(title="", data=user_input)

        options = user_input or self.config_entry.options

        def meter(device_class: str) -> selector.EntitySelector:
            return selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="sensor", device_class=device_class
                )
            )

        watts = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0,
                max=200,
                step=1,
                mode=selector.NumberSelectorMode.BOX,
                unit_of_measurement="W",
            )
        )
        return self.async_show_form(
            step_id="outdoor_unit",
            data_schema=vol.Schema(  # type: ignore[arg-type]
                {
                    # Optional without a default, so clearing one stores nothing.
                    vol.Optional(
                        CONF_POWER_SENSOR,
                        description={"suggested_value": options.get(CONF_POWER_SENSOR)},
                    ): meter("power"),
                    vol.Optional(
                        CONF_ENERGY_SENSOR,
                        description={
                            "suggested_value": options.get(CONF_ENERGY_SENSOR)
                        },
                    ): meter("energy"),
                    vol.Required(
                        CONF_FAN_POWER_MIN,
                        default=options.get(CONF_FAN_POWER_MIN, DEFAULT_FAN_POWER_MIN),
                    ): watts,
                    vol.Required(
                        CONF_FAN_POWER_MAX,
                        default=options.get(CONF_FAN_POWER_MAX, DEFAULT_FAN_POWER_MAX),
                    ): watts,
                }
            ),
            errors=errors,
        )

    async def async_step_outdoor_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The form's own step id, so it has texts of its own."""
        return await self.async_step_init(user_input)


# pylint: disable=too-few-public-methods


class KnownError(exceptions.HomeAssistantError):
    """Base class for errors known to this config flow.

    Deliberately not a HomeAssistantError: none of these leaves the flow, so
    error_name is a key under "error" in strings.json rather than a
    translation key, and applies_to_field falls back to CONF_BASE.
    """

    error_name = "unknown_error"
    applies_to_field = CONF_BASE

    def __init__(self, *args: object, **kwargs: str) -> None:
        """Keep the placeholders the message needs alongside the error."""
        super().__init__(*args)
        self._extra_info = kwargs

    def get_errors_and_placeholders(
        self, schema: Any
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Return dicts of errors and description_placeholders, for adding to async_show_form."""
        key = self.applies_to_field
        # An error only shows if its key is in the form; anything else falls
        # back to CONF_BASE.
        if key not in {k.schema for k in schema}:
            key = CONF_BASE
        return ({key: self.error_name}, self._extra_info or {})


class CannotConnect(KnownError):
    """Error to indicate we cannot connect."""

    error_name = "cannot_connect"


class InvalidHost(KnownError):
    """Error to indicate there is an invalid hostname."""

    error_name = "invalid_host"
    applies_to_field = CONF_HOST


class HostAlreadyConfigured(KnownError):
    """Error to indicate there is a duplicate hostname."""

    error_name = "host_already_configured"
    applies_to_field = CONF_HOST


class TooManyDevicesRegistered(KnownError):
    """Error to indicate that there are too many devices registered."""

    error_name = "too_many_devices_registered"
    applies_to_field = CONF_BASE
