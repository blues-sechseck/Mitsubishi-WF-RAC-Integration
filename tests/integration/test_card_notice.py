"""Tests for the one-time notification that points to the system card."""

from typing import Any

from custom_components.mitsubishi_wf_rac import card
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant


def _shown(hass: HomeAssistant) -> dict[str, Any]:
    return persistent_notification._async_get_or_create_notifications(hass)


async def test_notice_is_shown_once_per_run(hass: HomeAssistant):
    """A second outdoor unit in the same run does not add a second notification."""
    await card.async_announce_card(hass)
    await card.async_announce_card(hass)
    assert list(_shown(hass)) == [card.NOTICE_ID]


async def test_dismissed_notice_stays_away(
    hass: HomeAssistant, hass_storage: dict[str, Any]
):
    """Dismissing stores the flag, so the next run shows nothing."""
    await card.async_announce_card(hass)
    persistent_notification.async_dismiss(hass, card.NOTICE_ID)
    await hass.async_block_till_done()
    assert hass_storage["mitsubishi_wf_rac.notices"]["data"] == {"system_card": True}

    hass.data.pop("mitsubishi_wf_rac_card_announced")
    await card.async_announce_card(hass)
    assert card.NOTICE_ID not in _shown(hass)


async def test_undismissed_notice_comes_back(
    hass: HomeAssistant, hass_storage: dict[str, Any]
):
    """A restart clears notifications; one nobody dismissed is shown again."""
    await card.async_announce_card(hass)
    assert "mitsubishi_wf_rac.notices" not in hass_storage

    persistent_notification._async_get_or_create_notifications(hass).clear()
    hass.data.pop("mitsubishi_wf_rac_card_announced")
    await card.async_announce_card(hass)
    assert card.NOTICE_ID in _shown(hass)


async def test_notice_follows_the_language(hass: HomeAssistant):
    """The text is picked from the instance language, with English as fallback."""
    hass.config.language = "zh-Hant"
    assert card._notice_text(hass.config.language)[0] == card.NOTICE["zh-hant"][0]
    assert card._notice_text("pt-BR")[0] == card.NOTICE["en"][0]
    assert card._README in card._notice_text("de")[1]
