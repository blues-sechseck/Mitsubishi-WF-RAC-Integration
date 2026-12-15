"""What is on its way out, and how the user is told.

Two kinds of thing are deprecated: two entity actions that repeat the climate
entity's own, and a set of entities that repeat the climate entity or show a
value that never changes. The actions keep working and raise a repair when they
are used. The entities are no longer created for anybody who does not already
have them; one that exists and is enabled keeps working, and raises a repair
only if an automation or script refers to it - an entity that merely sits on a
dashboard is not something Home Assistant can see, so it gets no repair.
"""

from __future__ import annotations

import logging

from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.start import async_at_started

from .const import (
    ATTR_DEVICE_ID,
    ATTR_TARGET_TEMPERATURE,
    CONF_AIRCO_ID,
    CONF_OPERATOR_ID,
    DEPRECATION_REMOVAL_VERSION,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_DISABLED_BY_USER_OR_US = (
    er.RegistryEntryDisabler.USER,
    er.RegistryEntryDisabler.INTEGRATION,
)


def deprecated_action_issue_id(action: str) -> str:
    """Repair-issue id for a deprecated action, one per action."""
    return f"deprecated_action_{action}"


@callback
def async_report_deprecated_action(
    hass: HomeAssistant, action: str, replacement: str
) -> None:
    """Raise the repair for a deprecated action that has just been called.

    Not persistent: it comes back the next time the action is used, which is
    exactly when it is still needed. The warning is logged once per run, when
    the issue is first created, not on every call.
    """
    issue_id = deprecated_action_issue_id(action)
    if ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None:
        _LOGGER.warning(
            "The action %s.%s is deprecated and will be removed no earlier than "
            "%s, use %s instead",
            DOMAIN,
            action,
            DEPRECATION_REMOVAL_VERSION,
            replacement,
        )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="deprecated_action",
        translation_placeholders={
            "action": f"{DOMAIN}.{action}",
            "replacement": replacement,
            "removal_version": DEPRECATION_REMOVAL_VERSION,
        },
    )


# The climate action and attribute that take over each deprecated select. The
# select's options are the climate entity's mode values, so they carry over
# unchanged.
_SELECT_REPLACEMENTS: dict[str, tuple[str, str]] = {
    "horizontal-swing-direction": (
        "climate.set_swing_horizontal_mode",
        "swing_horizontal_mode",
    ),
    "vertical-swing-direction": ("climate.set_swing_mode", "swing_mode"),
    "fan-speed": ("climate.set_fan_mode", "fan_mode"),
}


def deprecated_entity_unique_ids(airco_id_lower: str) -> dict[str, dict[str, str]]:
    """The deprecated entities, per domain: unique id to repair translation key.

    Built the way each entity class builds its own; the tests hold the two to
    each other.
    """
    prefix = f"{DOMAIN}-{airco_id_lower}"
    return {
        "select": {
            f"{prefix}-{slug}": "deprecated_select" for slug in _SELECT_REPLACEMENTS
        }
        | {f"{prefix}-home-leave-mode": "deprecated_home_leave_select"},
        "sensor": {
            f"{prefix}-{ATTR_TARGET_TEMPERATURE}-sensor": (
                "deprecated_target_temperature_sensor"
            ),
            **{
                f"{prefix}-{kind}-sensor": "deprecated_identifier_sensor"
                for kind in (CONF_AIRCO_ID, CONF_OPERATOR_ID, ATTR_DEVICE_ID, CONF_HOST)
            },
        },
    }


def deprecated_entity_issue_id(unique_id: str) -> str:
    """Repair-issue id for a deprecated entity, derived from its unique id.

    Derived from the unique id rather than the entity id so that it can be
    cleared after the entity is gone from the registry.
    """
    return f"deprecated_entity_{unique_id}"


def deprecated_entity_wanted(
    hass: HomeAssistant, entry_id: str, domain: str, unique_id: str | None
) -> bool:
    """Whether a platform should still create this deprecated entity.

    Only for one that is already registered to this entry and not switched
    off. A disabled one is dropped from the registry here, since a platform
    that no longer creates it would otherwise leave it behind as an entity
    that is never restored.
    """
    if unique_id is None:
        return False
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
    if entity_id is None:
        return False
    entity = registry.async_get(entity_id)
    if entity is None or entity.config_entry_id != entry_id:
        return False
    if entity.disabled_by in _DISABLED_BY_USER_OR_US:
        _LOGGER.debug("Removing %s: deprecated and disabled", entity_id)
        registry.async_remove(entity_id)
        return False
    return True


def _referenced_by(hass: HomeAssistant, entity_id: str) -> list[str]:
    """The automations and scripts that refer to the entity."""
    # Imported here: these are only there once the components are loaded, and
    # neither is a dependency of this integration.
    from homeassistant.components.automation import (  # noqa: PLC0415
        automations_with_entity,
    )
    from homeassistant.components.script import scripts_with_entity  # noqa: PLC0415

    return [
        *automations_with_entity(hass, entity_id),
        *scripts_with_entity(hass, entity_id),
    ]


def _replacement_placeholders(airco_id_lower: str, unique_id: str) -> dict[str, str]:
    """The climate action and attribute for a deprecated select, else none."""
    slug = unique_id.removeprefix(f"{DOMAIN}-{airco_id_lower}-")
    if slug not in _SELECT_REPLACEMENTS:
        return {}
    action, attribute = _SELECT_REPLACEMENTS[slug]
    return {"climate_action": action, "climate_attribute": attribute}


@callback
def async_update_deprecated_entity_issues(
    hass: HomeAssistant, entry_id: str, airco_id_lower: str
) -> None:
    """Raise or clear the repair of every deprecated entity of this unit.

    A repair exists exactly while the entity is enabled and an automation or
    script refers to it.
    """
    registry = er.async_get(hass)
    climate_entity = (
        registry.async_get_entity_id("climate", DOMAIN, airco_id_lower) or "climate"
    )
    for domain, issues in deprecated_entity_unique_ids(airco_id_lower).items():
        for unique_id, translation_key in issues.items():
            issue_id = deprecated_entity_issue_id(unique_id)
            entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
            entity = registry.async_get(entity_id) if entity_id else None
            users = (
                _referenced_by(hass, entity.entity_id)
                if entity is not None
                and entity.config_entry_id == entry_id
                and entity.disabled_by is None
                else []
            )
            if entity is None or not users:
                ir.async_delete_issue(hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=translation_key,
                translation_placeholders={
                    "entity_id": entity.entity_id,
                    "climate_entity": climate_entity,
                    "used_by": ", ".join(users),
                    "removal_version": DEPRECATION_REMOVAL_VERSION,
                    **_replacement_placeholders(airco_id_lower, unique_id),
                },
            )


@callback
def async_delete_deprecated_entity_issues(
    hass: HomeAssistant, airco_id_lower: str
) -> None:
    """Clear the repairs of a unit whose entry is gone."""
    for issues in deprecated_entity_unique_ids(airco_id_lower).values():
        for unique_id in issues:
            ir.async_delete_issue(hass, DOMAIN, deprecated_entity_issue_id(unique_id))


@callback
def async_schedule_deprecated_entity_issues(
    hass: HomeAssistant, entry_id: str, airco_id_lower: str
) -> CALLBACK_TYPE:
    """Check the references once Home Assistant has started.

    Automations and scripts are loaded after the integrations, so asking
    during setup would find nobody referring to anything. Returns the
    unsubscribe callable.
    """

    @callback
    def _check(_hass: HomeAssistant) -> None:
        async_update_deprecated_entity_issues(hass, entry_id, airco_id_lower)

    return async_at_started(hass, _check)
