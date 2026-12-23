"""Tests for the GivEnergy Local number platform."""

import pytest
from givenergy_modbus.model.inverter import Model
from givenergy_modbus.model.plant import PlantCapabilities
from homeassistant.helpers import entity_registry as er

from custom_components.givenergy_local.const import DOMAIN


def _entity_id(hass, unique_id: str) -> str:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("number", DOMAIN, unique_id)
    assert entity_id is not None, f"No number entity for unique_id={unique_id!r}"
    return entity_id


def _maybe_entity_id(hass, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("number", DOMAIN, unique_id)


async def test_charge_target_soc_initial_value(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "SA1234G123_charge_target_soc"))
    assert float(state.state) == 100.0


async def test_battery_soc_reserve_initial_value(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "SA1234G123_battery_soc_reserve"))
    assert float(state.state) == 4.0


async def test_set_charge_target_soc_sends_command(hass, mock_client, setup_integration):
    entity_id = _entity_id(hass, "SA1234G123_charge_target_soc")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 80}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


async def test_set_battery_discharge_limit_sends_command(hass, mock_client, setup_integration):
    entity_id = _entity_id(hass, "SA1234G123_battery_discharge_limit")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 25}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


async def test_active_power_rate_present(hass, setup_integration):
    # Entity is wired (the write path is covered below); this fixture's register
    # set doesn't populate active_power_rate, so the decoded value may be unknown.
    assert hass.states.get(_entity_id(hass, "SA1234G123_active_power_rate")) is not None


async def test_set_active_power_rate_sends_command(hass, mock_client, setup_integration):
    entity_id = _entity_id(hass, "SA1234G123_active_power_rate")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 90}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


# ---------------------------------------------------------------------------
# AC-config-block limits — created for AC-coupled inverters and single-phase AIO
# ---------------------------------------------------------------------------


@pytest.fixture
async def ac_coupled_setup(hass, mock_client, mock_plant, mock_inverter, mock_config_entry):
    """Set up the integration with a single-phase AC-coupled plant."""
    mock_plant.capabilities = PlantCapabilities(
        device_type=Model.AC,
        inverter_address=0x32,
        meter_addresses=[],
        lv_battery_addresses=[0x32],
        bcu_stacks=[],
    )
    mock_inverter.battery_charge_limit_ac = 50
    mock_inverter.battery_discharge_limit_ac = 60
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    return mock_config_entry


async def test_ac_limits_absent_on_hybrid_plant(hass, setup_integration):
    """The default fixture has device_type=Model.HYBRID — AC limits must not be created."""
    assert _maybe_entity_id(hass, "SA1234G123_battery_charge_limit_ac") is None
    assert _maybe_entity_id(hass, "SA1234G123_battery_discharge_limit_ac") is None


async def test_ac_limits_present_on_ac_coupled_plant(hass, ac_coupled_setup):
    state = hass.states.get(_entity_id(hass, "SA1234G123_battery_charge_limit_ac"))
    assert state is not None
    assert float(state.state) == 50.0
    assert state.attributes["min"] == 1
    assert state.attributes["max"] == 100


async def test_ac_limits_absent_when_register_unreadable(
    hass, mock_client, mock_plant, mock_inverter, mock_config_entry
):
    """#207: on an AC-coupled plant whose firmware doesn't carry HR313/314 (they read
    None), the AC-limit controls aren't created — no broken slider."""
    mock_plant.capabilities = PlantCapabilities(
        device_type=Model.AC,
        inverter_address=0x32,
        meter_addresses=[],
        lv_battery_addresses=[0x32],
        bcu_stacks=[],
    )
    mock_inverter.battery_charge_limit_ac = None
    mock_inverter.battery_discharge_limit_ac = None
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert _maybe_entity_id(hass, "SA1234G123_battery_charge_limit_ac") is None
    assert _maybe_entity_id(hass, "SA1234G123_battery_discharge_limit_ac") is None


def test_ac_limit_kept_on_partial_seed(mock_inverter):
    """#208: on a partial seed poll (clean=False) a None read may be a transient bank
    failure, so the control is kept rather than gated."""
    from custom_components.givenergy_local.number import (
        AC_COUPLED_NUMBER_DESCRIPTIONS,
        _include_number,
    )

    desc = next(d for d in AC_COUPLED_NUMBER_DESCRIPTIONS if d.key == "battery_charge_limit_ac")
    mock_inverter.battery_charge_limit_ac = None
    assert _include_number(desc, mock_inverter, clean=True) is False  # clean + None → gated
    assert _include_number(desc, mock_inverter, clean=False) is True  # partial → kept


async def test_set_ac_charge_limit_sends_command(hass, mock_client, ac_coupled_setup):
    entity_id = _entity_id(hass, "SA1234G123_battery_charge_limit_ac")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 40}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


@pytest.mark.parametrize("limit", ["battery_charge_limit", "battery_discharge_limit"])
@pytest.mark.parametrize("value", [0, 100])
async def test_dc_limit_write_accepts_full_range(
    hass, mock_client, setup_integration, limit, value
):
    """The DC sliders advertise 0-100; both boundary writes must reach the modbus
    setter without raising. givenergy-modbus <2.5.8 rejected >50, so this guards the
    cross-repo write contract that the pin (>=2.5.8) now satisfies, for the charge
    and discharge setters alike (#52)."""
    entity_id = _entity_id(hass, f"SA1234G123_{limit}")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


@pytest.mark.parametrize("limit", ["battery_charge_limit_ac", "battery_discharge_limit_ac"])
@pytest.mark.parametrize("value", [1, 100])
async def test_ac_limit_write_accepts_full_range(hass, mock_client, ac_coupled_setup, limit, value):
    """The AC sliders span 1-100 (the inverter ERRORs on a 0 write to HR313/314, #52);
    both charge and discharge boundaries must reach the modbus AC setter without raising."""
    entity_id = _entity_id(hass, f"SA1234G123_{limit}")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )
    mock_client.one_shot_command.assert_called_once()


@pytest.fixture
async def aio_setup(hass, mock_client, mock_plant, mock_inverter, mock_config_entry):
    """Set up the integration with a single-phase All-in-One plant.

    AIO exposes the AC-config register block (HR300+) despite not being AC-coupled,
    so the AC limits must be created — gated on has_ac_config_block, not is_ac_coupled.
    """
    mock_plant.capabilities = PlantCapabilities(
        device_type=Model.ALL_IN_ONE,
        inverter_address=0x32,
        meter_addresses=[],
        lv_battery_addresses=[0x32],
        bcu_stacks=[],
    )
    mock_inverter.battery_charge_limit_ac = 50
    mock_inverter.battery_discharge_limit_ac = 60
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    return mock_config_entry


async def test_ac_limits_present_on_all_in_one_plant(hass, aio_setup):
    """AIO exposes the AC-config block, so the AC limits must be created."""
    _entity_id(hass, "SA1234G123_battery_charge_limit_ac")
    _entity_id(hass, "SA1234G123_battery_discharge_limit_ac")


async def test_dc_limits_suppressed_on_ac_coupled_plant(hass, ac_coupled_setup):
    """The DC pair (HR111/112) is the wrong battery-power register on AC-coupled
    plants, so it's suppressed in favour of the AC pair (modbus #301/#302)."""
    assert _maybe_entity_id(hass, "SA1234G123_battery_charge_limit") is None
    assert _maybe_entity_id(hass, "SA1234G123_battery_discharge_limit") is None


async def test_dc_limits_present_on_all_in_one_plant(hass, aio_setup):
    """The AIO is not AC-coupled: HR111/112 is its operative battery-rate control, so
    the DC pair is kept. The AC-config block only adds the AC-side extras alongside it
    (hass#281) — suppression gates on is_ac_coupled, not has_ac_config_block."""
    _entity_id(hass, "SA1234G123_battery_charge_limit")
    _entity_id(hass, "SA1234G123_battery_discharge_limit")


async def test_dc_limits_present_on_hybrid_plant(hass, setup_integration):
    """Regression guard: the DC-coupled hybrid keeps its DC battery-limit controls."""
    _entity_id(hass, "SA1234G123_battery_charge_limit")
    _entity_id(hass, "SA1234G123_battery_discharge_limit")


SLOT_TARGET_KEYS = [
    f"{kind}_slot_{idx}_target_soc" for kind in ("charge", "discharge") for idx in (1, 2)
]


@pytest.mark.parametrize("key", SLOT_TARGET_KEYS)
async def test_slot_target_soc_present_on_all_in_one(hass, mock_inverter, aio_setup, key):
    """Per-slot SOC targets (#319) are created on the All-in-One, the only model the
    library allows the write on."""
    _entity_id(hass, f"SA1234G123_{key}")


async def test_slot_target_soc_reads_slot_field(hass, mock_inverter, aio_setup):
    mock_inverter.charge_target_soc_1 = 80
    mock_inverter.discharge_target_soc_2 = 20
    coordinator = hass.data[DOMAIN][aio_setup.entry_id]
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(_entity_id(hass, "SA1234G123_charge_slot_1_target_soc")).state == "80"
    assert hass.states.get(_entity_id(hass, "SA1234G123_discharge_slot_2_target_soc")).state == "20"


@pytest.mark.parametrize("key", SLOT_TARGET_KEYS)
async def test_slot_target_soc_absent_on_hybrid(hass, setup_integration, key):
    assert _maybe_entity_id(hass, f"SA1234G123_{key}") is None


@pytest.mark.parametrize(
    ("key", "method", "idx"),
    [
        ("charge_slot_1_target_soc", "set_charge_slot_target_soc", 1),
        ("charge_slot_2_target_soc", "set_charge_slot_target_soc", 2),
        ("discharge_slot_1_target_soc", "set_discharge_slot_target_soc", 1),
        ("discharge_slot_2_target_soc", "set_discharge_slot_target_soc", 2),
    ],
)
async def test_set_slot_target_soc_uses_inverter_method(
    hass, mock_client, mock_inverter, aio_setup, key, method, idx
):
    """The write goes through the inverter model's method, which applies the slot map
    and the library's model check, and its requests are sent as one command."""
    from unittest.mock import MagicMock

    requests = [object()]
    setattr(mock_inverter, method, MagicMock(return_value=requests))
    entity_id = _entity_id(hass, f"SA1234G123_{key}")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 75}, blocking=True
    )
    getattr(mock_inverter, method).assert_called_once_with(idx, 75)
    mock_client.one_shot_command.assert_called_once_with(requests)


async def test_set_slot_target_soc_refused_by_library_sends_nothing(
    hass, mock_client, mock_inverter, aio_setup
):
    """If the library refuses the model, the write fails visibly and nothing is sent."""
    from unittest.mock import MagicMock

    from homeassistant.exceptions import HomeAssistantError

    mock_inverter.set_charge_slot_target_soc = MagicMock(
        side_effect=ValueError("Slot SOC targets are not supported on GEN4 inverters")
    )
    entity_id = _entity_id(hass, "SA1234G123_charge_slot_1_target_soc")
    with pytest.raises(HomeAssistantError, match="not supported"):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 75}, blocking=True
        )
    mock_client.one_shot_command.assert_not_called()


def test_slot_target_soc_gate_matches_library_capability():
    """Creation follows the library's own has_slot_target_soc fact, so the entities
    appear exactly where the write is allowed."""
    from givenergy_modbus.model import manifest

    assert manifest.has_capability("has_slot_target_soc", Model.ALL_IN_ONE)
    assert not manifest.has_capability("has_slot_target_soc", Model.HYBRID_GEN2, 920)


@pytest.mark.parametrize(
    ("model", "arm_fw", "expected"),
    [
        (Model.ALL_IN_ONE, None, True),
        (Model.HYBRID_GEN4, None, True),
        (Model.HYBRID_GEN3, 303, True),
        (Model.HYBRID_GEN3, 302, False),  # firmware-gated: fails closed at or below 302
        (Model.HYBRID_GEN3, None, False),
        (Model.HYBRID_GEN2, 920, False),
    ],
)
async def test_slot_target_soc_follows_model_and_firmware(
    hass, mock_client, mock_plant, mock_config_entry, model, arm_fw, expected
):
    """The gate passes the ARM firmware, so firmware-gated models (Gen 3 above ARM
    302) get the targets rather than failing closed."""
    from tests.conftest import plant_capabilities

    mock_plant.capabilities = plant_capabilities(model, arm_fw)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    present = _maybe_entity_id(hass, "SA1234G123_charge_slot_1_target_soc") is not None
    assert present is expected


async def test_set_slot_target_soc_refuses_fractional_value(
    hass, mock_client, mock_inverter, aio_setup
):
    """A fractional automation input is refused, not truncated to a lower target."""
    from unittest.mock import MagicMock

    from homeassistant.exceptions import HomeAssistantError

    mock_inverter.set_discharge_slot_target_soc = MagicMock(return_value=[object()])
    entity_id = _entity_id(hass, "SA1234G123_discharge_slot_1_target_soc")
    with pytest.raises(HomeAssistantError, match="whole percentage"):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 19.9}, blocking=True
        )
    mock_inverter.set_discharge_slot_target_soc.assert_not_called()
    mock_client.one_shot_command.assert_not_called()


@pytest.mark.parametrize(
    ("model", "arm_fw", "slot_3", "slot_1"),
    [
        (Model.ALL_IN_ONE, None, True, True),
        (Model.HYBRID_GEN3, 303, True, True),
        (Model.HYBRID_3PH, None, False, True),  # slots 1-2 only, write-only
    ],
)
async def test_extended_slot_targets_on_ten_slot_models(
    hass, mock_client, mock_plant, mock_config_entry, model, arm_fw, slot_3, slot_1
):
    from tests.conftest import plant_capabilities

    mock_plant.capabilities = plant_capabilities(model, arm_fw)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    slot_3_id = registry.async_get_entity_id(
        "number", DOMAIN, "SA1234G123_discharge_slot_3_target_soc"
    )
    assert (slot_3_id is not None) is slot_3
    if slot_3_id is not None:
        assert registry.async_get(slot_3_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert (_maybe_entity_id(hass, "SA1234G123_charge_slot_1_target_soc") is not None) is slot_1


async def test_slot_targets_write_only_on_three_phase(
    hass, mock_client, mock_plant, mock_inverter, mock_config_entry
):
    """HR(240,60) isn't polled on three-phase, so a value would be the cached echo of
    the last write: the target shows unknown while the write still goes out."""
    from unittest.mock import MagicMock

    from tests.conftest import plant_capabilities

    mock_plant.capabilities = plant_capabilities(Model.HYBRID_3PH)
    mock_inverter.charge_target_soc_1 = 80  # stands in for the cached echo
    mock_inverter.set_charge_slot_target_soc = MagicMock(return_value=[object()])
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    entity_id = _entity_id(hass, "SA1234G123_charge_slot_1_target_soc")
    assert hass.states.get(entity_id).state == "unknown"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 60}, blocking=True
    )
    mock_inverter.set_charge_slot_target_soc.assert_called_once_with(1, 60)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (Model.HYBRID_3PH, True),
        (Model.AC_3PH, True),
        (Model.ALL_IN_ONE_HYBRID, False),  # keeps the control at HR313/314; unverified
        (Model.HYBRID, False),
    ],
)
async def test_three_phase_ac_pair_follows_write_gate(
    hass, mock_client, mock_plant, mock_config_entry, model, expected
):
    from tests.conftest import plant_capabilities

    mock_plant.capabilities = plant_capabilities(model)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    for key in ("battery_charge_limit_ac", "battery_discharge_limit_ac"):
        assert (_maybe_entity_id(hass, f"SA1234G123_{key}") is not None) is expected, key


async def test_three_phase_ac_pair_writes_hr1110_and_hr1108(
    hass, mock_client, mock_plant, mock_config_entry
):
    from tests.conftest import plant_capabilities

    mock_plant.capabilities = plant_capabilities(Model.HYBRID_3PH)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    written = []
    for key in ("battery_charge_limit_ac", "battery_discharge_limit_ac"):
        mock_client.one_shot_command.reset_mock()
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": _entity_id(hass, f"SA1234G123_{key}"), "value": 40},
            blocking=True,
        )
        (request,) = mock_client.one_shot_command.call_args[0][0]
        written.append((request.register, request.value))
    assert written == [(1110, 40), (1108, 40)]


async def test_slot_target_floor_is_zero_for_charge_and_four_for_discharge(hass, aio_setup):
    """2.18.1 takes 0-100 on both (#319). Charge goes to 0 as the app allows (unused
    slots read 0); discharge keeps the app's 4% floor."""
    for idx in range(1, 3):
        charge = hass.states.get(_entity_id(hass, f"SA1234G123_charge_slot_{idx}_target_soc"))
        discharge = hass.states.get(_entity_id(hass, f"SA1234G123_discharge_slot_{idx}_target_soc"))
        assert charge.attributes["min"] == 0
        assert discharge.attributes["min"] == 4
