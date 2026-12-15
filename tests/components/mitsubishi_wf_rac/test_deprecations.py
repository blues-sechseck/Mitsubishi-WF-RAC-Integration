"""Test the deprecated actions and entities.

The actions keep working and raise a repair when used. The entities are no
longer created for a new installation; one that is already registered and
enabled stays, and gets a repair only while an automation or script refers
to it.
"""

from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pywfrac import AirconCommands

from custom_components.mitsubishi_wf_rac.const import (
    DEPRECATION_REMOVAL_VERSION,
    DOMAIN,
)
from custom_components.mitsubishi_wf_rac.deprecations import (
    async_update_deprecated_entity_issues,
    deprecated_action_issue_id,
    deprecated_entity_issue_id,
    deprecated_entity_unique_ids,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from . import AIRCO_ID

CLIMATE = "climate.living_room"
FAN_SELECT = f"{DOMAIN}-{AIRCO_ID}-fan-speed"
AIRCO_ID_SENSOR = f"{DOMAIN}-{AIRCO_ID}-airco_id-sensor"
TARGET_SENSOR = f"{DOMAIN}-{AIRCO_ID}-target_temperature-sensor"
HOME_LEAVE_SELECT = f"{DOMAIN}-{AIRCO_ID}-home-leave-mode"


def _all_deprecated() -> list[tuple[str, str]]:
    return [
        (domain, unique_id)
        for domain, issues in deprecated_entity_unique_ids(AIRCO_ID).items()
        for unique_id in issues
    ]


def _register(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    domain: str,
    unique_id: str,
    disabled_by: er.RegistryEntryDisabler | None = None,
) -> str:
    """Register an entity as an earlier release left it behind."""
    entry.add_to_hass(hass)
    return (
        er.async_get(hass)
        .async_get_or_create(
            domain,
            DOMAIN,
            unique_id,
            config_entry=entry,
            disabled_by=disabled_by,
        )
        .entity_id
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("init_integration")
async def test_a_new_entry_creates_none_of_the_deprecated_entities(
    hass: HomeAssistant,
) -> None:
    """Nothing deprecated is registered, while its neighbours still are."""
    registry = er.async_get(hass)
    for domain, unique_id in _all_deprecated():
        assert registry.async_get_entity_id(domain, DOMAIN, unique_id) is None
    assert registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{AIRCO_ID}-updated_by-sensor"
    )


async def test_the_unique_ids_are_the_ones_the_entities_build(
    hass: HomeAssistant, mock_repository: MagicMock, mock_config_entry: MockConfigEntry
) -> None:
    """The list the registry checks and the entities are built from agree."""
    for domain, unique_id in _all_deprecated():
        _register(hass, mock_config_entry, domain, unique_id)

    await _setup(hass, mock_config_entry)

    registry = er.async_get(hass)
    for domain, unique_id in _all_deprecated():
        entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
        assert entity_id is not None, unique_id
        assert hass.states.get(entity_id) is not None, unique_id


@pytest.mark.parametrize(
    "disabled_by", [er.RegistryEntryDisabler.USER, er.RegistryEntryDisabler.INTEGRATION]
)
async def test_a_disabled_deprecated_entity_is_removed(
    hass: HomeAssistant,
    mock_repository: MagicMock,
    mock_config_entry: MockConfigEntry,
    disabled_by: er.RegistryEntryDisabler,
) -> None:
    """Disabled means nobody uses it, so it is not carried into the next release."""
    for domain, unique_id in _all_deprecated():
        _register(hass, mock_config_entry, domain, unique_id, disabled_by)

    await _setup(hass, mock_config_entry)

    registry = er.async_get(hass)
    for domain, unique_id in _all_deprecated():
        assert registry.async_get_entity_id(domain, DOMAIN, unique_id) is None


async def test_an_enabled_deprecated_entity_is_kept(
    hass: HomeAssistant, mock_repository: MagicMock, mock_config_entry: MockConfigEntry
) -> None:
    """It keeps working, and with nothing referring to it there is no repair."""
    entity_id = _register(hass, mock_config_entry, "select", FAN_SELECT)

    await _setup(hass, mock_config_entry)

    assert hass.states.get(entity_id).state != "unavailable"
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, deprecated_entity_issue_id(FAN_SELECT)
        )
        is None
    )


async def test_a_repair_names_what_refers_to_the_entity(
    hass: HomeAssistant, mock_repository: MagicMock, mock_config_entry: MockConfigEntry
) -> None:
    """Only the entity an automation or script uses gets one."""
    entity_id = _register(hass, mock_config_entry, "select", FAN_SELECT)
    _register(hass, mock_config_entry, "sensor", TARGET_SENSOR)

    with (
        patch(
            "homeassistant.components.automation.automations_with_entity",
            side_effect=lambda _hass, wanted: (
                ["automation.night"] if wanted == entity_id else []
            ),
        ),
        patch(
            "homeassistant.components.script.scripts_with_entity",
            side_effect=lambda _hass, wanted: (
                ["script.morning"] if wanted == entity_id else []
            ),
        ),
    ):
        await _setup(hass, mock_config_entry)

    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, deprecated_entity_issue_id(FAN_SELECT))
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert not issue.is_fixable
    assert issue.translation_key == "deprecated_select"
    assert issue.translation_placeholders == {
        "entity_id": entity_id,
        "climate_entity": CLIMATE,
        "used_by": "automation.night, script.morning",
        "removal_version": DEPRECATION_REMOVAL_VERSION,
        "climate_action": "climate.set_fan_mode",
        "climate_attribute": "fan_mode",
    }
    assert (
        issues.async_get_issue(DOMAIN, deprecated_entity_issue_id(TARGET_SENSOR))
        is None
    )


async def test_a_stale_repair_is_cleared(
    hass: HomeAssistant, mock_repository: MagicMock, mock_config_entry: MockConfigEntry
) -> None:
    """The repair goes when nothing refers to the entity, or when it is gone."""
    entity_id = _register(hass, mock_config_entry, "select", FAN_SELECT)
    await _setup(hass, mock_config_entry)
    issues = ir.async_get(hass)
    issue_id = deprecated_entity_issue_id(FAN_SELECT)

    with patch(
        "homeassistant.components.automation.automations_with_entity",
        return_value=["automation.night"],
    ):
        async_update_deprecated_entity_issues(
            hass, mock_config_entry.entry_id, AIRCO_ID
        )
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    async_update_deprecated_entity_issues(hass, mock_config_entry.entry_id, AIRCO_ID)
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    with patch(
        "homeassistant.components.automation.automations_with_entity",
        return_value=["automation.night"],
    ):
        async_update_deprecated_entity_issues(
            hass, mock_config_entry.entry_id, AIRCO_ID
        )
        assert issues.async_get_issue(DOMAIN, issue_id) is not None
        er.async_get(hass).async_remove(entity_id)
        async_update_deprecated_entity_issues(
            hass, mock_config_entry.entry_id, AIRCO_ID
        )
    assert issues.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("action", "field_data", "replacement", "expected"),
    [
        pytest.param(
            "set_horizontal_swing_mode",
            "left_left",
            "climate.set_swing_horizontal_mode",
            {AirconCommands.WindDirectionLR: 1, AirconCommands.Entrust: False},
            id="horizontal",
        ),
        pytest.param(
            "set_vertical_swing_mode",
            "lowest",
            "climate.set_swing_mode",
            {AirconCommands.WindDirectionUD: 4, AirconCommands.Entrust: False},
            id="vertical",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_a_deprecated_action_still_works_and_raises_a_repair(
    hass: HomeAssistant,
    mock_repository: MagicMock,
    caplog: pytest.LogCaptureFixture,
    action: str,
    field_data: str,
    replacement: str,
    expected: dict[AirconCommands, object],
) -> None:
    """The command is sent as before; the repair names the way out, once logged."""
    for _ in range(2):
        await hass.services.async_call(
            DOMAIN,
            action,
            {"entity_id": CLIMATE, "swing_mode": field_data},
            blocking=True,
        )

    assert mock_repository.pending_params == expected
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, deprecated_action_issue_id(action)
    )
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert not issue.is_fixable
    assert issue.translation_placeholders == {
        "action": f"{DOMAIN}.{action}",
        "replacement": replacement,
        "removal_version": DEPRECATION_REMOVAL_VERSION,
    }
    assert caplog.text.count(f"The action {DOMAIN}.{action} is deprecated") == 1


@pytest.mark.parametrize(
    ("action", "value"),
    [
        pytest.param("set_horizontal_swing_mode", "up_down_auto", id="horizontal"),
        pytest.param("set_vertical_swing_mode", "left_left", id="vertical"),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_a_mode_the_unit_does_not_offer_is_a_validation_error(
    hass: HomeAssistant, mock_repository: MagicMock, action: str, value: str
) -> None:
    """A mode of the other axis is refused with a message, not a KeyError."""
    mock_repository.async_send_command.reset_mock()

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            action,
            {"entity_id": CLIMATE, "swing_mode": value},
            blocking=True,
        )

    mock_repository.async_send_command.assert_not_awaited()


async def test_the_home_leave_select_is_kept_and_reported_only_when_referenced(
    hass: HomeAssistant,
    mock_repository: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An enabled one stays; the repair names the climate way out, and only if used."""
    entity_id = _register(hass, mock_config_entry, "select", HOME_LEAVE_SELECT)
    await _setup(hass, mock_config_entry)
    issues = ir.async_get(hass)
    issue_id = deprecated_entity_issue_id(HOME_LEAVE_SELECT)

    assert hass.states.get(entity_id).state != "unavailable"
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    with patch(
        "homeassistant.components.script.scripts_with_entity",
        return_value=["script.leaving"],
    ):
        async_update_deprecated_entity_issues(
            hass, mock_config_entry.entry_id, AIRCO_ID
        )
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "deprecated_home_leave_select"
    assert issue.translation_placeholders == {
        "entity_id": entity_id,
        "climate_entity": CLIMATE,
        "used_by": "script.leaving",
        "removal_version": DEPRECATION_REMOVAL_VERSION,
    }
