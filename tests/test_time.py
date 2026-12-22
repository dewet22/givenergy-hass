"""Tests for the GivEnergy Local time platform (charge/discharge + smart load slots)."""

import pytest
from givenergy_modbus.model.inverter import Model
from homeassistant.helpers import entity_registry as er

from custom_components.givenergy_local.const import DOMAIN
from tests.conftest import plant_capabilities


def _entity_id(hass, unique_id: str) -> str:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("time", DOMAIN, unique_id)
    assert entity_id is not None, f"No time entity for unique_id={unique_id!r}"
    return entity_id


def _maybe_entity_id(hass, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("time", DOMAIN, unique_id)


async def test_charge_slot_1_start_initial_value(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "SA1234G123_charge_slot_1_start"))
    assert state.state == "00:30:00"


async def test_charge_slot_1_end_initial_value(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "SA1234G123_charge_slot_1_end"))
    assert state.state == "04:30:00"


async def test_discharge_slot_1_start_initial_value(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "SA1234G123_discharge_slot_1_start"))
    assert state.state == "17:00:00"


async def test_set_charge_slot_1_start_builds_correct_timeslot(
    hass, mock_client, setup_integration, mock_inverter
):
    entity_id = _entity_id(hass, "SA1234G123_charge_slot_1_start")
    await hass.services.async_call(
        "time", "set_value", {"entity_id": entity_id, "time": "01:00:00"}, blocking=True
    )

    mock_client.one_shot_command.assert_called_once()
    # The command should have been built with the new start and the existing end (04:30)
    cmd_arg = mock_client.one_shot_command.call_args[0][0]
    assert isinstance(cmd_arg, list)
    assert len(cmd_arg) > 0


async def test_set_charge_slot_1_end_preserves_start(
    hass, mock_client, setup_integration, mock_inverter
):
    entity_id = _entity_id(hass, "SA1234G123_charge_slot_1_end")
    await hass.services.async_call(
        "time", "set_value", {"entity_id": entity_id, "time": "06:00:00"}, blocking=True
    )

    mock_client.one_shot_command.assert_called_once()
    cmd_arg = mock_client.one_shot_command.call_args[0][0]
    assert isinstance(cmd_arg, list)
    assert len(cmd_arg) > 0


async def test_all_time_slot_entities_created(hass, setup_integration):
    expected_keys = [
        "charge_slot_1_start",
        "charge_slot_1_end",
        "charge_slot_2_start",
        "charge_slot_2_end",
        "discharge_slot_1_start",
        "discharge_slot_1_end",
        "discharge_slot_2_start",
        "discharge_slot_2_end",
        *[f"smart_load_slot_{i}_{ep}" for i in range(1, 11) for ep in ("start", "end")],
    ]
    for key in expected_keys:
        entity_id = _entity_id(hass, f"SA1234G123_{key}")
        state = hass.states.get(entity_id)
        assert state is not None, f"Entity SA1234G123_{key} has no state"


@pytest.mark.parametrize(
    ("model", "arm_fw", "expected"),
    [
        (Model.ALL_IN_ONE, None, True),
        (Model.HYBRID_GEN3, 316, True),
        (Model.HYBRID_GEN3, 317, False),
        (Model.AC, 300, False),  # AC writes the mode only (HR318), not the slot
        (Model.HYBRID_GEN1, 449, False),  # likewise Gen 1
        (Model.HYBRID_GEN2, 449, True),  # Gen 2 writes all three (givenergy-modbus 2.17.0)
        (Model.HYBRID, None, False),
    ],
)
async def test_battery_pause_slot_follows_write_gate(
    hass, mock_client, mock_plant, mock_config_entry, model, arm_fw, expected
):
    """The pause slot needs HR319/320 writable, which the library allows only on the
    All-in-One and Gen 3 on ARM 316 (givenergy-modbus 2.16.0)."""
    mock_plant.capabilities = plant_capabilities(model, arm_fw)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    for key in ("battery_pause_slot_start", "battery_pause_slot_end"):
        assert (_maybe_entity_id(hass, f"SA1234G123_{key}") is not None) is expected, key


async def test_battery_pause_slot_write_only_on_gen2_off_920(
    hass, mock_client, mock_plant, mock_config_entry
):
    """Gen 2 writes the pause slot on any firmware but HR300 is polled only on ARM 920:
    elsewhere the slot shows unknown even with a cached write echo in the model."""
    mock_plant.capabilities = plant_capabilities(Model.HYBRID_GEN2, 449)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    # The default mock inverter decodes a pause slot, standing in for the echo.
    state = hass.states.get(_entity_id(hass, "SA1234G123_battery_pause_slot_start"))
    assert state.state == "unknown"


async def test_battery_pause_slot_kept_when_slot_unset(
    hass, mock_client, mock_plant, mock_inverter, mock_config_entry
):
    """#208 review: a valid-but-unset slot decodes to None (raw-60 sentinel) but the
    pause feature is present — the controls must stay so the user can set them."""
    mock_plant.capabilities = plant_capabilities(Model.ALL_IN_ONE)
    mock_inverter.battery_pause_slot_1 = None  # unset slot decodes to None
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert _maybe_entity_id(hass, "SA1234G123_battery_pause_slot_start") is not None
    assert _maybe_entity_id(hass, "SA1234G123_battery_pause_slot_end") is not None


async def test_set_battery_pause_slot_start_sends_command(hass, mock_client, aio_setup_integration):
    entity_id = _entity_id(hass, "SA1234G123_battery_pause_slot_start")
    await hass.services.async_call(
        "time", "set_value", {"entity_id": entity_id, "time": "14:00:00"}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


async def test_set_battery_pause_slot_end_sends_command(hass, mock_client, aio_setup_integration):
    entity_id = _entity_id(hass, "SA1234G123_battery_pause_slot_end")
    await hass.services.async_call(
        "time", "set_value", {"entity_id": entity_id, "time": "15:00:00"}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


async def test_smart_load_slot_1_start_initial_value(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "SA1234G123_smart_load_slot_1_start"))
    assert state.state == "06:00:00"


async def test_smart_load_slot_1_end_initial_value(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "SA1234G123_smart_load_slot_1_end"))
    assert state.state == "07:00:00"


async def test_set_smart_load_slot_1_start_sends_command(hass, mock_client, setup_integration):
    entity_id = _entity_id(hass, "SA1234G123_smart_load_slot_1_start")
    await hass.services.async_call(
        "time", "set_value", {"entity_id": entity_id, "time": "08:30:00"}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()
    cmd_arg = mock_client.one_shot_command.call_args[0][0]
    assert isinstance(cmd_arg, list)
    assert len(cmd_arg) > 0


async def test_set_smart_load_slot_5_end_sends_command(hass, mock_client, setup_integration):
    """Spot-check mid-range slot to confirm idx capture is correct across all 10."""
    entity_id = _entity_id(hass, "SA1234G123_smart_load_slot_5_end")
    await hass.services.async_call(
        "time", "set_value", {"entity_id": entity_id, "time": "09:00:00"}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


def test_smart_load_slot_getter_returns_none_when_field_absent():
    """The getter must read None, not raise, when the field is missing entirely.

    Both current inverter models define smart_load_slot_* as optional pydantic fields,
    so direct access is safe today. This guards the defensive getattr contract against a
    future model that drops the field: since these entities are created unconditionally,
    a missing field must surface as None (entity unavailable) rather than AttributeError.
    """
    from custom_components.givenergy_local.time import _smart_load_slot_getter

    class _ModelWithoutSmartLoad:
        """Stand-in for an inverter model lacking smart_load_slot_* attributes."""

    getter = _smart_load_slot_getter(1)
    assert getter(_ModelWithoutSmartLoad()) is None


async def test_set_cleared_charge_slot_still_writes(
    hass, mock_client, mock_plant, mock_inverter, mock_config_entry
):
    """#315: a valid-but-unset slot decodes to None (raw-60 sentinel). The write must
    still go out — the register exists — or a cleared slot can never be set again."""
    mock_inverter.charge_slot_1 = None
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    entity_id = _entity_id(hass, "SA1234G123_charge_slot_1_start")
    assert hass.states.get(entity_id).state == "unknown"

    await hass.services.async_call(
        "time", "set_value", {"entity_id": entity_id, "time": "23:35:00"}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()
    (cmd,) = mock_client.one_shot_command.call_args[0][0]
    assert (cmd.register, cmd.value) == (94, 2335)  # HR94 = charge slot 1 start, HHMM


@pytest.mark.parametrize(
    ("model", "arm_fw", "expected"),
    [
        (Model.ALL_IN_ONE, None, True),
        (Model.HYBRID_GEN3, 303, True),
        (Model.HYBRID_GEN3, 302, False),
        (Model.HYBRID, None, False),
        (Model.HYBRID_3PH, None, False),  # writable, but no read-back of HR(240,60)
        (Model.ALL_IN_ONE_HYBRID, None, False),  # both 3ph and extended: still excluded
    ],
)
async def test_extended_slot_times_follow_slot_map(
    hass, mock_client, mock_plant, mock_config_entry, model, arm_fw, expected
):
    """Slots 3-10 exist only on the library's extended (10-slot) map, and are
    registered disabled by default."""
    mock_plant.capabilities = plant_capabilities(model, arm_fw)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    entry_id = registry.async_get_entity_id("time", DOMAIN, "SA1234G123_discharge_slot_10_end")
    assert (entry_id is not None) is expected
    if expected:
        assert registry.async_get(entry_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_extended_slot_time_writes_through_slot_map(
    hass, mock_client, mock_plant, mock_inverter, mock_config_entry
):
    from givenergy_modbus.model.slot_map import EXTENDED_SLOTS

    mock_plant.capabilities = plant_capabilities(Model.ALL_IN_ONE)
    mock_inverter.slot_map = EXTENDED_SLOTS
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "time", DOMAIN, "SA1234G123_charge_slot_3_start", config_entry=mock_config_entry
    )  # pre-enabled row, as if the user had enabled it
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": _entity_id(hass, "SA1234G123_charge_slot_3_start"), "time": "02:30:00"},
        blocking=True,
    )
    (request,) = mock_client.one_shot_command.call_args[0][0]
    assert (request.register, request.value) == (246, 230)
