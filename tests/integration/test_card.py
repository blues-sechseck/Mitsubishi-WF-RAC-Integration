"""Tests for how the system card reaches the frontend."""

import json
from pathlib import Path
import shutil
import subprocess
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mitsubishi_wf_rac import card
from custom_components.mitsubishi_wf_rac.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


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


@needs_node
def test_card_script_parses():
    """A syntax error would only show up as a missing card in the browser."""
    result = subprocess.run(
        ["node", "--check", str(card.CARD_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


# The card is a browser module without exports, so the script runs with the few
# browser globals it touches on load and hands out the function under test.
_MODEL_SCRIPT = """
const [source, input] = JSON.parse(require("fs").readFileSync(0, "utf8"));
globalThis.HTMLElement = class {};
globalThis.window = globalThis;
globalThis.customElements = { get: () => true };
const build = new Function(source + "; return buildModel;")();
const { hass, config } = input;
console.log(JSON.stringify(build(hass, config, "overview")));
"""


def _build_model(
    devices: dict[str, str | None],
    entities: list[tuple[str, str, str, str]],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the card's model for devices (id -> via) and entities
    (entity_id, device, platform, translation_key).
    """
    hass = {
        "language": "en",
        "devices": {
            key: {"id": key, "name": key, "via_device_id": via}
            for key, via in devices.items()
        },
        "entities": {
            entity_id: {
                "entity_id": entity_id,
                "device_id": device,
                "platform": platform,
                "translation_key": key,
            }
            for entity_id, device, platform, key in entities
        },
        "states": {
            entity_id: {"state": "42", "attributes": {}} for entity_id, *_ in entities
        },
    }
    result = subprocess.run(
        ["node", "-e", _MODEL_SCRIPT],
        input=json.dumps(
            [card.CARD_PATH.read_text(), {"hass": hass, "config": config or {}}]
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _indoor(name: str) -> list[tuple[str, str, str, str]]:
    return [
        (f"climate.{name}", name, DOMAIN, "airco"),
        (f"sensor.{name}_hz", name, DOMAIN, "compressor_frequency"),
    ]


_WRAPPER = ("climate.wrapper", "wrapper", "better_thermostat", "wrapper")


@needs_node
@pytest.mark.parametrize("config", [{}, {"outdoor_unit": "study"}])
def test_card_draws_a_single_split_from_its_indoor_unit(config: dict[str, Any]):
    """The one unit is both sides, and a foreign device linked to it is neither."""
    model = _build_model(
        {"study": None, "wrapper": "study"}, [*_indoor("study"), _WRAPPER], config
    )
    assert model["outdoor"]["name"] == "Outdoor unit"
    assert model["outdoor"]["frequency"] == "42"
    assert [member["climate"] for member in model["members"]] == ["climate.study"]


@needs_node
def test_card_lists_only_our_devices_under_an_outdoor_unit():
    """Any integration may link its device to the outdoor unit."""
    model = _build_model(
        {"outdoor": None, "bed": "outdoor", "living": "outdoor", "wrapper": "outdoor"},
        [
            ("sensor.outdoor_hz", "outdoor", DOMAIN, "compressor_frequency"),
            *_indoor("bed"),
            *_indoor("living"),
            _WRAPPER,
        ],
    )
    assert model["outdoor"]["name"] == "outdoor"
    assert [member["name"] for member in model["members"]] == ["bed", "living"]


@needs_node
def test_card_does_not_guess_between_single_splits():
    """Which of several ungrouped units is meant is up to the configuration."""
    model = _build_model(
        {"bed": None, "living": None}, [*_indoor("bed"), *_indoor("living")]
    )
    assert model["outdoor"] is None
