"""Serving the system card and loading it into every dashboard.

The card ships inside the integration, so the frontend has to be told about
it: the file is exposed as a static path and added as an extra module, which
saves the user from adding a dashboard resource by hand.
"""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig  # type: ignore[attr-defined]
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CARD_FILE = "mitsubishi-wf-rac-system-card.js"
CARD_URL = f"/{DOMAIN}/{CARD_FILE}"
CARD_PATH = Path(__file__).parent / "frontend" / CARD_FILE
_DATA_KEY = f"{DOMAIN}_card_registered"


async def async_register_card(hass: HomeAssistant) -> None:
    """Expose the card and load it once per Home Assistant instance.

    Skipped where there is no frontend or web server to serve it to (a
    headless install); the integration itself does not need either.
    """
    if hass.data.get(_DATA_KEY):
        return
    if "frontend" not in hass.config.components or getattr(hass, "http", None) is None:
        _LOGGER.debug("No frontend or web server, not registering the system card")
        return
    hass.data[_DATA_KEY] = True

    integration = await async_get_integration(hass, DOMAIN)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=False)]
    )
    # The version in the query string makes the browser fetch the file again
    # after an update.
    add_extra_js_url(hass, f"{CARD_URL}?v={integration.version}")
    _LOGGER.debug("Registered the system card %s", CARD_URL)
