"""Tests for how the system card reaches the frontend."""

from pathlib import Path
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mitsubishi_wf_rac import card
from custom_components.mitsubishi_wf_rac.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component


def _serve(hass: HomeAssistant) -> MagicMock:
    """Pretend the frontend and the web server are set up."""
    hass.config.components.add("frontend")
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    return hass.http


async def test_card_is_registered_once(hass: HomeAssistant):
    """The static path and the extra module are added once per instance, however
    often the integration is set up.
    """
    http = _serve(hass)
    with patch.object(card, "add_extra_js_url") as add_url:
        assert await async_setup_component(hass, DOMAIN, {})
        await card.async_register_card(hass)
        await card.async_register_card(hass)

    http.async_register_static_paths.assert_awaited_once()
    (config,) = http.async_register_static_paths.await_args.args[0]
    assert config.url_path == card.CARD_URL
    assert Path(config.path).is_file()
    add_url.assert_called_once()
    url = add_url.call_args.args[1]
    assert url.startswith(f"{card.CARD_URL}?v=")


async def test_card_url_changes_with_the_file(hass: HomeAssistant):
    """A changed card under an unchanged version still gets a new URL, so a
    browser does not keep the old file.
    """
    _serve(hass)
    with (
        patch.object(card, "add_extra_js_url") as add_url,
        patch.object(card, "_card_digest", return_value="0123abcd"),
    ):
        assert await async_setup_component(hass, DOMAIN, {})
        await card.async_register_card(hass)

    assert add_url.call_args.args[1].endswith("-0123abcd")


async def test_card_is_skipped_without_a_frontend(hass: HomeAssistant):
    """A headless install has nothing to serve the card to."""
    with patch.object(card, "add_extra_js_url") as add_url:
        assert await async_setup_component(hass, DOMAIN, {})

    add_url.assert_not_called()


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_card_script_parses():
    """A syntax error would only show up as a missing card in the browser."""
    result = subprocess.run(
        ["node", "--check", str(card.CARD_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
