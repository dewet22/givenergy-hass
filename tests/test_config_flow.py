"""Tests for the GivEnergy Local config flow."""

from unittest.mock import patch

from givenergy_modbus.exceptions import RefreshFailed, RefreshPartiallySucceeded
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT

from custom_components.givenergy_local.const import (
    CONF_BATTERY_DATA_ONLY,
    CONF_EXPERIMENTAL,
    CONF_EXPOSE_PER_CELL,
    CONF_SCAN_INTERVAL,
    CONF_WARN_CLOCK_DRIFT,
    DOMAIN,
    ExperimentalFeature,
)

VALID_USER_INPUT = {
    CONF_HOST: "192.168.1.100",
    CONF_PORT: 8899,
    CONF_SCAN_INTERVAL: 30,
}


async def test_form_renders(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {}


async def test_successful_setup_creates_entry(hass, mock_client):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID_USER_INPUT)
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert result["title"] == "GivEnergy SA1234G123"
    assert result["data"] == VALID_USER_INPUT


async def test_setup_with_battery_data_only_sets_option(hass, mock_client):
    """Ticking battery-data-only at add time lands in entry.options (where it's read
    everywhere), not data — so a parallel-mode AIO can be added without its
    inverter-level sensors ever being created then going unavailable (#95)."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**VALID_USER_INPUT, CONF_BATTERY_DATA_ONLY: True}
    )
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    # New installs also default per-cell exposure OFF (roll-ups only), written
    # explicitly so reads don't fall through to the legacy default-on (#179).
    assert result["options"] == {CONF_BATTERY_DATA_ONLY: True, CONF_EXPOSE_PER_CELL: False}
    assert CONF_BATTERY_DATA_ONLY not in result["data"]
    assert result["data"] == VALID_USER_INPUT


async def test_cannot_connect_shows_error(hass, mock_client):
    mock_client.connect.side_effect = ConnectionRefusedError()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID_USER_INPUT)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_partial_success_during_setup_returns_serial(hass, mock_client, mock_plant):
    """A partial poll during the connection test still identifies the inverter:
    the serial (device 0x32) is virtually always among the reads that succeeded."""
    mock_client.refresh.side_effect = RefreshPartiallySucceeded(
        "partial",
        plant=mock_plant,
        failures=[],
        cause=ExceptionGroup("reads", [TimeoutError()]),
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID_USER_INPUT)
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert result["title"] == "GivEnergy SA1234G123"


async def test_partial_without_serial_during_setup_shows_detection_failed(
    hass, mock_client, mock_plant
):
    """If the partial dropped the inverter read itself (no serial), there's no
    usable unique ID. The connection worked, so it reports detection_failed
    rather than blaming the IP/port (#95)."""
    mock_plant.inverter_serial_number = ""
    mock_client.refresh.side_effect = RefreshPartiallySucceeded(
        "partial",
        plant=mock_plant,
        failures=[],
        cause=ExceptionGroup("reads", [TimeoutError()]),
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID_USER_INPUT)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "detection_failed"}


async def test_refresh_failed_during_setup_shows_detection_failed(hass, mock_client):
    """A total read failure after a successful connect → detection_failed: the
    TCP link was fine, so "check the IP address and port" would mislead (#95 —
    a real Gateway spent a day misdiagnosed as a network problem)."""
    mock_client.refresh.side_effect = RefreshFailed(
        "link dead",
        failures=[],
        cause=ExceptionGroup("reads", [TimeoutError()]),
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID_USER_INPUT)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "detection_failed"}


async def test_connect_failure_during_setup_shows_cannot_connect(hass, mock_client):
    """A failure at the TCP-connect stage still blames the IP/port — the
    connect() boundary is what splits cannot_connect from detection_failed."""
    mock_client.connect.side_effect = OSError("connection refused")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID_USER_INPUT)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_duplicate_entry_aborted(hass, mock_client, mock_config_entry):
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], VALID_USER_INPUT)

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


async def test_reconfigure_form_is_prefilled(hass, mock_client, setup_integration):
    result = await setup_integration.start_reconfigure_flow(hass)

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure"
    # Suggested values are pre-filled from the entry's current data
    suggested = {
        key.schema: key.description.get("suggested_value")
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }
    assert suggested[CONF_HOST] == "192.168.1.100"
    assert suggested[CONF_SCAN_INTERVAL] == 30


async def test_reconfigure_updates_settings_without_retesting_connection(
    hass, mock_client, setup_integration
):
    """Changing only scan_interval should skip the explicit connection test."""
    mock_client.refresh.reset_mock()  # ignore the initial setup refresh
    mock_client.load_config.reset_mock()

    result = await setup_integration.start_reconfigure_flow(hass)
    new_input = {**VALID_USER_INPUT, CONF_SCAN_INTERVAL: 60}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new_input)
    await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert setup_integration.data[CONF_SCAN_INTERVAL] == 60

    # _test_connection (host/port change only) issues a bare refresh() with no
    # preceding load_config(); the post-reload coordinator always pairs the two
    # on its first (full) tick. Equal counts ⇒ _test_connection did not run.
    assert mock_client.refresh.call_count == mock_client.load_config.call_count


async def test_reconfigure_with_host_change_succeeds_for_same_inverter(
    hass, mock_client, setup_integration
):
    """Changing host re-tests the connection; same serial means it's still our inverter."""
    result = await setup_integration.start_reconfigure_flow(hass)
    new_input = {**VALID_USER_INPUT, CONF_HOST: "192.168.1.200"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new_input)
    await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert setup_integration.data[CONF_HOST] == "192.168.1.200"


async def test_reconfigure_rejects_different_inverter(
    hass, mock_client, mock_plant, setup_integration
):
    """If the new host serves a different serial, refuse — would orphan entities."""
    mock_plant.inverter_serial_number = "DIFFERENT_SERIAL"

    result = await setup_integration.start_reconfigure_flow(hass)
    new_input = {**VALID_USER_INPUT, CONF_HOST: "192.168.1.200"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new_input)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "wrong_inverter"}
    # Entry is unchanged
    assert setup_integration.data[CONF_HOST] == "192.168.1.100"


async def test_reconfigure_cannot_connect_shows_error(hass, mock_client, setup_integration):
    """If the new host is unreachable, show cannot_connect and keep the entry intact."""
    mock_client.connect.side_effect = ConnectionRefusedError()

    result = await setup_integration.start_reconfigure_flow(hass)
    new_input = {**VALID_USER_INPUT, CONF_HOST: "192.168.1.200"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new_input)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
    assert setup_integration.data[CONF_HOST] == "192.168.1.100"


async def test_options_flow_sets_battery_data_only(hass, mock_client, setup_integration):
    """The options flow persists the battery-data-only toggle and reloads the entry."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    assert result["type"] == "form"
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_BATTERY_DATA_ONLY: True}
    )
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert setup_integration.options[CONF_BATTERY_DATA_ONLY] is True
    # The update listener reloaded the entry, so it's loaded and serving again.
    assert setup_integration.state is config_entries.ConfigEntryState.LOADED


async def test_options_flow_expose_per_cell_defaults_on_for_legacy_entry(
    hass, mock_client, setup_integration
):
    """A legacy entry has no expose_per_cell key, so the options form renders the
    toggle defaulted ON — saving without touching it preserves the existing
    per-cell entities rather than silently dropping them (#179)."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    assert CONF_EXPOSE_PER_CELL in {marker.schema for marker in result["data_schema"].schema}

    # Omitting the field lets the vol.Required(default=True) fill in True.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_BATTERY_DATA_ONLY: False}
    )
    await hass.async_block_till_done()
    assert setup_integration.options[CONF_EXPOSE_PER_CELL] is True


async def test_options_flow_expose_per_cell_persists_off(hass, mock_client, setup_integration):
    """Turning per-cell exposure off persists False (and reloads the entry)."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_BATTERY_DATA_ONLY: False, CONF_EXPOSE_PER_CELL: False}
    )
    await hass.async_block_till_done()
    assert setup_integration.options[CONF_EXPOSE_PER_CELL] is False


async def test_options_flow_warn_clock_drift_renders_and_persists(
    hass, mock_client, setup_integration
):
    """The clock-drift toggle (default on) renders in the options form and persists
    when switched off (the opt-out for users running the inverter in another zone)."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    top_keys = {marker.schema for marker in result["data_schema"].schema}
    assert CONF_WARN_CLOCK_DRIFT in top_keys

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_BATTERY_DATA_ONLY: False, CONF_WARN_CLOCK_DRIFT: False},
    )
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert setup_integration.options[CONF_WARN_CLOCK_DRIFT] is False


async def test_options_flow_prefills_existing_value(hass, mock_client, setup_integration):
    """Re-opening the options form when the value is already True must pre-fill True,
    proving add_suggested_values_to_schema round-trips the saved option."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_BATTERY_DATA_ONLY: True}
    )
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    assert result["type"] == "form"
    markers = {marker.schema: marker for marker in result["data_schema"].schema}
    suggested = markers[CONF_BATTERY_DATA_ONLY].description.get("suggested_value")
    assert suggested is True


# --- Experimental features section (client feature-flagging) ------------------


_DEMO_FEATURE = ExperimentalFeature(conf_key="demo", client_kwarg="demo_kwarg")


async def test_options_flow_renders_experimental_section_when_features_exist(
    hass, mock_client, setup_integration
):
    """With a feature registered, the options form carries a collapsed
    'experimental' section alongside the battery-data-only toggle."""
    with patch(
        "custom_components.givenergy_local.config_flow.EXPERIMENTAL_FEATURES",
        (_DEMO_FEATURE,),
    ):
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)

    assert result["type"] == "form"
    top_keys = {marker.schema for marker in result["data_schema"].schema}
    assert CONF_EXPERIMENTAL in top_keys
    assert CONF_BATTERY_DATA_ONLY in top_keys


async def test_options_flow_persists_experimental_toggle(hass, mock_client, setup_integration):
    """Submitting the nested section dict lands under entry.options[experimental]."""
    with patch(
        "custom_components.givenergy_local.config_flow.EXPERIMENTAL_FEATURES",
        (_DEMO_FEATURE,),
    ):
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_BATTERY_DATA_ONLY: False, CONF_EXPERIMENTAL: {"demo": True}},
        )
        await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert setup_integration.options[CONF_EXPERIMENTAL] == {
        "demo": True,
        "passive": False,
        "reconnect_backoff_seconds": 120,
    }


async def test_options_flow_preserves_experimental_when_section_omitted(
    hass, mock_client, setup_integration
):
    """Changing battery_data_only without touching the collapsed experimental section
    must not silently disable a previously-enabled flag."""
    with patch(
        "custom_components.givenergy_local.config_flow.EXPERIMENTAL_FEATURES",
        (_DEMO_FEATURE,),
    ):
        # First save: enable the experimental flag.
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_BATTERY_DATA_ONLY: False, CONF_EXPERIMENTAL: {"demo": True}},
        )
        await hass.async_block_till_done()

        # Second save: change battery_data_only, omit the collapsed section entirely.
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_BATTERY_DATA_ONLY: True},
        )
        await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert setup_integration.options[CONF_BATTERY_DATA_ONLY] is True
    # The experimental flag must survive the second save unmodified.
    assert setup_integration.options[CONF_EXPERIMENTAL] == {
        "demo": True,
        "passive": False,
        "reconnect_backoff_seconds": 120,
    }


async def test_options_flow_explicit_false_disables_experimental_flag(
    hass, mock_client, setup_integration
):
    """Explicitly submitting {"demo": False} after the flag was enabled must disable it.
    Pins the complement of test_options_flow_preserves_experimental_when_section_omitted:
    section omitted => preserve; section submitted with false => disable."""
    with patch(
        "custom_components.givenergy_local.config_flow.EXPERIMENTAL_FEATURES",
        (_DEMO_FEATURE,),
    ):
        # First save: enable the flag.
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_BATTERY_DATA_ONLY: False, CONF_EXPERIMENTAL: {"demo": True}},
        )
        await hass.async_block_till_done()

        # Second save: explicitly submit the section with demo=False.
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_BATTERY_DATA_ONLY: False, CONF_EXPERIMENTAL: {"demo": False}},
        )
        await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert setup_integration.options[CONF_EXPERIMENTAL] == {
        "demo": False,
        "passive": False,
        "reconnect_backoff_seconds": 120,
    }


async def test_options_flow_renders_section_with_only_passive_when_no_features(
    hass, mock_client, setup_integration
):
    """Even with no client-kwarg features registered, the experimental section still
    renders — it always carries the passive (listen-only) toggle (#280)."""
    with patch(
        "custom_components.givenergy_local.config_flow.EXPERIMENTAL_FEATURES",
        (),
    ):
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    top_keys = {marker.schema for marker in result["data_schema"].schema}
    assert CONF_EXPERIMENTAL in top_keys
    assert CONF_BATTERY_DATA_ONLY in top_keys


async def test_options_flow_experimental_fields_are_optional(hass, mock_client, setup_integration):
    """Inner section fields must serialise as optional, not required (#251).

    A vol.Required field inside a collapsed section is never initialised in the
    frontend's data model, so HA's submit-time required-fields check fails with
    "Not all required fields are filled in" and blocks saving for any entry that
    has never opened the section. Serialising the schema the way the frontend
    receives it, the inner field must be optional so that check never fires."""
    import probatio
    from homeassistant.helpers import config_validation as cv

    with patch(
        "custom_components.givenergy_local.config_flow.EXPERIMENTAL_FEATURES",
        (_DEMO_FEATURE,),
    ):
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    # The same call HA's flow view uses to send the schema to the frontend.
    serialised = probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    section = next(f for f in serialised if f.get("name") == CONF_EXPERIMENTAL)
    inner = section["schema"]
    assert inner, "experimental section rendered no inner fields"
    for field in inner:
        assert not field.get("required"), f"{field['name']} is required inside a collapsed section"
        assert field.get("optional"), f"{field['name']} must be optional (#251)"


async def test_options_flow_saves_without_touching_experimental_section(
    hass, mock_client, setup_integration
):
    """End-to-end #251 guard: a legacy entry (no 'experimental' key in options) can
    submit the form omitting the collapsed section entirely and the save succeeds."""
    with patch(
        "custom_components.givenergy_local.config_flow.EXPERIMENTAL_FEATURES",
        (_DEMO_FEATURE,),
    ):
        result = await hass.config_entries.options.async_init(setup_integration.entry_id)
        # Submit as the frontend does for an untouched collapsed section: the
        # section key is omitted from the payload entirely.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_BATTERY_DATA_ONLY: True}
        )
        await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert setup_integration.options[CONF_BATTERY_DATA_ONLY] is True


async def test_options_flow_persists_reconnect_backoff_seconds(
    hass, mock_client, setup_integration
):
    """#95: the reconnect quiet window is an Advanced-features number, saved in the section."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_BATTERY_DATA_ONLY: False, CONF_EXPERIMENTAL: {"reconnect_backoff_seconds": 300}},
    )
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert setup_integration.options[CONF_EXPERIMENTAL]["reconnect_backoff_seconds"] == 300


async def test_options_flow_rejects_reconnect_backoff_below_floor(
    hass, mock_client, setup_integration
):
    """#95: 120s is the floor — a shorter window is refused, not silently clamped."""
    import pytest
    from homeassistant.data_entry_flow import InvalidData

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_BATTERY_DATA_ONLY: False, CONF_EXPERIMENTAL: {"reconnect_backoff_seconds": 60}},
        )
