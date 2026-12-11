# Outside-in test suite

The files under `mitsubishi_wf_rac/` test the integration from the outside, in
the style of Home Assistant Core's own tests: `Repository` is patched, the entry
is set up through `hass.config_entries.async_setup()`, and every assertion is
made on `hass.states` or through `hass.services.async_call()`. They are not a
replacement for `tests/unit` and `tests/integration` — those reach into the
coordinator and cover protocol paths these tests do not touch at all.

The tests drive the library through `async_get_status`, `async_send_command`,
`async_register` and `async_unregister`. The integration still calls the older
methods, so the `mock_repository` fixture in `conftest.py` answers those by
delegating to the async mock the tests configure (see the adapter block there).

The directory has to keep its `components/mitsubishi_wf_rac` shape:
`pytest-homeassistant-custom-component` resolves a fixture path relative to the
calling module, and `load_json_object_fixture` finds `fixtures/` next to the
test that way.

## Why this does not run on the floor

The tests use test helpers that the oldest supported Home Assistant does not
have — on HA 2026.4, `DeviceRegistry.async_get_device_by_identifier` accounts
for four failures on its own. Raising the floor for a test helper would cost
1,900 installations their upgrade, so this suite runs in the `current` job only.
The floor stays guarded by `tests/unit` and `tests/integration`, which run in
both.
