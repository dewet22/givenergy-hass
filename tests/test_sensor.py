"""Tests for the GivEnergy Local sensor platform."""

from datetime import UTC
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from givenergy_modbus.model.inverter import Model
from homeassistant.components.sensor import SensorStateClass
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory

from custom_components.givenergy_local.const import (
    CONF_BATTERY_DATA_ONLY,
    CONF_EXPOSE_PER_CELL,
    DOMAIN,
)
from custom_components.givenergy_local.sensor import (
    AIO_MODULE_CELL_SENSORS,
    BATTERY_CELL_SENSORS,
    BATTERY_SENSORS,
    COORDINATOR_SENSORS,
    HV_MODULE_CELL_SENSORS,
    HV_MODULE_SENSORS,
    HV_STACK_SENSORS,
    INVERTER_SENSORS,
    GivEnergyInverterSensorDescription,
    _include_inverter_sensor,
)
from tests.conftest import plant_capabilities


def _inverter_desc(key: str):
    return next(d for d in INVERTER_SENSORS if d.key == key)


def test_enum_value_fns_tolerate_none_attribute():
    """value_fns reading `.name` off an enum attribute must return None, not crash,
    when the attribute is None — the library serves an empty model (all attrs None)
    during partial / pre-first-poll windows (issue #52)."""
    empty = MagicMock()
    for key in (
        "status",
        "meter_type",
        "battery_type",
        "battery_calibration_stage",
        "usb_device_inserted",
        "battery_maintenance_mode",
    ):
        setattr(empty, key, None)
        assert _inverter_desc(key).value_fn(empty) is None, f"{key} value_fn crashed on None"


def test_status_value_fn_renders_when_present():
    """Sanity: the guarded status value_fn still renders a real status."""
    inv = MagicMock()
    inv.status.name = "NORMAL"
    assert _inverter_desc("status").value_fn(inv) == "normal"


def test_inverter_value_fns_resolve_against_real_model():
    """Every INVERTER_SENSORS value_fn must resolve against a REAL inverter model,
    not just the MagicMock fixture (which fabricates any attribute and so masks
    field drift vs givenergy-modbus). Regression for the rc8 breakage where the
    library renamed battery-energy fields (#76) and the skip_if_none setup filter
    raised AttributeError, taking down the whole sensor platform.

    Mirrors the eager filter in sensor.async_setup_entry, then exercises every
    value_fn (the native_value path) — both must run without raising on a
    cold, all-None model.
    """
    from givenergy_modbus.model.inverter import SinglePhaseInverter

    inv = SinglePhaseInverter()  # all fields None, like a pre-first-poll model

    # The setup-time filter evaluates skip_if_none value_fns eagerly; a field the
    # library no longer exposes would raise AttributeError here.
    [d for d in INVERTER_SENSORS if not d.skip_if_none or d.value_fn(inv) is not None]

    # And the native_value path for every sensor must resolve too.
    for d in INVERTER_SENSORS:
        d.value_fn(inv)


def test_inverter_value_fns_resolve_against_three_phase_model():
    """Companion to test_inverter_value_fns_resolve_against_real_model for the
    polymorphic three-phase model. Plant.inverter is polymorphic, so every
    non-single_phase_only value_fn must resolve against a real ThreePhaseInverter
    too — which lacks the SinglePhaseInverter-only computed fields (e_pv_direct_today,
    e_self_consumption_*, battery_nominal_*). Regression for e_pv_direct_today using
    direct attribute access, which raised AttributeError on three-phase startup and
    tripped the setup filter's field-drift warning on every poll. single_phase_only
    descriptors are gated out before value_fn on three-phase (see
    _include_inverter_sensor), so mirror that gate here.
    """
    from givenergy_modbus.model.inverter_threephase import ThreePhaseInverter

    inv = ThreePhaseInverter()  # all fields None, like a pre-first-poll model
    candidates = [d for d in INVERTER_SENSORS if not d.single_phase_only]

    # Mirror the eager setup filter (skip_if_none value_fns evaluated here).
    [d for d in candidates if not d.skip_if_none or d.value_fn(inv) is not None]

    # And the native_value path for every non-gated sensor must resolve too.
    for d in candidates:
        d.value_fn(inv)


def test_setup_filter_skips_bad_descriptor_instead_of_crashing():
    """A skip_if_none descriptor whose value_fn raises must be skipped (logged),
    not propagate — so one bad descriptor can't take down the whole platform the
    way the renamed-field bug did. A healthy descriptor is still included."""

    def _boom(_inv):
        raise AttributeError("field renamed out from under us")

    bad = GivEnergyInverterSensorDescription(
        key="bad", name="Bad", value_fn=_boom, skip_if_none=True
    )
    good = GivEnergyInverterSensorDescription(
        key="good", name="Good", value_fn=lambda _inv: 1.0, skip_if_none=True
    )
    plain = GivEnergyInverterSensorDescription(
        key="plain", name="Plain", value_fn=_boom, skip_if_none=False
    )

    inv = MagicMock()
    assert _include_inverter_sensor(bad, inv, False) is False  # skipped, no raise
    assert _include_inverter_sensor(good, inv, False) is True
    # non-skip descriptors aren't evaluated at setup, so they're always included
    assert _include_inverter_sensor(plain, inv, False) is True


def test_aio_inapplicable_inverter_sensors_skip_if_none():
    """Inverter sensors that read None on an AIO are dropped (skip_if_none), not
    shown as a permanently-Unknown orphan (#194)."""
    for key in (
        "num_mppt",
        "e_inverter_export_total",
        "inverter_errors",
        "e_solar_diverter",  # already had it — guard against regression
    ):
        assert _inverter_desc(key).skip_if_none is True, key
    # Fault Messages is deliberately NOT skipped: its value_fn returns None for the
    # healthy empty-fault list too, so skipping would drop it on healthy single-phase
    # installs and a later fault couldn't surface until reload (#194).
    assert _inverter_desc("inverter_fault_messages").skip_if_none is False


def test_aio_inapplicable_inverter_sensors_gated_on_aio():
    """MPPT Count and Solar Diverter read a meaningless value (0, 0.0) — not None —
    on an AIO, so skip_if_none never dropped them. They're gated on AIO topology
    instead (#95). House Consumption Today joins them: its PV/grid inputs are under
    identity investigation on AIO (modbus#293) and the unit reports no raw
    consumption figure."""
    inv = MagicMock()  # every attr returns a truthy mock, i.e. "not None"
    aio_gated = {"num_mppt", "e_solar_diverter", "e_consumption_today"}
    flagged = {d.key for d in INVERTER_SENSORS if d.skip_if_aio}
    assert flagged == aio_gated
    for key in aio_gated:
        # Dropped on an AIO; kept elsewhere even though the value is non-None.
        assert _include_inverter_sensor(_inverter_desc(key), inv, False, is_aio=True) is False, key
        assert _include_inverter_sensor(_inverter_desc(key), inv, False, is_aio=False) is True, key


def test_extra_inverter_capability_sensors():
    """The new rated/limit fields are surfaced as power sensors; the DTC-computed
    ones skip when None (unmapped DTC) rather than showing Unknown (#194)."""
    from homeassistant.components.sensor import SensorDeviceClass

    grid = _inverter_desc("grid_port_max_power_output")
    assert grid.native_unit_of_measurement == "W"
    assert grid.device_class == SensorDeviceClass.POWER
    assert grid.skip_if_none is False  # raw HR, wanted on AIO — never skipped
    for key in ("inverter_max_power", "battery_max_power"):
        desc = _inverter_desc(key)
        assert desc.native_unit_of_measurement == "W", key
        assert desc.device_class == SensorDeviceClass.POWER, key
        assert desc.skip_if_none is True, key


def test_single_phase_only_sensors_gated_on_three_phase():
    """single_phase_only descriptions are dropped on three-phase plants but kept on
    single-phase — the single-phase-only PV/capacity fields would otherwise surface as
    permanently-unavailable orphan entities on three-phase inverters (#94), and
    t_battery would read a frozen, unpopulated single-phase register there (#174)."""
    inv = MagicMock()
    gated_keys = {
        "p_pv",
        "e_pv_day",
        "battery_capacity_kwh",
        "t_battery",
        "soc_kwh",
        "p_grid_out_ph1",
    }

    # Every gated key must actually carry the flag (guards against silent drift if
    # one is renamed/removed) ...
    flagged = {d.key for d in INVERTER_SENSORS if d.single_phase_only}
    assert flagged == gated_keys

    # ... is excluded on three-phase ...
    for key in gated_keys:
        assert _include_inverter_sensor(_inverter_desc(key), inv, True) is False
    # ... and retained on single-phase.
    for key in gated_keys:
        assert _include_inverter_sensor(_inverter_desc(key), inv, False) is True


PER_PHASE_KEYS = {
    f"{field}{n}"
    for field in ("p_meter_active_ac", "p_inverter_active_ac", "p_load_active_ac", "v_out_ac")
    for n in (1, 2, 3)
} | {"i_ac2", "i_ac3"}


def test_per_phase_sensors_gated_to_three_phase():
    """Per-phase grid, inverter output, voltage and current (#328) exist only on
    the three-phase model, so they gate on detected topology - never on a None at
    setup, which a missed first read would make permanent."""
    inv = MagicMock()
    flagged = {d.key for d in INVERTER_SENSORS if d.three_phase_only}
    assert flagged == PER_PHASE_KEYS
    for key in PER_PHASE_KEYS:
        desc = _inverter_desc(key)
        assert desc.skip_if_none is False
        assert _include_inverter_sensor(desc, inv, True) is True
        assert _include_inverter_sensor(desc, inv, False) is False


def test_per_phase_value_fns_read_three_phase_fields():
    from givenergy_modbus.model.inverter import SinglePhaseInverter
    from givenergy_modbus.model.inverter_threephase import ThreePhaseInverter

    for key in PER_PHASE_KEYS:
        desc = _inverter_desc(key)
        assert key in ThreePhaseInverter.model_fields, key
        # A single-phase model never gets these, but the value_fn must not raise.
        assert desc.value_fn(SinglePhaseInverter()) is None


def test_export_power_rate_is_three_phase_only():
    """Export Power Rate Limit (HR1063) exists only on the three-phase model —
    givenergy-modbus #263 renamed it from the bogus p_export_limit and re-scaled it
    to a 0-100 % rate. It is NOT flagged single_phase_only (that flag drops a sensor
    ON three-phase, the opposite of what's wanted); it's gated the reverse way via
    getattr + skip_if_none, so it appears on three-phase and drops on single-phase (#178)."""
    from givenergy_modbus.model.inverter import SinglePhaseInverter
    from givenergy_modbus.model.inverter_threephase import ThreePhaseInverter

    desc = _inverter_desc("export_power_rate")
    assert desc.single_phase_only is False
    assert desc.skip_if_none is True
    # Single-phase model has no such field → value_fn resolves to None → dropped.
    assert not hasattr(SinglePhaseInverter(), "export_power_rate")
    assert desc.value_fn(SinglePhaseInverter()) is None
    # Three-phase model defines it (the field exists; None until a poll populates it).
    assert hasattr(ThreePhaseInverter(), "export_power_rate")
    assert desc.value_fn(ThreePhaseInverter()) is None


def test_device_kind_buckets_to_inverter_ems_gateway():
    """Device-name noun (which drives the entity_id prefix) buckets correctly —
    every actual inverter stays "Inverter"; EMS/Gateway get their own identity."""
    from givenergy_modbus.model.inverter import Model

    from custom_components.givenergy_local.sensor import _device_kind

    assert _device_kind(Model.EMS) == "EMS"
    assert _device_kind(Model.GATEWAY) == "Gateway"
    for m in (Model.HYBRID, Model.AC, Model.AC_3PH, Model.ALL_IN_ONE, Model.HYBRID_3PH):
        assert _device_kind(m) == "Inverter"


def _entity_id(hass, platform: str, unique_id: str) -> str:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None, f"No entity found for unique_id={unique_id!r}"
    return entity_id


def _suggested_precision(hass, unique_id: str) -> int | None:
    """The sensor's suggested display precision, as stored in the entity registry."""
    registry = er.async_get(hass)
    entry = registry.async_get(_entity_id(hass, "sensor", unique_id))
    return entry.options.get("sensor", {}).get("suggested_display_precision")


async def test_expected_sensor_count(hass, setup_integration):
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, setup_integration.entry_id)
    sensors = [e for e in entries if e.domain == "sensor"]
    # 1 battery → inverter sensors + battery aggregates + per-cell entities
    # (created by default — the test entry has no expose_per_cell key, so it
    # resolves on) + coordinator diagnostics, minus e_load_total which only
    # exists on three-phase models (#154).
    # -1: e_load_today (3ph-only). -2: the Inverter Output pair reads None on
    # hybrids (modbus 2.10.0 Slice A — only Model.AC/ALL_IN_ONE populate it).
    # -1: export_power_rate (3ph-only HR1063, absent on the single-phase mock — #178).
    # Minus the three_phase_only per-phase readings (#328).
    expected = (
        len(INVERTER_SENSORS)
        + len(BATTERY_SENSORS)
        + len(BATTERY_CELL_SENSORS)
        + len(COORDINATOR_SENSORS)
        - 4
        - len(PER_PHASE_KEYS)
        # The three HR300 nameplate sensors need the AC-config block, which the
        # default (coarse Model.HYBRID) plant doesn't expose.
        - 3
    )
    assert len(sensors) == expected


def test_comms_counter_descriptions_compute_total_and_breakdown():
    """The CRC/splice diagnostic counters sum across devices and expose a
    per-device breakdown attribute (None when nothing has been counted)."""
    by_key = {d.key: d for d in COORDINATOR_SENSORS}
    coord = SimpleNamespace(
        crc_failures_by_device={0x33: 2, 0x32: 1},
        splice_rejections_by_device={},
        splice_holds_by_device={0x70: 5},
        read_retries_by_device={0x33: 8},
        cold_start_held_by_device={0x32: 3},
    )

    for key in (
        "crc_failures",
        "splice_rejections",
        "splice_holds",
        "read_retries",
        "cold_start_holds",
    ):
        desc = by_key[key]
        assert desc.state_class == SensorStateClass.TOTAL_INCREASING
        assert desc.entity_category == EntityCategory.DIAGNOSTIC
        assert desc.attributes_fn is not None

    assert by_key["crc_failures"].value_fn(coord) == 3
    assert by_key["crc_failures"].attributes_fn(coord) == {"per_device": {"0x32": 1, "0x33": 2}}
    assert by_key["splice_rejections"].value_fn(coord) == 0
    assert by_key["splice_rejections"].attributes_fn(coord) is None
    assert by_key["splice_holds"].value_fn(coord) == 5
    assert by_key["read_retries"].value_fn(coord) == 8
    assert by_key["cold_start_holds"].value_fn(coord) == 3


async def test_comms_counter_sensors_default_to_zero(hass, setup_integration):
    """The five noise-floor counters are created and read 0 on a clean plant."""
    for key in (
        "crc_failures",
        "splice_rejections",
        "splice_holds",
        "read_retries",
        "cold_start_holds",
    ):
        state = hass.states.get(_entity_id(hass, "sensor", f"SA1234G123_{key}"))
        assert state is not None, f"{key} sensor should be created"
        assert state.state == "0"


def test_managed_inverter_sensor_descriptions():
    """Managed-inverter summary sensors carry the right units/classes, and the
    status value_fn renders an enum's name while tolerating None."""
    from types import SimpleNamespace

    from homeassistant.components.sensor import SensorDeviceClass

    from custom_components.givenergy_local.sensor import MANAGED_INVERTER_SENSORS

    by_key = {d.key: d for d in MANAGED_INVERTER_SENSORS}
    assert set(by_key) == {"status", "power", "battery_soc", "temperature"}
    assert by_key["power"].device_class == SensorDeviceClass.POWER
    assert by_key["power"].native_unit_of_measurement == "W"
    assert by_key["battery_soc"].device_class == SensorDeviceClass.BATTERY
    assert by_key["temperature"].device_class == SensorDeviceClass.TEMPERATURE
    assert by_key["temperature"].native_unit_of_measurement == "°C"

    status_fn = by_key["status"].value_fn
    assert status_fn(SimpleNamespace(status=SimpleNamespace(name="ONLINE"))) == "ONLINE"
    assert status_fn(SimpleNamespace(status=None)) is None


async def test_inverter_device_model_uses_detected_plant_type(hass, mock_client, mock_config_entry):
    """A Gen 3 HV hybrid (DTC 81xx) decodes HR0 to the coarse family "8", which is
    ALL_IN_ONE, so labelling the device from inverter.model called it an All In One
    (#323). The label must come from the detected plant type instead."""
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    mock_client.plant.inverter.model = Model.ALL_IN_ONE
    mock_client.plant.capabilities = PlantCapabilities(
        device_type=Model.HYBRID_HV_GEN3,
        inverter_address=0x11,
        meter_addresses=[],
        lv_battery_addresses=[],
        bcu_stacks=[],
    )

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    device = next(
        (d for d in dr.async_get(hass).devices if (DOMAIN, "SA1234G123") in d.identifiers), None
    )
    assert device is not None
    assert device.model == "Hybrid HV (Gen 3)"
    assert device.name == "GivEnergy Inverter SA1234G123"


def test_every_model_has_a_display_name():
    """No Model falls through to its raw enum name on the device page."""
    from givenergy_modbus.model.inverter import Model

    from custom_components.givenergy_local.sensor import _MODEL_NAMES

    assert set(_MODEL_NAMES) == set(Model)


async def test_single_phase_only_sensors_absent_on_three_phase(
    hass, mock_client, mock_config_entry
):
    """On a three-phase plant the single-phase-only PV/capacity/battery-temperature
    sensors must not be created — the PV/capacity ones would render as
    permanently-unavailable orphans (#94), and t_battery reads a frozen, unpopulated
    single-phase register on three-phase (#174). The default (single-phase) fixture
    keeps them, asserted by test_expected_sensor_count.
    """
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    mock_client.plant.capabilities = PlantCapabilities(
        device_type=Model.HYBRID_3PH,
        inverter_address=0x32,
        meter_addresses=[],
        lv_battery_addresses=[0x32],
        bcu_stacks=[],
    )

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for key in ("p_pv", "e_pv_day", "battery_capacity_kwh", "t_battery"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None, (
            f"{key} should be suppressed on three-phase"
        )


async def test_per_phase_sensors_on_three_phase(hass, mock_client, mock_config_entry):
    """#328: phase 2 and 3 readings appear on a three-phase plant. Meter power is
    signed, positive = export: on the reporter's capture, per-phase load equals
    inverter output minus meter power while import reads 0."""
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    mock_client.plant.capabilities = PlantCapabilities(
        device_type=Model.HYBRID_3PH,
        inverter_address=0x32,
        meter_addresses=[],
        lv_battery_addresses=[0x32],
        bcu_stacks=[],
    )
    inv = mock_client.plant.inverter
    inv.p_meter_active_ac1, inv.p_meter_active_ac2, inv.p_meter_active_ac3 = 62, 0, -15
    inv.p_inverter_active_ac1, inv.p_inverter_active_ac2 = 397, 385
    inv.p_inverter_active_ac3 = 5
    inv.p_load_active_ac1, inv.p_load_active_ac2, inv.p_load_active_ac3 = 335, 385, 20
    inv.v_out_ac1, inv.v_out_ac2, inv.v_out_ac3 = 247.4, 247.4, 245.9
    inv.i_ac2, inv.i_ac3 = 2.0, 0.9

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    expected = {
        "p_meter_active_ac1": ("62", "Grid Power L1"),
        "p_meter_active_ac3": ("-15", "Grid Power L3"),
        "p_inverter_active_ac2": ("385", "Inverter Output Power L2"),
        "p_load_active_ac1": ("335", "Load Power L1"),
        "v_out_ac3": ("245.9", "Phase Voltage L3"),
        "i_ac3": ("0.9", "AC Output Current L3"),
    }
    registry = er.async_get(hass)
    for key, (value, name) in expected.items():
        eid = registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}")
        assert eid is not None, key
        entry = registry.async_get(eid)
        if entry.disabled_by is None:
            assert hass.states.get(eid).state == value, key
        assert (entry.original_name or "").endswith(name), (key, entry.original_name)


async def test_per_phase_sensors_absent_on_single_phase(hass, setup_integration):
    registry = er.async_get(hass)
    for key in PER_PHASE_KEYS:
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None, key


async def test_pv_power_sensor(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_p_pv"))
    assert state.state == "2500"
    assert state.attributes["unit_of_measurement"] == "W"


async def test_battery_soc_sensor(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_battery_soc"))
    assert state.state == "85"
    assert state.attributes["unit_of_measurement"] == "%"


def test_soc_kwh_value_fn():
    """#248: SOC-scaled nominal capacity — the Predbat soc_kw figure — is
    None-safe on either missing input (skip_if_none then drops the sensor)."""
    desc = _inverter_desc("soc_kwh")
    inv = MagicMock()
    inv.battery_soc = 85
    inv.battery_capacity_kwh = 8.19
    assert desc.value_fn(inv) == pytest.approx(6.9615)
    inv.battery_soc = None
    assert desc.value_fn(inv) is None
    inv.battery_soc = 85
    inv.battery_capacity_kwh = None
    assert desc.value_fn(inv) is None


async def test_soc_kwh_sensor_reads(hass, setup_integration):
    """#248: Battery SOC kWh surfaces natively (85% of 8.19 kWh nominal)."""
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_soc_kwh"))
    assert float(state.state) == pytest.approx(6.9615)
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["device_class"] == "energy_storage"


async def test_grid_power_sensor_negative_is_import(hass, setup_integration):
    # p_grid_out is negative when importing from grid
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_grid_power"))
    assert float(state.state) == -800


async def test_work_time_total_reported_in_hours(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_work_time_total"))
    # Raw register is already in hours — no conversion applied (see sensor.py).
    assert float(state.state) == 36055
    assert state.attributes["unit_of_measurement"] == "h"


async def test_inverter_device_info(hass, setup_integration):
    registry = er.async_get(hass)
    entry = registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_p_pv")
    entity_entry = registry.async_get(entry)

    dev_registry = dr.async_get(hass)
    device = dev_registry.async_get(entity_entry.device_id)
    assert device is not None
    assert device.manufacturer == "GivEnergy"
    assert device.serial_number == "SA1234G123"


async def test_battery_soc_per_battery_sensor(hass, setup_integration):
    # Battery sensor unique_id uses the battery serial, not the inverter serial
    state = hass.states.get(_entity_id(hass, "sensor", "BT1234A001_soc"))
    assert state.state == "85"


async def test_battery_device_linked_to_inverter(hass, setup_integration):
    registry = er.async_get(hass)
    entry = registry.async_get_entity_id("sensor", DOMAIN, "BT1234A001_soc")
    entity_entry = registry.async_get(entry)

    dev_registry = dr.async_get(hass)
    battery_device = dev_registry.async_get(entity_entry.device_id)
    assert battery_device is not None
    # Battery device must be linked via the inverter device
    assert battery_device.via_device_id is not None


async def test_per_cell_voltage_sensors_created(hass, setup_integration):
    """All 16 per-cell voltage entities should be registered."""
    registry = er.async_get(hass)
    for i in range(1, 17):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"BT1234A001_v_cell_{i:02d}")
        assert entity_id is not None, f"Cell {i} voltage entity not registered"
        state = hass.states.get(entity_id)
        assert state.attributes["unit_of_measurement"] == "V"


async def test_cell_voltage_value(hass, setup_integration):
    """Cell voltages report the underlying battery value verbatim."""
    state = hass.states.get(_entity_id(hass, "sensor", "BT1234A001_v_cell_01"))
    # mock_battery sets v_cell_01 to 3.275 + 1*0.001 = 3.276
    assert float(state.state) == 3.276


async def test_cell_temperature_groups_created(hass, setup_integration):
    """All 4 cell-group temperature entities should be registered."""
    registry = er.async_get(hass)
    for a, b in [(1, 4), (5, 8), (9, 12), (13, 16)]:
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"BT1234A001_t_cells_{a:02d}_{b:02d}"
        )
        assert entity_id is not None
        state = hass.states.get(entity_id)
        assert state.attributes["unit_of_measurement"] == "°C"


async def test_bms_internal_sensors_present(hass, setup_integration):
    """BMS MOSFET temperature, cell voltage sum, and cell count are exposed."""
    assert hass.states.get(_entity_id(hass, "sensor", "BT1234A001_t_bms_mosfet")).state == "28.4"
    assert (
        float(hass.states.get(_entity_id(hass, "sensor", "BT1234A001_v_cells_sum")).state) == 52.412
    )
    assert hass.states.get(_entity_id(hass, "sensor", "BT1234A001_num_cells")).state == "16"


async def test_bms_diagnostic_sensors_present(hass, setup_integration):
    """The bms_firmware_version, cap_design2 and usb_device_inserted sensors are exposed."""
    assert (
        hass.states.get(_entity_id(hass, "sensor", "BT1234A001_bms_firmware_version")).state
        == "3005"
    )
    cap_alt = hass.states.get(_entity_id(hass, "sensor", "BT1234A001_cap_design2"))
    assert float(cap_alt.state) == 9.5
    assert cap_alt.attributes["unit_of_measurement"] == "Ah"
    # usb_device_inserted is rendered as 4-char hex (uint16 value).
    assert (
        hass.states.get(_entity_id(hass, "sensor", "BT1234A001_usb_device_inserted")).state
        == "0x0008"
    )


async def test_bms_status_warning_rendered_as_hex(hass, setup_integration):
    """BMS status / warning bytes surface as 2-char hex strings, not decimals."""
    # status_3 is set to 0xA5 in the fixture; the rest are 0x00.
    assert hass.states.get(_entity_id(hass, "sensor", "BT1234A001_status_3")).state == "0xA5"
    assert hass.states.get(_entity_id(hass, "sensor", "BT1234A001_status_1")).state == "0x00"
    assert hass.states.get(_entity_id(hass, "sensor", "BT1234A001_warning_1")).state == "0x00"
    # The remaining status_* registers (every index 1–7 is wired up in a loop)
    # and warning_2 are all exposed too, each rendered as 0x00 from the fixture.
    for key in ("status_2", "status_4", "status_5", "status_6", "status_7", "warning_2"):
        assert hass.states.get(_entity_id(hass, "sensor", f"BT1234A001_{key}")).state == "0x00"
    # Hex-formatted sensors deliberately omit state_class so HA doesn't
    # try to roll them into long-term statistics.
    state = hass.states.get(_entity_id(hass, "sensor", "BT1234A001_status_3"))
    assert "state_class" not in state.attributes


def test_battery_hex_formatter_branches():
    """The _battery_hex value_fn: formats ints, unwraps Enum-like `.value`, and
    fails soft (None) on missing or non-numeric attributes."""

    from custom_components.givenergy_local.sensor import _battery_hex

    fn = _battery_hex("status_1", width=2)
    # Plain int → fixed-width hex.
    assert fn(SimpleNamespace(status_1=0xA5)) == "0xA5"
    # Enum-like object → underlying numeric value is pulled before formatting
    # (mirrors the inverter's usb_device_inserted having gone Enum upstream).
    assert fn(SimpleNamespace(status_1=SimpleNamespace(value=0x07))) == "0x07"
    # Missing attribute → None (surfaces as `unknown`, never raises).
    assert fn(SimpleNamespace()) is None
    # Present but non-numeric → None rather than a formatting crash.
    assert fn(SimpleNamespace(status_1="oops")) is None
    # Width is honoured (uint16 fields render as 4 chars).
    assert _battery_hex("warning_2", width=4)(SimpleNamespace(warning_2=0x08)) == "0x0008"


async def test_cell_voltages_attached_to_battery_device(hass, setup_integration):
    """Per-cell sensors live on the battery device, not the inverter device."""

    registry = er.async_get(hass)
    dev_registry = dr.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, "BT1234A001_v_cell_01")
    entity_entry = registry.async_get(entity_id)
    device = dev_registry.async_get(entity_entry.device_id)
    assert device.serial_number == "BT1234A001"


async def test_new_inverter_sensors_present(hass, setup_integration):
    """Spot-check a handful of the newly-added inverter sensors."""
    cases = {
        "system_mode": "1",
        "charge_status": "charging",
        "i_ac1": "5.2",
        "p_combined_generation": "2500",
        "p_backup": "0",
        "num_phases": "1",
        "num_mppt": "2",
        "arm_firmware_version": "449",
    }
    for key, expected in cases.items():
        state = hass.states.get(_entity_id(hass, "sensor", f"SA1234G123_{key}"))
        assert state.state == expected, f"{key}: expected {expected!r}, got {state.state!r}"


async def test_enum_sensors_render_as_human_readable(hass, setup_integration):
    """meter_type and battery_type enums should surface as lowercase enum keys, not ints."""
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_battery_type"))
    assert state.state == "lithium"
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_meter_type"))
    assert state.state == "ct_or_em418"


async def test_battery_capacity_sensors(hass, setup_integration):
    """Battery capacity is exposed both in Ah and as the computed kWh field."""
    ah = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_battery_capacity_ah"))
    assert ah.state == "160"
    assert ah.attributes["unit_of_measurement"] == "Ah"

    kwh = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_battery_capacity_kwh"))
    assert float(kwh.state) == 8.19
    assert kwh.attributes["unit_of_measurement"] == "kWh"


async def test_consecutive_failures_starts_at_zero(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_consecutive_failures"))
    assert state.state == "0"


async def test_last_successful_refresh_set_after_setup(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_last_successful_refresh"))
    # After a successful first refresh the timestamp should be populated
    assert state.state not in ("unknown", "unavailable")


async def test_diagnostic_sensors_available_during_coordinator_failure(
    hass, mock_client, mock_config_entry
):
    """Coordinator diagnostic sensors must remain available even when updates fail."""
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Make subsequent refreshes time out
    mock_client.refresh.side_effect = TimeoutError()
    from custom_components.givenergy_local.const import DOMAIN as _DOMAIN

    coordinator = hass.data[_DOMAIN][mock_config_entry.entry_id]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    failures_id = registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_consecutive_failures")
    refresh_id = registry.async_get_entity_id(
        "sensor", DOMAIN, "SA1234G123_last_successful_refresh"
    )

    assert hass.states.get(failures_id).state == "1"
    assert hass.states.get(refresh_id).state != "unavailable"


async def test_partial_failures_starts_at_zero(hass, setup_integration):
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_partial_failures"))
    assert state.state == "0"


def test_partial_failure_attributes_name_device_and_time():
    """The diagnostic attributes name the dropped bank, count, per-bank detail and
    when it last happened — retained past a clean poll so an intermittent failure
    stays diagnosable (#176)."""
    from datetime import datetime

    from givenergy_modbus.exceptions import ReadFailure

    from custom_components.givenergy_local.sensor import _partial_failure_attributes

    coordinator = MagicMock()
    coordinator.last_partial_failures = [
        ReadFailure(
            device_address=0x34,
            request_type="ReadInputRegisters",
            base_register=60,
            register_count=60,
        )
    ]
    stamp = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)
    coordinator.last_partial_at = stamp

    attrs = _partial_failure_attributes(coordinator)
    assert attrs["last_failed_devices"] == ["0x34"]
    assert attrs["last_failure_count"] == 1
    assert attrs["last_failures"] == ["0x34 ReadInputRegisters @ 60+60"]
    assert attrs["last_partial_at"] == stamp.isoformat()

    # No failures recorded → no attributes.
    coordinator.last_partial_failures = []
    assert _partial_failure_attributes(coordinator) is None


async def test_partial_failures_increments_and_attributes_name_device(
    hass, mock_client, mock_plant, mock_config_entry
):
    """After a partial poll, the sensor increments and its attributes name the
    device(s) that dropped — the only UI signal of a flaky device, since its
    entities stay available with stale data."""
    from givenergy_modbus.exceptions import ReadFailure, RefreshPartiallySucceeded

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # A steady-state partial: battery 0x34's input bank dropped.
    mock_client.refresh.side_effect = RefreshPartiallySucceeded(
        "partial",
        plant=mock_plant,
        failures=[
            ReadFailure(
                device_address=0x34,
                request_type="ReadInputRegisters",
                base_register=60,
                register_count=60,
            )
        ],
        cause=ExceptionGroup("reads", [TimeoutError()]),
    )

    coordinator = hass.data[DOMAIN][mock_config_entry.entry_id]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_partial_failures"))
    assert state.state == "1"
    assert "0x34" in state.attributes["last_failed_devices"]
    assert state.attributes["last_failure_count"] == 1


# ---------------------------------------------------------------------------
# Native display precision (derived from the library's register scaling)
# ---------------------------------------------------------------------------


async def test_native_precision_derived_for_register_backed_sensors(hass, setup_integration):
    """Register-backed numeric sensors get the decimals implied by their scaling."""
    assert _suggested_precision(hass, "BT1234A001_v_cell_01") == 3  # milli
    assert _suggested_precision(hass, "BT1234A001_t_bms_mosfet") == 1  # deci
    assert _suggested_precision(hass, "BT1234A001_cap_design2") == 2  # uint32 -> centi
    assert _suggested_precision(hass, "BT1234A001_soc") == 0  # uint16


async def test_string_rendered_sensor_has_no_precision(hass, setup_integration):
    """usb_device_inserted is a uint16 register rendered as a hex string; it must
    NOT get a display precision (no state_class) or HA would mis-format it."""
    assert _suggested_precision(hass, "BT1234A001_usb_device_inserted") is None


async def test_computed_sensors_use_explicit_precision(hass, setup_integration):
    """Computed (non-register-backed) sensors pin precision in their descriptor."""
    assert _suggested_precision(hass, "SA1234G123_e_pv_day") == 1
    assert _suggested_precision(hass, "SA1234G123_battery_capacity_kwh") == 2
    assert _suggested_precision(hass, "SA1234G123_p_pv") == 0


# --- givenergy-modbus #174: consumption sensor + e_load_day rename + migration ---


async def test_house_consumption_today_sensor(hass, setup_integration):
    """The new derived consumption sensor (the dashboard's real 'Consumed')."""
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_consumption_today"))
    assert state.state == "21.4"


async def test_house_consumption_today_uses_native_register_on_three_phase(
    hass, mock_client, mock_config_entry
):
    """Three-phase inverters meter consumption directly (e_load_today, IR 1396-1397),
    so the same entity key reads the native register there instead of the derived
    single-phase field — dashboards keyed on e_consumption_today keep working (#154).
    The native lifetime counter surfaces alongside it as e_load_total."""
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    inv = mock_client.plant.inverter
    del inv.e_consumption_today  # derived field exists only on single-phase models
    inv.e_load_today = 6.2
    inv.e_load_total = 1234.5
    mock_client.plant.capabilities = PlantCapabilities(
        device_type=Model.HYBRID_3PH,
        inverter_address=0x32,
        meter_addresses=[],
        lv_battery_addresses=[0x32],
        bcu_stacks=[],
    )

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_consumption_today"))
    assert state.state == "6.2"
    total = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_load_total"))
    assert total.state == "1234.5"


async def test_house_consumption_total_absent_on_single_phase(hass, setup_integration):
    """Single-phase units expose no native lifetime consumption register, so the
    e_load_total sensor must not be created there."""
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_e_load_total") is None


async def test_self_consumption_sensors_created(hass, setup_integration):
    """Self-consumption today + lifetime total (PV used on-site) surface as kWh
    energy sensors on a single-phase inverter (#223, givenergy-modbus 2.5.12)."""
    today = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_self_consumption_today"))
    assert today.state == "9.1"
    assert today.attributes["unit_of_measurement"] == "kWh"
    assert today.attributes["device_class"] == "energy"

    total = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_self_consumption_total"))
    assert total.state == "4207.8"
    assert total.attributes["unit_of_measurement"] == "kWh"


async def test_self_consumption_sensors_absent_when_field_missing(
    hass, mock_client, mock_config_entry
):
    """Three-phase models lack the single-phase-only self-consumption fields, so
    skip_if_none must drop both sensors rather than orphan them as unavailable."""
    inv = mock_client.plant.inverter
    del inv.e_self_consumption_today
    del inv.e_self_consumption_total

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_e_self_consumption_today")
        is None
    )
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_e_self_consumption_total")
        is None
    )


async def test_pv_direct_today_sensor_created(hass, setup_integration):
    """PV direct to load (bypassing battery and grid) surfaces as a kWh energy sensor
    on DC-coupled GEN1 hybrids (givenergy-modbus 2.5.13)."""
    entity = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_pv_direct_today"))
    assert entity.state == "5.3"
    assert entity.attributes["unit_of_measurement"] == "kWh"
    assert entity.attributes["device_class"] == "energy"


async def test_pv_direct_today_absent_when_field_missing(hass, mock_client, mock_config_entry):
    """AC-coupled / non-GEN1 DC units return None for e_pv_direct_today;
    skip_if_none must drop the sensor rather than orphan it as unavailable."""
    mock_client.plant.inverter.e_pv_direct_today = None

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_e_pv_direct_today") is None


async def test_battery_nominal_sensors_created(hass, aio_setup_integration):
    """Battery topology nameplate (HR308-310, givenergy-modbus 2.6.0) surfaces as
    diagnostic sensors with power (W), current (A), and percentage units."""
    power = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_battery_nominal_power"))
    assert power.state == "3600"
    assert power.attributes["unit_of_measurement"] == "W"
    assert power.attributes["device_class"] == "power"

    current = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_battery_nominal_current"))
    assert current.state == "70"
    assert current.attributes["unit_of_measurement"] == "A"
    assert current.attributes["device_class"] == "current"

    pct = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_battery_max_charge_pct"))
    assert pct.state == "100"
    assert pct.attributes["unit_of_measurement"] == "%"


@pytest.mark.parametrize(("model", "arm_fw"), [(Model.HYBRID, None), (Model.HYBRID_GEN3, 316)])
async def test_battery_nominal_sensors_need_ac_config_block(
    hass, mock_client, mock_plant, mock_config_entry, model, arm_fw
):
    """The nameplate sensors are gated on has_ac_config_block, not on a decoded value:
    Gen 3 on ARM 316 reads the HR300 bank for battery pause (givenergy-modbus 2.16.0)
    without the rest of that bank being meaningful there."""
    mock_plant.capabilities = plant_capabilities(model, arm_fw)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    for key in ("battery_nominal_power", "battery_nominal_current", "battery_max_charge_pct"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None


async def test_battery_nominal_sensors_absent_when_field_missing(
    hass, mock_client, mock_plant, mock_config_entry
):
    """Inverters that don't decode the HR300 block return None; skip_if_none must drop
    the sensors rather than orphan them as unavailable."""
    mock_plant.capabilities = plant_capabilities(Model.ALL_IN_ONE)
    inv = mock_client.plant.inverter
    inv.battery_nominal_power = None
    inv.battery_nominal_current = None
    inv.battery_max_charge_pct = None

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for key in ("battery_nominal_power", "battery_nominal_current", "battery_max_charge_pct"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None


async def test_ac_charge_today_sensor_replaces_load_energy(hass, setup_integration):
    """e_load_day was a mislabel (it's AC charge); the renamed sensor reads it, and
    nothing remains registered under the old unique_id."""
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_ac_charge_today"))
    assert state.state == "3.8"
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_e_load_day") is None


async def test_unique_id_migration_repoints_e_load_day(hass, mock_client, mock_config_entry):
    """A pre-2.1.1 entity under the old unique_id is re-pointed in place on setup —
    same entity_id (so history/stats survive), new unique_id, old uid gone."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_e_load_day", config_entry=mock_config_entry
    )

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    migrated = registry.async_get(old.entity_id)
    assert migrated is not None, "entity_id was not preserved across the migration"
    assert migrated.unique_id == "SA1234G123_e_ac_charge_today"
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_e_load_day") is None


# --- givenergy-modbus #174/#176: inverter-output pair renamed to PV generation ---


async def test_pv_generation_today_sensor(hass, setup_integration):
    """IR44 is PV generation (not inverter AC output); entity renamed accordingly."""
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_pv_generation_today"))
    assert state.state == "11.2"


async def test_pv_generation_total_sensor(hass, setup_integration):
    """IR45/46 is PV generation total; entity renamed from 'Inverter Output Total'."""
    state = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_e_pv_generation_total"))
    assert state.state == "5100.2"


async def test_inverter_output_old_uids_gone(hass, setup_integration):
    """Old unique_ids must be absent — they've been migrated to the PV generation names."""
    registry = er.async_get(hass)
    for old_uid in ("SA1234G123_e_inverter_out_day", "SA1234G123_e_inverter_out_total"):
        assert registry.async_get_entity_id("sensor", DOMAIN, old_uid) is None, (
            f"Old unique_id {old_uid!r} still registered — unique_id migration didn't run"
        )


async def test_unique_id_migration_repoints_inverter_output_pair(
    hass, mock_client, mock_config_entry
):
    """Pre-2.1.2 entities under the old inverter-output unique_ids are re-pointed in place."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old_today = registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_e_inverter_out_day", config_entry=mock_config_entry
    )
    old_total = registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_e_inverter_out_total", config_entry=mock_config_entry
    )

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    for old_entry, expected_new_uid in (
        (old_today, "SA1234G123_e_pv_generation_today"),
        (old_total, "SA1234G123_e_pv_generation_total"),
    ):
        migrated = registry.async_get(old_entry.entity_id)
        assert migrated is not None, f"entity_id {old_entry.entity_id!r} lost after migration"
        assert migrated.unique_id == expected_new_uid


# --- #52: p_grid_out renamed to grid_power (signed net, not export-only) ---


async def test_grid_power_old_uid_gone(hass, setup_integration):
    """Old p_grid_out unique_id must be absent after migration."""
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_p_grid_out") is None, (
        "Old unique_id 'SA1234G123_p_grid_out' still registered — migration didn't run"
    )


async def test_unique_id_migration_repoints_grid_power(hass, mock_client, mock_config_entry):
    """Pre-rename entities under the old p_grid_out unique_id are re-pointed in place."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_p_grid_out", config_entry=mock_config_entry
    )

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    migrated = registry.async_get(old.entity_id)
    assert migrated is not None, f"entity_id {old.entity_id!r} lost after migration"
    assert migrated.unique_id == "SA1234G123_grid_power"


async def test_unique_id_migration_also_renames_grid_export_power_entity_id(
    hass, mock_client, mock_config_entry
):
    """Migration of p_grid_out → grid_power also renames the entity_id when it
    still carries the old '_grid_export_power' slug, so dashboard references to
    '…_grid_power' resolve to the existing entity rather than a missing one."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_p_grid_out", config_entry=mock_config_entry
    )
    # Simulate the entity_id that HA would have assigned when the sensor was
    # first registered under the old "Grid Export Power" name.
    old_entity_id = "sensor.givenergy_inverter_sa1234g123_grid_export_power"
    registry.async_update_entity(old.entity_id, new_entity_id=old_entity_id)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Old entity_id must be gone and re-issued under the new slug.
    assert registry.async_get(old_entity_id) is None
    new_entity_id = "sensor.givenergy_inverter_sa1234g123_grid_power"
    migrated = registry.async_get(new_entity_id)
    assert migrated is not None, f"entity_id {new_entity_id!r} not found after migration"
    assert migrated.unique_id == "SA1234G123_grid_power"
    assert migrated.entity_id == new_entity_id


async def test_entity_id_rename_fires_when_unique_id_already_migrated(
    hass, mock_client, mock_config_entry
):
    """Idempotency: on an install where an earlier release already moved the
    unique_id to grid_power but left the entity_id at '_grid_export_power', the
    entity_id rename must still fire — it can't be gated on the (now-new) unique_id.
    Regression for the rc1→rc2 path where the rename silently no-op'd."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    # unique_id ALREADY at the new value, entity_id still the stale slug.
    ent = registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_grid_power", config_entry=mock_config_entry
    )
    old_entity_id = "sensor.givenergy_inverter_sa1234g123_grid_export_power"
    registry.async_update_entity(ent.entity_id, new_entity_id=old_entity_id)

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(old_entity_id) is None, "stale entity_id not renamed"
    new_entity_id = "sensor.givenergy_inverter_sa1234g123_grid_power"
    migrated = registry.async_get(new_entity_id)
    assert migrated is not None, f"entity_id {new_entity_id!r} not found after migration"
    assert migrated.unique_id == "SA1234G123_grid_power"


# ---------------------------------------------------------------------------
# All-in-One per-module battery devices (#192)
# ---------------------------------------------------------------------------


def _mock_aio_module(serial: str, address: int, *, valid: bool = True) -> MagicMock:
    """A stand-in AioBatteryModule: 24 cell voltages, 12 populated temps."""
    module = MagicMock()
    module.serial_number = serial
    module.module_address = address
    module.is_valid.return_value = valid
    for i in range(1, 25):
        setattr(module, f"v_cell_{i:02d}", 3.30 + i * 0.001)
    for i in range(1, 13):
        setattr(module, f"t_cell_{i:02d}", 20.0 + i * 0.1)
    for i in range(13, 25):
        setattr(module, f"t_cell_{i:02d}", 0.0)  # unpopulated on real hardware
    return module


def _setup_aio_plant(mock_client, modules: list[MagicMock]) -> None:
    """Reshape the mock plant into an All-in-One exposing `modules`."""
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    addresses = [m.module_address for m in modules]
    mock_client.plant.aio_battery_modules = modules
    mock_client.plant.capabilities = PlantCapabilities(
        device_type=Model.ALL_IN_ONE,
        inverter_address=0x31,
        meter_addresses=[],
        lv_battery_addresses=[],
        bcu_stacks=[],
        aio_battery_module_addresses=addresses,
    )


@pytest.fixture
async def aio_setup(hass, mock_client, mock_config_entry):
    """Set up the integration as an All-in-One with two valid battery modules."""
    _setup_aio_plant(
        mock_client,
        [_mock_aio_module("HX2414G831", 0x50), _mock_aio_module("HX2414G832", 0x51)],
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    return mock_config_entry


async def test_aio_modules_create_one_device_each(hass, aio_setup):
    """Each module is its own device, keyed by serial and linked to the inverter."""
    registry = er.async_get(hass)
    dev_registry = dr.async_get(hass)
    for serial in ("HX2414G831", "HX2414G832"):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{serial}_v_cell_01")
        assert entity_id is not None, f"module {serial} has no cell sensor"
        device = dev_registry.async_get(registry.async_get(entity_id).device_id)
        assert device is not None
        assert (DOMAIN, serial) in device.identifiers
        assert device.serial_number == serial
        assert device.model == "AIO Battery Module"
        # Parented to the AIO inverter device specifically, not just any parent.
        inverter_device = next(
            (d for d in dev_registry.devices if (DOMAIN, "SA1234G123") in d.identifiers), None
        )
        assert inverter_device is not None
        assert device.via_device_id == inverter_device.id


async def test_aio_module_all_24_voltage_cells(hass, aio_setup):
    registry = er.async_get(hass)
    for i in range(1, 25):
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, f"HX2414G831_v_cell_{i:02d}") is not None
        ), f"v_cell_{i:02d} missing"
    state = hass.states.get(_entity_id(hass, "sensor", "HX2414G831_v_cell_01"))
    assert float(state.state) == 3.301  # 3.30 + 1*0.001
    assert state.attributes["unit_of_measurement"] == "V"


async def test_aio_module_entity_tracks_serial_not_list_index(hass, aio_setup):
    """If a module drops out and the list reindexes, each entity must keep
    reporting its own module — never cross-wire to a neighbour, and go
    unavailable when its module is absent (#192 review)."""
    coordinator = hass.data[DOMAIN][aio_setup.entry_id]
    # The first module (HX2414G831) drops out of the poll; only the second
    # (HX2414G832) remains, now at list index 0 with a distinctive cell value.
    surviving = _mock_aio_module("HX2414G832", 0x51)
    surviving.v_cell_01 = 3.500
    coordinator.data.aio_battery_modules = [surviving]
    coordinator.async_set_updated_data(coordinator.data)
    await hass.async_block_till_done()

    # The survivor reports its own value under its own serial — not the dropped
    # module's (which would be the bug if entities indexed by position).
    survivor_state = hass.states.get(_entity_id(hass, "sensor", "HX2414G832_v_cell_01"))
    assert float(survivor_state.state) == 3.500
    # The dropped module's entity goes unavailable rather than borrowing index 0.
    dropped_state = hass.states.get(_entity_id(hass, "sensor", "HX2414G831_v_cell_01"))
    assert dropped_state.state == "unavailable"


async def test_aio_module_exposes_only_first_twelve_temps(hass, aio_setup):
    """Cells 1-12 get temperature sensors; 13-24 (zero on hardware) are omitted."""
    registry = er.async_get(hass)
    for i in range(1, 13):
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, f"HX2414G831_t_cell_{i:02d}") is not None
        ), f"t_cell_{i:02d} should exist"
    for i in range(13, 25):
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, f"HX2414G831_t_cell_{i:02d}") is None
        ), f"t_cell_{i:02d} should not be exposed"


async def test_aio_module_with_invalid_serial_is_skipped(hass, mock_client, mock_config_entry):
    """A module with a blank/invalid serial can't anchor a device, so it's skipped."""
    _setup_aio_plant(
        mock_client,
        [_mock_aio_module("HX2414G831", 0x50), _mock_aio_module("", 0x51, valid=False)],
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    dev_registry = dr.async_get(hass)
    modules = [
        d
        for d in dr.async_entries_for_config_entry(dev_registry, mock_config_entry.entry_id)
        if d.model == "AIO Battery Module"
    ]
    assert len(modules) == 1
    assert modules[0].serial_number == "HX2414G831"


async def test_aio_modules_dedup_duplicate_serial(hass, mock_client, mock_config_entry):
    """Two modules reporting the same serial create exactly one device — the
    duplicate is skipped rather than colliding on unique_id (#194)."""
    _setup_aio_plant(
        mock_client,
        [_mock_aio_module("HX2414G831", 0x50), _mock_aio_module("HX2414G831", 0x51)],
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    dev_registry = dr.async_get(hass)
    modules = [
        d
        for d in dr.async_entries_for_config_entry(dev_registry, mock_config_entry.entry_id)
        if d.model == "AIO Battery Module"
    ]
    assert len(modules) == 1
    assert modules[0].serial_number == "HX2414G831"


async def test_non_aio_plant_creates_no_module_entities(hass, setup_integration):
    """The default (non-AIO) fixture must not create any per-module entities."""
    dev_registry = dr.async_get(hass)
    modules = [
        d
        for d in dr.async_entries_for_config_entry(dev_registry, setup_integration.entry_id)
        if d.model == "AIO Battery Module"
    ]
    assert modules == []


def test_aio_module_sensor_descriptions_cover_expected_cells():
    """Exactly v_cell_01..24 and t_cell_01..12 — exact sets, so a shifted or
    missing index is caught, not just a matching count."""
    keys = [d.key for d in AIO_MODULE_CELL_SENSORS]
    assert len(keys) == len(set(keys))
    assert {k for k in keys if k.startswith("v_cell_")} == {f"v_cell_{i:02d}" for i in range(1, 25)}
    assert {k for k in keys if k.startswith("t_cell_")} == {f"t_cell_{i:02d}" for i in range(1, 13)}


# ---------------------------------------------------------------------------
# HV battery stack (BCU) device + sensors (#95)
# ---------------------------------------------------------------------------


def _mock_bcu(version: str = "GA000009", **overrides) -> MagicMock:
    """A stand-in BCU with the pack-level fields the HV-stack sensors read."""
    bcu = MagicMock()
    bcu.pack_software_version = version
    bcu.is_valid.return_value = bool(version)
    defaults = {
        "battery_voltage": 220.0,
        "battery_current": 12.5,
        "battery_soc_max": 99,
        "battery_soc_min": 97,
        "battery_soh": 100,
        "charge_energy_total": 1234.5,
        "discharge_energy_total": 1100.2,
        "charge_energy_today": 5.5,
        "discharge_energy_today": 4.4,
        "battery_nominal_capacity_ah": 160.0,
        "remaining_battery_capacity_ah": 158.9,
        "number_of_cycles": 123.0,
    }
    for name, value in {**defaults, **overrides}.items():
        setattr(bcu, name, value)
    return bcu


def _mock_bmu(serial: str = "HV2301A001", bmu_index: int = 0) -> MagicMock:
    """A stand-in HV module (BMU) with a voltage/temperature gradient across its
    24 cells, so min/max/delta roll-ups have distinct, checkable values."""
    bmu = MagicMock()
    bmu.serial_number = serial
    bmu.is_valid.return_value = bool(serial.strip())
    bmu.bmu_index = bmu_index
    for i in range(1, 25):
        setattr(bmu, f"v_cell_{i:02d}", round(3.300 + i * 0.001, 3))  # 3.301..3.324
        setattr(bmu, f"t_cell_{i:02d}", round(35.0 + i * 0.1, 1))  # 35.1..37.4
    return bmu


def _mock_hv_stack(address: int, bcu: MagicMock, bmus: list[MagicMock] | None = None) -> MagicMock:
    stack = MagicMock()
    stack.device_address = address
    stack.bcu = bcu
    # Explicit list (not the auto-mock) so the per-module loop iterates a known
    # set — defaults to no modules, matching the pre-#179 stack-only tests.
    stack.bmus = bmus if bmus is not None else []
    return stack


def _setup_hv_plant(mock_client, stacks: list[MagicMock]) -> None:
    """Reshape the mock plant into an All-in-One exposing HV `stacks`."""
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    mock_client.plant.hv_stacks = stacks
    mock_client.plant.capabilities = PlantCapabilities(
        device_type=Model.ALL_IN_ONE,
        inverter_address=0x31,
        meter_addresses=[],
        lv_battery_addresses=[],
        bcu_stacks=[(s.device_address - 0x70, 4) for s in stacks],
    )


@pytest.fixture
async def hv_setup(hass, mock_client, mock_config_entry):
    """Set up the integration as an All-in-One with one HV battery stack at 0x70."""
    _setup_hv_plant(mock_client, [_mock_hv_stack(0x70, _mock_bcu())])
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    return mock_config_entry


async def test_hv_stack_creates_one_device(hass, hv_setup):
    """The HV stack is its own device, keyed by inverter serial + address and
    linked to the inverter; its headline battery_voltage sensor exists."""
    registry = er.async_get(hass)
    dev_registry = dr.async_get(hass)
    device_id = "SA1234G123_hvstack_0x70"
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{device_id}_battery_voltage")
    assert entity_id is not None, "HV stack has no battery_voltage sensor"
    device = dev_registry.async_get(registry.async_get(entity_id).device_id)
    assert device is not None
    assert (DOMAIN, device_id) in device.identifiers
    assert device.name == "GivEnergy HV Battery SA1234G123 Stack 0x70"
    assert device.model == "HV Battery Stack (BCU)"
    assert device.sw_version == "GA000009"
    inverter_device = next(
        (d for d in dev_registry.devices if (DOMAIN, "SA1234G123") in d.identifiers), None
    )
    assert inverter_device is not None
    assert device.via_device_id == inverter_device.id
    # The value comes off the BCU pack voltage (fixes the inverter-level Unknown).
    state = hass.states.get(entity_id)
    assert float(state.state) == 220.0
    assert state.attributes["unit_of_measurement"] == "V"


async def test_aio_model_suppresses_pv_sensors_even_with_empty_modules(hass, hv_setup):
    """The AIO gate keys off the detected model (Model.ALL_IN_ONE, restored from the
    capabilities cache), not decoded module telemetry. hv_setup is an AIO whose
    aio_battery_modules list is empty (the cold-start / transient-drop case), yet the
    PV/solar-only inverter sensors must still be suppressed (#95, review). The derived
    House Consumption Today joins the gated set: its PV/grid inputs are under identity
    investigation on AIO (modbus#293) and there is no raw backing figure."""
    registry = er.async_get(hass)
    for key in ("num_mppt", "e_solar_diverter", "e_consumption_today"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None, key
    # Sanity: the inverter-sensor loop did run (only the PV/solar fields were gated).
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_system_mode") is not None


async def test_hv_stack_names_unique_across_stacks(hass, mock_client, mock_config_entry):
    """Stack device names carry serial + bus address — the same token as the device
    id, logs, CLI and diagnostics (one namespace, no off-by-one mapping) — so
    multi-stack and multi-entry installs never collide into HA's "_2" slug (#95)."""
    _setup_hv_plant(
        mock_client,
        [_mock_hv_stack(0x70, _mock_bcu()), _mock_hv_stack(0x72, _mock_bcu())],
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    dev_registry = dr.async_get(hass)
    names = {
        d.name
        for d in dr.async_entries_for_config_entry(dev_registry, mock_config_entry.entry_id)
        if d.model == "HV Battery Stack (BCU)"
    }
    assert names == {
        "GivEnergy HV Battery SA1234G123 Stack 0x70",
        "GivEnergy HV Battery SA1234G123 Stack 0x72",
    }


async def test_upgrade_removes_house_consumption_on_aio(hass, mock_client, mock_config_entry):
    """Upgrade path (#95): an existing AIO entry carries the House Consumption Today
    row a pre-gate version created; reconciliation removes exactly that row and
    leaves the retained inverter sensors alone."""
    _setup_hv_plant(mock_client, [_mock_hv_stack(0x70, _mock_bcu())])
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_e_consumption_today", config_entry=mock_config_entry
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_e_consumption_today") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_system_mode") is not None


async def test_non_hv_plant_creates_no_stack_entities(hass, setup_integration):
    """The default (non-HV) fixture must not create any HV-stack devices."""
    dev_registry = dr.async_get(hass)
    stacks = [
        d
        for d in dr.async_entries_for_config_entry(dev_registry, setup_integration.entry_id)
        if d.model == "HV Battery Stack (BCU)"
    ]
    assert stacks == []


def test_hv_stack_sensor_descriptions_cover_expected_fields():
    """Exact key set, and the headline bug-fix sensor (battery_voltage) is a
    VOLTAGE sensor in volts."""
    from homeassistant.components.sensor import SensorDeviceClass

    keys = {d.key for d in HV_STACK_SENSORS}
    assert keys == {
        "battery_voltage",
        "battery_current",
        "battery_soc_max",
        "battery_soc_min",
        "battery_soh",
        "charge_energy_total",
        "discharge_energy_total",
        "charge_energy_today",
        "discharge_energy_today",
        "battery_nominal_capacity_ah",
        "remaining_battery_capacity_ah",
        "number_of_cycles",
        "pack_software_version",
    }
    # battery_power is deliberately absent: on a real AIO BCU it reads a 0xFFFF
    # sentinel (~65.53 kW) when discharging and 0 when idle, never a usable figure —
    # the inverter-level Battery Power is authoritative (#95, AberDino).
    assert "battery_power" not in keys
    voltage = next(d for d in HV_STACK_SENSORS if d.key == "battery_voltage")
    assert voltage.device_class == SensorDeviceClass.VOLTAGE
    assert voltage.native_unit_of_measurement == "V"
    energy = next(d for d in HV_STACK_SENSORS if d.key == "charge_energy_total")
    assert energy.native_unit_of_measurement == "kWh"


async def test_hv_stack_resolves_by_address_not_index(hass, mock_client, mock_config_entry):
    """If a stack drops out and the list reindexes, each entity keeps reporting
    its own stack by device address, and the dropped one goes unavailable."""
    _setup_hv_plant(
        mock_client,
        [
            _mock_hv_stack(0x70, _mock_bcu()),
            _mock_hv_stack(0x71, _mock_bcu(battery_voltage=333.0)),
        ],
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_config_entry.entry_id]
    # The first stack (0x70) drops out; only 0x71 remains, now at index 0.
    coordinator.data.hv_stacks = [_mock_hv_stack(0x71, _mock_bcu(battery_voltage=333.0))]
    coordinator.async_set_updated_data(coordinator.data)
    await hass.async_block_till_done()

    survivor_id = _entity_id(hass, "sensor", "SA1234G123_hvstack_0x71_battery_voltage")
    assert float(hass.states.get(survivor_id).state) == 333.0
    dropped_id = _entity_id(hass, "sensor", "SA1234G123_hvstack_0x70_battery_voltage")
    assert hass.states.get(dropped_id).state == "unavailable"


async def test_hv_stack_with_invalid_bcu_is_skipped(hass, mock_client, mock_config_entry):
    """A stack whose BCU didn't decode (no pack version) anchors no device."""
    _setup_hv_plant(
        mock_client,
        [_mock_hv_stack(0x70, _mock_bcu()), _mock_hv_stack(0x71, _mock_bcu(version=""))],
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    dev_registry = dr.async_get(hass)
    stacks = [
        d
        for d in dr.async_entries_for_config_entry(dev_registry, mock_config_entry.entry_id)
        if d.model == "HV Battery Stack (BCU)"
    ]
    assert len(stacks) == 1
    assert (DOMAIN, "SA1234G123_hvstack_0x70") in stacks[0].identifiers


def test_hv_stack_sensor_unavailable_when_backing_ir_block_stale(mock_plant):
    """A BCU IR bank that stopped committing past the ceiling drops the stack's
    sensors to unavailable, queried against the stack's own device address (0x70)."""
    from datetime import timedelta

    from givenergy_modbus.model.register import IR

    from custom_components.givenergy_local.sensor import GivEnergyHvStackSensor

    stack = _mock_hv_stack(0x70, _mock_bcu())
    mock_plant.hv_stacks = [stack]

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    desc = next(d for d in HV_STACK_SENSORS if d.key == "battery_voltage")
    entity = GivEnergyHvStackSensor(coordinator, desc, 0, "parent-device-id")
    # Mock BCU has no register LUT, so inject the source register the resolver
    # would derive from the real model (battery_voltage = IR73).
    entity._source_ir_registers = (IR(73),)
    mock_plant.register_age = MagicMock()

    mock_plant.register_age.return_value = 35.0
    assert entity.available is True
    (addr, reg) = mock_plant.register_age.call_args.args
    assert addr == 0x70  # the stack's device address, not a list index
    assert (reg.reg_type, reg.index) == ("IR", 73)
    mock_plant.register_age.return_value = 600.0
    assert entity.available is False
    mock_plant.register_age.return_value = None
    assert entity.available is True
    # Stack absent from the poll: unavailable, freshness not even consulted.
    mock_plant.hv_stacks = []
    mock_plant.register_age.reset_mock()
    mock_plant.register_age.return_value = 35.0
    assert entity.available is False
    mock_plant.register_age.assert_not_called()


# ---------------------------------------------------------------------------
# Battery-data-only option (#95)
# ---------------------------------------------------------------------------


async def _setup_battery_data_only(hass, mock_client, *, enabled: bool):
    """Set up an HV+battery plant with the battery-data-only option set."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    _setup_hv_plant(mock_client, [_mock_hv_stack(0x70, _mock_bcu())])
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.1.100", "port": 8899, "scan_interval": 30},
        options={CONF_BATTERY_DATA_ONLY: enabled},
        unique_id="SA1234G123",
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_battery_data_only_suppresses_control_platforms(hass, mock_client):
    """With the option on, no control entities (switch/number/select/time) exist."""
    entry = await _setup_battery_data_only(hass, mock_client, enabled=True)
    registry = er.async_get(hass)
    control_domains = {
        e.domain
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.domain in ("switch", "number", "select", "time")
    }
    assert control_domains == set()


async def test_battery_data_only_keeps_battery_drops_inverter_sensors(hass, mock_client):
    """With the option on, battery/stack/coordinator sensors remain while
    inverter-level system sensors (incl. the misleading derived ones) are gone."""
    await _setup_battery_data_only(hass, mock_client, enabled=True)
    registry = er.async_get(hass)

    def has(unique_id: str) -> bool:
        return registry.async_get_entity_id("sensor", DOMAIN, unique_id) is not None

    # Kept: HV stack, LV battery pack, coordinator diagnostics.
    assert has("SA1234G123_hvstack_0x70_battery_voltage")
    assert has("BT1234A001_soc")
    assert has("SA1234G123_last_successful_refresh")
    # Dropped: inverter-level system + derived sensors AberDino flagged.
    assert not has("SA1234G123_p_pv")
    assert not has("SA1234G123_e_consumption_today")
    assert not has("SA1234G123_e_discharge_year")
    assert not has("SA1234G123_battery_soc")


async def test_battery_data_only_off_creates_controls_and_inverter_sensors(hass, mock_client):
    """Sanity guard against inverted logic: option off yields the full set."""
    entry = await _setup_battery_data_only(hass, mock_client, enabled=False)
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert any(e.domain == "switch" for e in entities)
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_p_pv") is not None


# ---------------------------------------------------------------------------
# Split grid import/export power sensors (Energy Dashboard "Two sensors")
# ---------------------------------------------------------------------------


def test_grid_split_power_helpers_resolve_both_directions():
    """Each helper is the always-positive magnitude of its own direction, 0 in
    the other, and None before the first poll."""
    from custom_components.givenergy_local.sensor import _grid_export_power, _grid_import_power

    exporting = MagicMock(p_grid_out=1500)
    importing = MagicMock(p_grid_out=-800)
    balanced = MagicMock(p_grid_out=0)
    unpolled = MagicMock(p_grid_out=None)

    assert _grid_export_power(exporting) == 1500
    assert _grid_import_power(exporting) == 0
    assert _grid_import_power(importing) == 800
    assert _grid_export_power(importing) == 0
    # A balanced grid (p_grid_out == 0) reads 0 on both, not unknown — 0 is a
    # real reading and must survive the falsy-vs-None distinction.
    assert _grid_export_power(balanced) == 0
    assert _grid_import_power(balanced) == 0
    assert _grid_export_power(unpolled) is None
    assert _grid_import_power(unpolled) is None


async def test_grid_split_power_sensors_created(hass, setup_integration):
    """Both split power sensors are created; mock p_grid_out=-800 (importing)."""
    imp = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_grid_power_import"))
    exp = hass.states.get(_entity_id(hass, "sensor", "SA1234G123_grid_power_export"))
    assert float(imp.state) == 800
    assert float(exp.state) == 0
    assert imp.attributes["unit_of_measurement"] == "W"
    assert imp.attributes["device_class"] == "power"


async def test_grid_power_hidden_by_default(hass, setup_integration):
    """The signed bidirectional grid_power stays recorded (the bundled flow card
    keys off it) but is hidden by default in favour of the split sensors."""
    registry = er.async_get(hass)
    entry = registry.async_get(_entity_id(hass, "sensor", "SA1234G123_grid_power"))
    assert entry.hidden_by is not None


# ---------------------------------------------------------------------------
# Stale IR bank → unavailable (#152)
# ---------------------------------------------------------------------------


def _register_shape(registers):
    """(reg_type, index) view of a Register tuple, for order-pinned assertions."""
    return [(r.reg_type, r.index) for r in registers]


def test_source_ir_registers_resolves_via_model_lut():
    """Register-backed keys map to their IR registers through the model's public
    registers_of() accessor (givenergy-modbus 2.3.0, #248); computed fields (not
    in the LUT) and HR-backed config resolve to nothing — HR banks legitimately
    age between full refreshes, so they're no signal."""
    from givenergy_modbus.model.inverter import SinglePhaseInverter
    from givenergy_modbus.model.inverter_threephase import ThreePhaseInverter

    from custom_components.givenergy_local.sensor import _source_ir_registers

    assert _register_shape(_source_ir_registers(SinglePhaseInverter, "e_grid_out_day")) == [
        ("IR", 25)
    ]
    assert _register_shape(_source_ir_registers(ThreePhaseInverter, "e_load_today")) == [
        ("IR", 1396),
        ("IR", 1397),
    ]
    assert _source_ir_registers(SinglePhaseInverter, "e_consumption_today") == ()
    assert _source_ir_registers(SinglePhaseInverter, "charge_target_soc") == ()
    # Mock model classes (as used across these tests) resolve to nothing.
    assert _source_ir_registers(MagicMock, "e_grid_out_day") == ()


def test_renamed_direct_register_sensors_declare_their_source_field():
    """Descriptors whose entity key differs from the model field they read must
    carry source_field, or they'd silently fall outside the stale-bank protection
    (Codex review on #158): grid_power* all read p_grid_out, work_time_total
    reads work_time_total_hours, and the consumption sensor's three-phase path
    reads the native e_load_today (#156 follow-up). Genuinely computed/derived
    fields (multi-register sums, per-model aliases like the battery
    charge/discharge canonical names) stay deliberately untracked."""
    from givenergy_modbus.model.inverter import SinglePhaseInverter
    from givenergy_modbus.model.inverter_threephase import ThreePhaseInverter

    from custom_components.givenergy_local.sensor import _source_ir_registers

    expected = {
        "grid_power": "p_grid_out",
        "grid_power_import": "p_grid_out",
        "grid_power_export": "p_grid_out",
        "work_time_total": "work_time_total_hours",
        "e_consumption_today": "e_load_today",
        # 2.10.0 Slice A: keys deliberately differ from the fields the value_fn
        # reads (the e_inverter_out_* suffixes are claimed by the legacy
        # unique_id migration map — see migrations.py). source_field points at
        # e_pv_generation_* instead, the name the register LUT actually knows —
        # e_inverter_out_today/total IS a real (different) field on
        # ThreePhaseInverter, so pointing source_field at it wouldn't raise
        # here, but on SinglePhaseInverter (the AC/AIO models this pair is
        # for) it resolves to no registers and silently disables the
        # stale-bank gate (Codex review on #267).
        "inverter_output_today": "e_pv_generation_today",
        "inverter_output_total": "e_pv_generation_total",
    }
    declared = {d.key: d.source_field for d in INVERTER_SENSORS if d.source_field is not None}
    assert declared == expected
    # Every declared override must resolve to IR registers on at least one
    # model — a typo'd source_field would silently disable the protection it
    # exists to provide.
    for key, source in expected.items():
        assert _source_ir_registers(SinglePhaseInverter, source) or _source_ir_registers(
            ThreePhaseInverter, source
        ), f"{key}: source_field {source!r} resolves to no IR registers on any model"
    # inverter_output_*'s target model IS SinglePhaseInverter (AC/AIO) — the
    # OR-across-models check above isn't enough here, since ThreePhaseInverter
    # coincidentally has its own real e_inverter_out_* fields that would mask
    # a SinglePhaseInverter regression.
    assert _register_shape(_source_ir_registers(SinglePhaseInverter, "e_pv_generation_today")) == [
        ("IR", 44),
    ]
    assert _register_shape(_source_ir_registers(SinglePhaseInverter, "e_pv_generation_total")) == [
        ("IR", 45),
        ("IR", 46),
    ]
    assert _source_ir_registers(SinglePhaseInverter, "e_inverter_out_today") == ()
    assert _source_ir_registers(SinglePhaseInverter, "e_inverter_out_total") == ()
    # The consumption source is per-model by construction: on single-phase the
    # value is the derived field (untracked — e_load_today isn't in that LUT),
    # on three-phase it's the native register the value_fn falls back to.
    assert _source_ir_registers(SinglePhaseInverter, "e_load_today") == ()
    assert _register_shape(_source_ir_registers(ThreePhaseInverter, "e_load_today")) == [
        ("IR", 1396),
        ("IR", 1397),
    ]


def test_sensor_unavailable_when_backing_ir_block_stale(mock_plant):
    """A backing IR bank that stopped committing past the ceiling drops the
    sensor to unavailable; a never-committed bank is no signal (the Pattern B
    shape is 'committed real data, then stopped' — #152). Freshness comes from
    the library's Plant.register_age() (2.3.0, #248)."""
    from datetime import timedelta

    from givenergy_modbus.model.register import IR

    from custom_components.givenergy_local.sensor import GivEnergyInverterSensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyInverterSensor(coordinator, _inverter_desc("e_grid_out_day"))
    # The conftest inverter is a MagicMock with no register LUT, so inject the
    # source registers the resolver would derive from the real model.
    entity._source_ir_registers = (IR(25),)
    mock_plant.register_age = MagicMock()

    # Fresh bank: available.
    mock_plant.register_age.return_value = 35.0
    assert entity.available is True
    # Asked the plant about the right device and register.
    (addr, reg) = mock_plant.register_age.call_args.args
    assert addr == 0x32  # conftest capabilities.inverter_address
    assert (reg.reg_type, reg.index) == ("IR", 25)
    # Bank stopped committing 10 minutes ago (ceiling at 30 s interval = 300 s).
    mock_plant.register_age.return_value = 600.0
    assert entity.available is False
    # Never committed: stays available (its value reads None/unknown anyway).
    mock_plant.register_age.return_value = None
    assert entity.available is True
    # Coordinator-level failure still wins regardless of bank ages.
    mock_plant.register_age.return_value = 35.0
    coordinator.last_update_success = False
    assert entity.available is False


def test_sensor_without_ir_source_keeps_default_availability(mock_plant):
    """Computed / HR-backed / mock-model sensors never consult bank ages."""
    from datetime import timedelta

    from custom_components.givenergy_local.sensor import GivEnergyInverterSensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyInverterSensor(coordinator, _inverter_desc("e_consumption_today"))

    assert entity._source_ir_registers == ()
    # Freshness must not even be consulted.
    mock_plant.register_age = MagicMock()
    assert entity.available is True
    mock_plant.register_age.assert_not_called()


def _battery_desc(key: str):
    return next(d for d in BATTERY_SENSORS if d.key == key)


def test_battery_sensor_unavailable_when_backing_ir_block_stale(mock_plant):
    """A battery's IR bank that stopped committing past the ceiling drops the
    pack's sensors to unavailable — the path that catches the library keeping
    last-good on a sub-bus splice (#176/#152). Freshness via Plant.register_age()."""
    from datetime import timedelta

    from givenergy_modbus.model.register import IR

    from custom_components.givenergy_local.sensor import GivEnergyBatterySensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyBatterySensor(coordinator, _battery_desc("soc"), 0, "parent-device-id")
    # The conftest battery is a MagicMock with no register LUT, so inject the
    # source registers the resolver would derive from the real Battery model.
    entity._source_ir_registers = (IR(64),)
    mock_plant.register_age = MagicMock()

    # Fresh bank: available, and queried against the battery's device address.
    mock_plant.register_age.return_value = 35.0
    assert entity.available is True
    (addr, reg) = mock_plant.register_age.call_args.args
    assert addr == 0x32  # conftest capabilities.lv_battery_addresses[0]
    assert (reg.reg_type, reg.index) == ("IR", 64)
    # Bank stopped committing 10 minutes ago (ceiling at 30 s interval = 300 s).
    mock_plant.register_age.return_value = 600.0
    assert entity.available is False
    # Never committed: stays available (its value reads None/unknown anyway).
    mock_plant.register_age.return_value = None
    assert entity.available is True
    # Coordinator-level failure still wins regardless of bank ages.
    mock_plant.register_age.return_value = 35.0
    coordinator.last_update_success = False
    assert entity.available is False


def test_battery_sensor_without_ir_source_keeps_default_availability(mock_plant):
    """A battery sensor whose key resolves to no IR registers never consults ages."""
    from datetime import timedelta

    from custom_components.givenergy_local.sensor import GivEnergyBatterySensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyBatterySensor(coordinator, _battery_desc("soc"), 0, "parent-device-id")

    assert entity._source_ir_registers == ()  # mock battery model has no LUT
    mock_plant.register_age = MagicMock()
    assert entity.available is True
    mock_plant.register_age.assert_not_called()


def test_battery_sensor_available_when_index_out_of_range(mock_plant):
    """A pack index beyond the known battery addresses keeps default availability
    (bounds guard) rather than indexing past the capabilities list."""
    from datetime import timedelta

    from givenergy_modbus.model.register import IR

    from custom_components.givenergy_local.sensor import GivEnergyBatterySensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyBatterySensor(coordinator, _battery_desc("soc"), 0, "parent-device-id")
    entity._battery_index = 5  # beyond capabilities.lv_battery_addresses ([0x32])
    entity._source_ir_registers = (IR(64),)
    mock_plant.register_age = MagicMock()

    assert entity.available is True
    mock_plant.register_age.assert_not_called()


def test_battery_sensor_unavailable_when_pack_becomes_placeholder(mock_plant):
    """A pack that drops after setup surfaces as an all-None placeholder at its
    index (#213, modbus 2.11.x). The sensor goes unavailable and reads None rather
    than presenting the placeholder's blank values as if live."""
    from datetime import timedelta

    from custom_components.givenergy_local.sensor import GivEnergyBatterySensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyBatterySensor(coordinator, _battery_desc("soc"), 0, "parent-device-id")

    # Pack 0 drops: the library now serves an all-None placeholder at its index.
    placeholder = MagicMock()
    placeholder.is_valid.return_value = False
    mock_plant.batteries = [placeholder]

    assert entity.available is False
    assert entity.native_value is None


async def test_battery_setup_skips_placeholder_pack(hass, mock_client, mock_config_entry):
    """A capabilities-listed-but-unreachable pack (#213, modbus 2.11.x) arrives as an
    all-None placeholder (is_valid()==False, no serial). Setup must skip it rather
    than build a phantom device keyed on a None serial; the real pack is unaffected."""
    placeholder = MagicMock()
    placeholder.is_valid.return_value = False
    placeholder.serial_number = None
    plant = mock_client.plant
    plant.batteries = [*plant.batteries, placeholder]

    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    # Real pack surfaced; no phantom entity created under a None serial.
    assert registry.async_get_entity_id("sensor", DOMAIN, "BT1234A001_soc") is not None
    assert registry.async_get_entity_id("sensor", DOMAIN, "None_soc") is None


def _aio_desc(key: str):
    return next(d for d in AIO_MODULE_CELL_SENSORS if d.key == key)


def test_aio_module_sensor_unavailable_when_backing_ir_block_stale(mock_plant):
    """An AIO module's IR bank that stopped committing past the ceiling drops its
    cell sensors to unavailable, queried against the module's own device address
    (#176/#152). Mirrors the LV-battery gate via AioBatteryModule.REGISTER_GETTER."""
    from datetime import timedelta

    from givenergy_modbus.model.register import IR

    from custom_components.givenergy_local.sensor import GivEnergyAioModuleSensor

    module = _mock_aio_module("HX2414G831", 0x50)
    mock_plant.aio_battery_modules = [module]

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyAioModuleSensor(coordinator, _aio_desc("v_cell_01"), 0, "parent-device-id")
    # The mock module is a MagicMock with no register LUT, so inject the
    # source registers the resolver would derive from the real model.
    entity._source_ir_registers = (IR(60),)
    mock_plant.register_age = MagicMock()

    # Fresh bank: available, and queried against the module's own device address.
    mock_plant.register_age.return_value = 35.0
    assert entity.available is True
    (addr, reg) = mock_plant.register_age.call_args.args
    assert addr == 0x50  # module.module_address, not a positional capabilities lookup
    assert (reg.reg_type, reg.index) == ("IR", 60)
    # Bank stopped committing past the ceiling: unavailable.
    mock_plant.register_age.return_value = 600.0
    assert entity.available is False
    # Never committed: stays available.
    mock_plant.register_age.return_value = None
    assert entity.available is True
    # Module absent from the poll: unavailable regardless, and freshness isn't
    # even consulted (the presence gate short-circuits).
    mock_plant.aio_battery_modules = []
    mock_plant.register_age.reset_mock()
    mock_plant.register_age.return_value = 35.0
    assert entity.available is False
    mock_plant.register_age.assert_not_called()


def test_aio_module_sensor_without_ir_source_keeps_default_availability(mock_plant):
    """An AIO sensor whose key resolves to no IR registers never consults ages."""
    from datetime import timedelta

    from custom_components.givenergy_local.sensor import GivEnergyAioModuleSensor

    module = _mock_aio_module("HX2414G831", 0x50)
    mock_plant.aio_battery_modules = [module]

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    entity = GivEnergyAioModuleSensor(coordinator, _aio_desc("v_cell_01"), 0, "parent-device-id")

    assert entity._source_ir_registers == ()  # mock module model has no LUT
    mock_plant.register_age = MagicMock()
    assert entity.available is True
    mock_plant.register_age.assert_not_called()


# --- #142: monotonic clamp must not accept transient dips as counter resets ---


def _monotonic_entity(mock_plant):
    from datetime import timedelta

    from custom_components.givenergy_local.sensor import GivEnergyInverterSensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    return GivEnergyInverterSensor(coordinator, _inverter_desc("e_consumption_today"))


def _read(entity, mock_plant, value):
    mock_plant.inverter.e_consumption_today = value
    return entity.native_value


def test_monotonic_clamp_holds_through_transient_dip(mock_plant, freezer):
    """A transient register-skew dip — any size, any sign — must be held at the
    previous max, not adopted as a 'reset' (#142: a one-poll zeroed PV read sank
    the derived value to -2.2 / 1.4 and the recorder double-counted the
    recovery as ~20 kWh of new consumption)."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    # The #142 excursion: negative dip held, never exposed.
    assert _read(entity, mock_plant, -2.2) == 14.3
    # A sag to a still-large value is no more plausible a reset.
    assert _read(entity, mock_plant, 12.1) == 14.3
    # Recovery is a plain increase — no fake reset, no double-count.
    assert _read(entity, mock_plant, 14.5) == 14.5


def test_monotonic_never_exposes_negative_baseline(mock_plant, freezer):
    """A negative first/new-day reading floors the baseline at zero."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, -2.2) == 0.0
    assert _read(entity, mock_plant, 0.4) == 0.4

    # Negative skew spanning the day boundary: the new-day baseline is floored.
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, -1.0) == 0.0


def _lifetime_entity(mock_plant):
    from datetime import timedelta

    from custom_components.givenergy_local.sensor import GivEnergyInverterSensor

    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    coordinator.data = mock_plant
    return GivEnergyInverterSensor(coordinator, _inverter_desc("e_self_consumption_total"))


def _read_lifetime(entity, mock_plant, value):
    mock_plant.inverter.e_self_consumption_total = value
    return entity.native_value


def test_lifetime_monotonic_holds_dip_and_never_resets_at_midnight(mock_plant, freezer):
    """The lifetime self-consumption clamp is a pure high-water mark: it holds
    through a battery-to-grid dip AND, unlike the daily clamp, never re-baselines at
    the day boundary — a midnight dip must not surface as a fake meter reset in HA
    statistics (#223, Codex review on #227)."""
    freezer.move_to("2026-06-12 23:55:00+00:00")
    entity = _lifetime_entity(mock_plant)

    assert _read_lifetime(entity, mock_plant, 4207.8) == 4207.8
    # Battery exports to grid: the lifetime difference dips — held, not exposed.
    assert _read_lifetime(entity, mock_plant, 4205.3) == 4207.8
    # Cross midnight with the dip still present: the daily clamp would re-baseline
    # to 4205.3 here; the lifetime clamp holds the high-water mark instead.
    freezer.tick(10 * 60)  # 2026-06-13 00:05
    assert _read_lifetime(entity, mock_plant, 4205.3) == 4207.8
    # Genuine growth resumes and is exposed as a plain increase.
    assert _read_lifetime(entity, mock_plant, 4210.0) == 4210.0


def test_monotonic_zero_baseline_small_dip(mock_plant, freezer):
    """Falsy-zero regression: with a 0.0 baseline, a sub-threshold dip used to
    slip through `self._monotonic_max or value` and expose a negative."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 0.0) == 0.0
    assert _read(entity, mock_plant, -0.3) == 0.0
    assert _read(entity, mock_plant, 0.2) == 0.2


def test_monotonic_midnight_reset_passes(mock_plant, freezer):
    """The genuine midnight reset still passes through as a real decrease."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 21.4) == 21.4
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, 0.1) == 0.1


def test_monotonic_reset_accepted_after_poll_gap(mock_plant, freezer):
    """The post-reset plausibility ceiling scales with time since the previous
    reading: after a polling outage spanning the counter reset, or on a long
    scan interval under heavy load, the first reading has legitimately
    accumulated more than the 0.5 kWh floor and must still be accepted."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    # HA's date flips; the lagging counter still reads yesterday's total.
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, 14.3) == 14.3
    # Two hours of failed polls; the counter reset during the gap and has
    # since accumulated 1.8 kWh — far over the floor, well under 15 kW × 2 h.
    freezer.tick(2 * 3600)
    assert _read(entity, mock_plant, 1.8) == 1.8
    assert _read(entity, mock_plant, 2.0) == 2.0


def test_monotonic_reset_accepted_on_long_scan_interval(mock_plant, freezer):
    """A 5-minute scan interval at high load: the first post-reset reading can
    exceed the 0.5 kWh floor (e.g. 0.9 kWh at ~11 kW); the elapsed-scaled
    ceiling (15 kW × 300 s = 1.25 kWh) accepts it."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(300)
    assert _read(entity, mock_plant, 0.9) == 0.9


def test_monotonic_daytime_gap_does_not_widen_acceptance(mock_plant, freezer):
    """An ordinary daytime polling gap must not widen the reset band: no reset
    is owed (the day's reset was already observed), so a still-large sag on
    the first post-gap poll stays clamped (review on #163)."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    # Two-hour outage, then a skew sag to a still-large value: without the
    # reset-pending gate, the elapsed-scaled ceiling (30 kWh) would accept
    # 12.1 as a "reset" and double-count the recovery.
    freezer.tick(2 * 3600)
    assert _read(entity, mock_plant, 12.1) == 14.3
    assert _read(entity, mock_plant, 14.4) == 14.4


def test_monotonic_pending_reset_consumed_by_acceptance(mock_plant, freezer):
    """Once the owed reset has been accepted, later same-day gaps revert to
    the tight floor — a subsequent dip is skew, not another reset."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(2 * 3600)
    assert _read(entity, mock_plant, 1.8) == 1.8  # owed reset accepted
    assert _read(entity, mock_plant, 2.0) == 2.0
    # Another gap the same day: the band is back at the floor.
    freezer.tick(3600)
    assert _read(entity, mock_plant, 0.9) == 2.0


def test_monotonic_pending_survives_negative_boundary_reading(mock_plant, freezer):
    """A transient negative reading exactly at the date flip must not decide
    the owed-reset question: the carry-over reappears on the next poll, and
    the genuine reset after a later gap must still be admitted (review on
    #163)."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    # The boundary poll itself is register skew gone negative.
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, -1.0) == 0.0
    # Next poll: yesterday's still-unreset total reappears — reset still owed.
    assert _read(entity, mock_plant, 14.3) == 14.3
    # The owed reset lands after a two-hour gap, above the fixed floor.
    freezer.tick(2 * 3600)
    assert _read(entity, mock_plant, 1.8) == 1.8


def test_monotonic_deferred_decision_skips_ambiguous_sag(mock_plant, freezer):
    """While the owed-reset question is deferred past a skewed boundary
    reading, an ambiguous still-large sag (neither carry-over nor a plausible
    reset) must not settle it — nor be exposed. A later plausible poll makes
    the call (review on #163)."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, -1.0) == 0.0  # boundary skew: undecided
    assert _read(entity, mock_plant, 12.1) == 0.0  # ambiguous sag: held, still undecided
    assert _read(entity, mock_plant, 14.3) == 14.3  # carry-over: reset owed
    freezer.tick(2 * 3600)
    assert _read(entity, mock_plant, 1.8) == 1.8  # owed reset admitted


def test_monotonic_deferred_decision_settles_on_plausible_reset(mock_plant, freezer):
    """The other arm of the deferred call: after boundary skew, a reading in
    the (elapsed-scaled) reset band means the reset happened during the skew
    window — decided as seen, counting resumes."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, -1.0) == 0.0
    assert _read(entity, mock_plant, 0.2) == 0.2  # plausible post-reset: decided
    # The band is now back at the floor: a later still-large sag stays held.
    freezer.tick(2 * 3600)
    assert _read(entity, mock_plant, 5.0) == 5.0  # normal accumulation
    assert _read(entity, mock_plant, 3.0) == 5.0  # still-large sag clamped


def test_monotonic_negative_still_rejected_after_poll_gap(mock_plant, freezer):
    """A widened ceiling never admits a negative excursion."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(3600)
    assert _read(entity, mock_plant, -2.2) == 14.3


def test_monotonic_clock_lag_reset_after_date_flip(mock_plant, freezer):
    """An inverter clock lagging HA's midnight: the pre-reset value carries over
    as the new-day baseline, and the real reset lands a poll later via the
    magnitude branch — gated on a plausible post-reset value."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 21.4) == 21.4
    # HA's date flips first; the counter hasn't reset yet.
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, 21.4) == 21.4
    # The actual reset arrives on the next poll.
    assert _read(entity, mock_plant, 0.05) == 0.05
    # Counting resumes from the new baseline.
    assert _read(entity, mock_plant, 0.3) == 0.3


def test_monotonic_deferred_reset_admitted_after_gap(mock_plant, freezer):
    """The deferred owed-reset call honours the elapsed-scaled band too: after a
    skewed (negative) boundary reading defers the decision, a reset that lands a
    couple of hours later — above the 0.5 kWh floor but within 15 kW x elapsed —
    is admitted rather than held as an ambiguous sag."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, -1.0) == 0.0  # boundary skew: decision deferred
    # Two hours later the reset surfaces at 1.8 kWh — over the floor, so only the
    # elapsed-scaled ceiling (15 kW x 2 h = 30 kWh) lets it through.
    freezer.tick(2 * 3600)
    assert _read(entity, mock_plant, 1.8) == 1.8


def test_monotonic_deferred_branch_tolerates_missing_last_read(mock_plant, freezer):
    """Defensive: the deferred branch falls back to the 0.5 kWh floor when there
    is no prior-read timestamp to scale against (``_monotonic_last_read`` unset),
    rather than dividing against None."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 14.3) == 14.3
    freezer.tick(24 * 3600)
    assert _read(entity, mock_plant, -1.0) == 0.0  # boundary skew defers the call
    # Force the no-timestamp edge, then a plausible (sub-floor) post-reset value
    # still settles the deferred call against the bare floor.
    entity._monotonic_last_read = None
    assert _read(entity, mock_plant, 0.2) == 0.2


def test_monotonic_max_none_invariant_guard(mock_plant, freezer):
    """Defensive: if the running max is ever absent while the date is current
    (an invariant the branches below rely on), a read floors it at max(value, 0)
    instead of raising."""
    freezer.move_to("2026-06-12 12:00:00+00:00")
    entity = _monotonic_entity(mock_plant)

    assert _read(entity, mock_plant, 10.0) == 10.0
    # Break the invariant: same day, decision already settled, but no running max.
    entity._monotonic_max = None
    assert _read(entity, mock_plant, 5.2) == 5.2
    assert entity._monotonic_max == 5.2


async def test_monotonic_restore_floors_negative(hass, mock_plant):
    """A persisted negative state (recorded by pre-fix versions) must not
    re-seed a negative baseline after restart."""
    from unittest.mock import AsyncMock

    from homeassistant.core import State

    entity = _monotonic_entity(mock_plant)
    entity.hass = hass
    entity.entity_id = "sensor.test_house_consumption_today"
    entity.async_get_last_state = AsyncMock(return_value=State(entity.entity_id, "-2.2"))
    await entity.async_added_to_hass()

    assert entity._monotonic_max == 0.0
    assert _read(entity, mock_plant, -0.3) == 0.0


async def test_monotonic_restore_seeds_same_day_max(hass, mock_plant):
    """A same-day persisted value seeds the intra-day max, so a transient dip
    on the first post-restart poll is held rather than adopted."""
    from unittest.mock import AsyncMock

    from homeassistant.core import State

    entity = _monotonic_entity(mock_plant)
    entity.hass = hass
    entity.entity_id = "sensor.test_house_consumption_today"
    entity.async_get_last_state = AsyncMock(return_value=State(entity.entity_id, "13.7"))
    await entity.async_added_to_hass()

    assert entity._monotonic_max == 13.7
    # A >threshold drop to a still-large value is rejected by the reset gate.
    assert _read(entity, mock_plant, 12.1) == 13.7
    assert _read(entity, mock_plant, 13.8) == 13.8


async def test_monotonic_restore_prior_day_carry_over_allows_late_reset(hass, mock_plant, freezer):
    """A restart spanning midnight: the persisted state is from yesterday, and
    the first reading of the new day still matches it (inverter clock lag).
    The owed reset arriving on a later poll must be admitted."""
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from homeassistant.core import State
    from homeassistant.util import dt as dt_util

    freezer.move_to("2026-06-13 00:02:00+00:00")
    yesterday = dt_util.utcnow() - timedelta(days=1)
    entity = _monotonic_entity(mock_plant)
    entity.hass = hass
    entity.entity_id = "sensor.test_house_consumption_today"
    entity.async_get_last_state = AsyncMock(
        return_value=State(entity.entity_id, "14.3", last_updated=yesterday)
    )
    await entity.async_added_to_hass()
    assert entity._monotonic_max is None  # prior-day state is not a baseline

    # First reading still carries yesterday's total — reset owed.
    assert _read(entity, mock_plant, 14.3) == 14.3
    # The real reset lands two polls later, after some accumulation.
    freezer.tick(120)
    assert _read(entity, mock_plant, 0.3) == 0.3


async def test_monotonic_restore_skips_unusable_states(hass, mock_plant):
    """Non-numeric or prior-day persisted states must not seed the baseline."""
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from homeassistant.core import State
    from homeassistant.util import dt as dt_util

    entity = _monotonic_entity(mock_plant)
    entity.hass = hass
    entity.entity_id = "sensor.test_house_consumption_today"
    entity.async_get_last_state = AsyncMock(return_value=State(entity.entity_id, "unavailable"))
    await entity.async_added_to_hass()
    assert entity._monotonic_max is None

    yesterday = dt_util.utcnow() - timedelta(days=1)
    entity = _monotonic_entity(mock_plant)
    entity.hass = hass
    entity.entity_id = "sensor.test_house_consumption_today"
    entity.async_get_last_state = AsyncMock(
        return_value=State(entity.entity_id, "13.7", last_updated=yesterday)
    )
    await entity.async_added_to_hass()
    assert entity._monotonic_max is None


# ---------------------------------------------------------------------------
# HV per-module (BMU) sensors + per-cell exposure option (#179)
# ---------------------------------------------------------------------------


async def _setup_hv_with_modules(
    hass,
    mock_client,
    *,
    expose_per_cell: bool | None = None,
    serials: tuple[str, ...] = ("HV2301A001", "HV2301A002"),
):
    """Set up an HV plant with one stack carrying `serials` modules. When
    `expose_per_cell` is None the entry has no option key (legacy default)."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    bmus = [_mock_bmu(serial=s, bmu_index=i) for i, s in enumerate(serials)]
    _setup_hv_plant(mock_client, [_mock_hv_stack(0x70, _mock_bcu(), bmus=bmus)])
    options = {} if expose_per_cell is None else {CONF_EXPOSE_PER_CELL: expose_per_cell}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.1.100", "port": 8899, "scan_interval": 30},
        options=options,
        unique_id="SA1234G123",
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _sensor_uids(hass, entry, prefix: str = "") -> set[str]:
    registry = er.async_get(hass)
    return {
        e.unique_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.domain == "sensor" and (not prefix or e.unique_id.startswith(prefix))
    }


async def test_hv_modules_create_device_per_module_nested_under_stack(hass, mock_client):
    """Each BMU is its own device, parented to its HV-stack device, carrying the
    roll-up sensors."""
    entry = await _setup_hv_with_modules(hass, mock_client, expose_per_cell=False)
    dev_registry = dr.async_get(hass)
    module_dev = next(
        (d for d in dev_registry.devices if (DOMAIN, "HV2301A001") in d.identifiers), None
    )
    stack_dev = next(
        (d for d in dev_registry.devices if (DOMAIN, "SA1234G123_hvstack_0x70") in d.identifiers),
        None,
    )
    assert module_dev is not None and stack_dev is not None
    assert module_dev.via_device_id == stack_dev.id
    rollups = _sensor_uids(hass, entry, "HV2301A")
    assert "HV2301A001_cell_voltage_min" in rollups
    assert "HV2301A001_cell_voltage_delta" in rollups
    assert len(rollups) == 2 * len(HV_MODULE_SENSORS)


async def test_hv_device_chain_survives_upgrade_and_reload(hass, mock_client):
    """An existing install already has inverter -> HV stack -> module devices, linked
    by the identifier-based via_device that earlier versions used. Parent-first
    registration by id must reuse those devices, keep their registry ids and both
    links, and create no duplicates, across setup and a reload."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    bmus = [_mock_bmu(serial="HV2301A001", bmu_index=0)]
    _setup_hv_plant(mock_client, [_mock_hv_stack(0x70, _mock_bcu(), bmus=bmus)])
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.1.100", "port": 8899, "scan_interval": 30},
        options={CONF_EXPOSE_PER_CELL: False},
        unique_id="SA1234G123",
    )
    entry.add_to_hass(hass)
    dev_registry = dr.async_get(hass)
    inverter = dev_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "SA1234G123")},
        name="GivEnergy Hybrid SA1234G123",
    )
    stack = dev_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "SA1234G123_hvstack_0x70")},
        via_device_id=inverter.id,
    )
    module = dev_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "HV2301A001")},
        via_device_id=stack.id,
    )
    before = {d.id for d in dev_registry.devices}

    def check() -> None:
        devices = {next(iter(d.identifiers))[1]: d for d in dev_registry.devices}
        assert devices["SA1234G123"].id == inverter.id
        assert devices["SA1234G123_hvstack_0x70"].id == stack.id
        assert devices["HV2301A001"].id == module.id
        assert devices["SA1234G123_hvstack_0x70"].via_device_id == inverter.id
        assert devices["HV2301A001"].via_device_id == stack.id
        # No duplicate of any device: each identifier maps to exactly one device,
        # and every seeded device is still present.
        assert len(devices) == len(dev_registry.devices)
        assert before <= {d.id for d in dev_registry.devices}
        # A live module sensor is attached to the seeded module device.
        sensor = er.async_get(hass).async_get(
            _entity_id(hass, "sensor", "HV2301A001_cell_voltage_min")
        )
        assert sensor is not None and sensor.device_id == module.id

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    check()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    check()


async def test_hv_module_rollup_values(hass, mock_client):
    """min/max/delta voltage + min temp are reduced from the module's own cells."""
    await _setup_hv_with_modules(hass, mock_client, expose_per_cell=False, serials=("HV2301A001",))
    vmin = hass.states.get(_entity_id(hass, "sensor", "HV2301A001_cell_voltage_min"))
    vmax = hass.states.get(_entity_id(hass, "sensor", "HV2301A001_cell_voltage_max"))
    vdelta = hass.states.get(_entity_id(hass, "sensor", "HV2301A001_cell_voltage_delta"))
    tmin = hass.states.get(_entity_id(hass, "sensor", "HV2301A001_cell_temperature_min"))
    assert float(vmin.state) == 3.301
    assert float(vmax.state) == 3.324
    assert round(float(vdelta.state), 3) == 0.023
    assert float(tmin.state) == 35.1


async def test_hv_module_per_cell_present_when_enabled(hass, mock_client):
    entry = await _setup_hv_with_modules(
        hass, mock_client, expose_per_cell=True, serials=("HV2301A001",)
    )
    ids = _sensor_uids(hass, entry, "HV2301A")
    assert "HV2301A001_v_cell_01" in ids
    assert "HV2301A001_t_cell_24" in ids
    assert len(ids) == len(HV_MODULE_SENSORS) + len(HV_MODULE_CELL_SENSORS)


async def test_hv_module_per_cell_absent_when_disabled(hass, mock_client):
    entry = await _setup_hv_with_modules(
        hass, mock_client, expose_per_cell=False, serials=("HV2301A001",)
    )
    ids = _sensor_uids(hass, entry, "HV2301A")
    assert not any("_v_cell_" in u or "_t_cell_" in u for u in ids)
    assert "HV2301A001_cell_voltage_min" in ids  # roll-ups stay


def test_hv_module_cell_descriptions_cover_expected_cells():
    keys = [d.key for d in HV_MODULE_CELL_SENSORS]
    assert len(keys) == len(set(keys))
    assert {k for k in keys if k.startswith("v_cell_")} == {f"v_cell_{i:02d}" for i in range(1, 25)}
    assert {k for k in keys if k.startswith("t_cell_")} == {f"t_cell_{i:02d}" for i in range(1, 25)}


async def _setup_lv_with_option(hass, expose_per_cell: bool | None):
    """Set up the default (LV) plant with an explicit / absent per-cell option."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    options = {} if expose_per_cell is None else {CONF_EXPOSE_PER_CELL: expose_per_cell}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.1.100", "port": 8899, "scan_interval": 30},
        options=options,
        unique_id="SA1234G123",
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_lv_per_cell_absent_when_disabled(hass, mock_client):
    """The global option suppresses the LV pack's individual cells but keeps the
    aggregates (the per-cell split is not a regression for the rest)."""
    entry = await _setup_lv_with_option(hass, expose_per_cell=False)
    uids = _sensor_uids(hass, entry)
    assert not any("_v_cell_" in u or "_t_cells_" in u for u in uids)
    assert any(u.endswith("_v_cells_sum") for u in uids)


async def test_lv_per_cell_present_when_option_absent(hass, mock_client):
    """A legacy entry with no option key keeps its per-cell entities (default on)."""
    entry = await _setup_lv_with_option(hass, expose_per_cell=None)
    uids = _sensor_uids(hass, entry)
    assert any("_v_cell_" in u for u in uids)


# ---------------------------------------------------------------------------
# Gateway plant sensors (#194)
# ---------------------------------------------------------------------------


def _mock_gateway() -> MagicMock:
    """A GatewayV1 stand-in populated with AberDino's real daylight values (#95)."""
    gateway = MagicMock()
    values = {
        "software_version": "GAAA0014",
        "p_load": 1127,
        "p_pv": 2229,
        "p_ac1": 917,
        "p_liberty": 185,
        "p_aio_total": 155,
        "e_load_today": 8.1,
        "e_pv_today": 3.8,
        "e_grid_import_today": 28.0,
        "e_grid_export_today": 1.2,
        "e_battery_charge_today": 19.2,
        "e_battery_discharge_today": 2.0,
        "v_grid": 244.1,
        "v_load": 244.9,
        "v_grid_relay": 243.5,
        "v_inverter_relay": 243.9,
        "i_grid": 4.3,
        "i_load": 5.5,
        "i_pv": 9.0,
        "parallel_aio_num": 2,
        "parallel_aio_online_num": 2,
        "aio_state": "Static",
        "work_mode": 2,
        "gateway_fault_codes": [],
        "aio1_serial_number": "CH1111G111",
        # None mirrors the live 2.9.6 decode: the GatewayV2 serial layout reads
        # aio2_serial_number as None on real GAAA0014 hardware — the per-AIO gate
        # must NOT depend on serials (Codex catch on #258; parallel_aio_num rules).
        "aio2_serial_number": None,
        "aio3_serial_number": "",  # unpopulated third slot
        "aio1_soc": 94,
        "aio2_soc": 96,
        "aio3_soc": 0,
        "p_aio1_inverter": 76,
        "p_aio2_inverter": 79,
        "p_aio3_inverter": 0,
        "e_aio1_charge_today": 9.9,
        "e_aio1_discharge_today": 1.4,
        "e_aio2_charge_today": 9.3,
        "e_aio2_discharge_today": 0.6,
        "e_aio3_charge_today": 0.0,
        "e_aio3_discharge_today": 0.0,
        # Lifetime totals: V1-word-order sane values (modbus 2.9.7, #360).
        "e_grid_import_total": 12710.8,
        "e_grid_export_total": 2192.7,
        "e_pv_total": 5087.0,
        "e_load_total": 12006.4,
        "e_battery_charge_total": 8855.9,
        "e_battery_discharge_total": 8998.8,
        "e_aio1_charge_total": 4501.2,
        "e_aio1_discharge_total": 4602.3,
        "e_aio2_charge_total": 4354.7,
        "e_aio2_discharge_total": 4396.5,
        "e_aio3_charge_total": 0.0,
        "e_aio3_discharge_total": 0.0,
        # AC-side site set — distinct semantics from e_battery_* (DC side);
        # includes EV-charger energy on AberDino's unit.
        "e_aio_charge_today": 23.9,
        "e_aio_discharge_today": 1.5,
        "e_aio_charge_total": 9107.4,
        "e_aio_discharge_total": 7801.2,
    }
    for name, value in values.items():
        setattr(gateway, name, value)
    return gateway


def _setup_gateway_plant(mock_client) -> None:
    """Reshape the mock plant into a Gen 1 Gateway (no LV packs, two meters)."""
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    mock_client.plant.gateway = _mock_gateway()
    mock_client.plant.batteries = []
    # The spurious inverter decode still reads a real HR(0), so its model is
    # GATEWAY on real hardware — the coordinator/datetime entities name the
    # device from it and must agree with the gateway sensors' naming.
    mock_client.plant.inverter.model = Model.GATEWAY
    mock_client.plant.capabilities = PlantCapabilities(
        device_type=Model.GATEWAY,
        inverter_address=0x11,
        meter_addresses=[0x01, 0x02],
        lv_battery_addresses=[],
        bcu_stacks=[],
    )


@pytest.fixture
async def gateway_setup(hass, mock_client, mock_config_entry):
    """Set up the integration against a Gateway plant."""
    _setup_gateway_plant(mock_client)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    return mock_config_entry


async def test_gateway_creates_whole_house_and_per_aio_sensors(hass, gateway_setup):
    """A Gateway entry surfaces whole-house + per-AIO telemetry from plant.gateway,
    on a device named as a Gateway with the gateway's own firmware version."""
    registry = er.async_get(hass)
    expectations = {
        "p_load": "1127",
        "p_pv": "2229",
        # Raw register values pass through (sign is the library's concern —
        # corrected upstream in modbus 2.10.1, #95).
        "p_aio_total": "155",
        "p_liberty": "185",
        # p_ac1 = grid connection point, signed positive-export; split pair
        # mirrors the #151 inverter pattern.
        "p_ac1": "917",
        "p_ac1_import": "0",
        "p_ac1_export": "917",
        "e_load_today": "8.1",
        "e_grid_import_today": "28.0",
        "e_battery_charge_today": "19.2",
        "v_grid": "244.1",
        "aio1_soc": "94",
        "aio2_soc": "96",
        "e_aio1_charge_today": "9.9",
        "e_grid_import_total": "12710.8",
        "e_battery_charge_total": "8855.9",
        "e_aio1_charge_total": "4501.2",
        "e_aio_charge_today": "23.9",
        "e_aio_charge_total": "9107.4",
        "p_aio2_inverter": "79",
        "parallel_aio_online_num": "2",
        "aio_state": "Static",
        "gateway_fault_codes": "None",
    }
    for key, expected in expectations.items():
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}")
        assert entity_id is not None, key
        assert hass.states.get(entity_id).state == expected, key

    dev_registry = dr.async_get(hass)
    device = next(
        (d for d in dev_registry.devices if (DOMAIN, "SA1234G123") in d.identifiers), None
    )
    assert device is not None
    assert device.name == "GivEnergy Gateway SA1234G123"
    assert device.sw_version == "GAAA0014"


async def test_gateway_suppresses_inverter_sensors_and_controls(hass, gateway_setup):
    """The spurious all-zeros inverter decode must surface NOTHING on a Gateway:
    no standard inverter sensors, no controls, no Restart button (#194)."""
    registry = er.async_get(hass)
    for key in ("battery_soc", "e_pv_day", "p_load_demand"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None, key
    control_rows = [
        e
        for e in er.async_entries_for_config_entry(registry, gateway_setup.entry_id)
        if e.domain in ("number", "select", "switch", "time")
    ]
    assert control_rows == []
    buttons = [
        e
        for e in er.async_entries_for_config_entry(registry, gateway_setup.entry_id)
        if e.domain == "button"
    ]
    # Re-detect stays (safe read-side reload); Restart is gated off Gateway.
    assert len(buttons) == 1
    assert "redetect" in buttons[0].unique_id


@pytest.mark.parametrize(("arm_fw", "expected"), [(14, True), (13, False)])
async def test_gateway_rate_pair_only_on_gaaa0014(
    hass, mock_client, mock_config_entry, arm_fw, expected
):
    """The charge/discharge rate pair (HR313/314) is the Gateway's only control, created
    where the library admits the write: GAAA0014 (givenergy-modbus 2.18.0)."""
    from givenergy_modbus.model.inverter import Model

    from tests.conftest import plant_capabilities

    _setup_gateway_plant(mock_client)
    caps = plant_capabilities(Model.GATEWAY, arm_fw)
    mock_client.plant.capabilities = caps.model_copy(
        update={"inverter_address": 0x11, "lv_battery_addresses": []}
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    controls = sorted(
        e.unique_id
        for e in er.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
        if e.domain in ("number", "select", "switch", "time")
    )
    pair = ["SA1234G123_battery_charge_limit_ac", "SA1234G123_battery_discharge_limit_ac"]
    assert controls == (pair if expected else [])
    if expected:
        entity_id = registry.async_get_entity_id("number", DOMAIN, pair[0])
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 60}, blocking=True
        )
        (request,) = mock_client.one_shot_command.call_args[0][0]
        assert (request.register, request.value) == (313, 60)


@pytest.mark.parametrize(("arm_fw", "kept"), [(14, True), (13, False), (None, False)])
def test_gateway_reconcile_spares_writable_rate_pair(arm_fw, kept):
    """The Gateway reconciler retires inverter controls, but must not retire the rate
    pair where it's writable, or every reload would delete and recreate those rows."""
    from givenergy_modbus.model.inverter import Model

    from custom_components.givenergy_local.migrations import _retired_on_gateway_unique_ids
    from tests.conftest import plant_capabilities

    retired = _retired_on_gateway_unique_ids("GW1", plant_capabilities(Model.GATEWAY, arm_fw))
    for key in ("battery_charge_limit_ac", "battery_discharge_limit_ac"):
        assert (f"GW1_{key}" not in retired) is kept, key
    assert "GW1_enable_charge" in retired  # other inverter controls still retire


async def test_gateway_unpopulated_aio_slot_gated(hass, gateway_setup):
    """The register map always carries three AIO slots; with parallel_aio_num=2
    the third slot must not surface phantom sensors (gate = AIO count, not the
    unreliable per-slot serial decode)."""
    registry = er.async_get(hass)
    for key in (
        "aio3_soc",
        "p_aio3_inverter",
        "e_aio3_charge_today",
        "e_aio3_discharge_today",
        "e_aio3_charge_total",
        "e_aio3_discharge_total",
    ):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None, key


async def test_gateway_upgrade_reconciles_stale_inverter_rows(hass, mock_client, mock_config_entry):
    """A Gateway entry created on v1.3.38 (pre-GATEWAY_SENSORS) carries the full
    inverter sensor/control set as 0/Unknown rows; setup removes them (#194)."""
    from custom_components.givenergy_local.number import NUMBER_DESCRIPTIONS

    _setup_gateway_plant(mock_client)
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_battery_soc", config_entry=mock_config_entry
    )
    number_key = NUMBER_DESCRIPTIONS[0].key
    registry.async_get_or_create(
        "number", DOMAIN, f"SA1234G123_{number_key}", config_entry=mock_config_entry
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_battery_soc") is None
    assert registry.async_get_entity_id("number", DOMAIN, f"SA1234G123_{number_key}") is None
    # The gateway sensors took over the device.
    assert registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_p_load") is not None


async def test_gateway_reconciler_spares_shared_key_rows(hass, mock_client, mock_config_entry):
    """Five keys are shared between INVERTER_SENSORS and GATEWAY_SENSORS (p_pv,
    the pv/load/battery lifetime totals). The gateway reconciler must NOT retire
    them — doing so deleted the live gateway rows on every reload (latent in
    v1.3.39/40)."""
    _setup_gateway_plant(mock_client)
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    # Simulate the row already existing from a previous boot of the gateway entry.
    registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_p_pv", config_entry=mock_config_entry
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    entity_id = registry.async_get_entity_id("sensor", DOMAIN, "SA1234G123_p_pv")
    assert entity_id is not None  # survived the reconciler
    assert hass.states.get(entity_id).state == "2229"  # and serves the gateway value


async def test_non_gateway_plant_has_no_gateway_sensors(hass, setup_integration):
    """The default (hybrid) fixture must not create any gateway sensors."""
    registry = er.async_get(hass)
    for key in ("aio1_soc", "p_load", "e_load_today", "gateway_fault_codes"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None, key


# ---------------------------------------------------------------------------
# Model.AC / ALL_IN_ONE PV-generation routing (modbus 2.10.0 Slice A)
# ---------------------------------------------------------------------------


def _setup_ac_plant(mock_client, model=None):
    """Reshape the mock into an AC-coupled plant with 2.10.0 field routing:
    e_pv_generation_* honestly None, values in e_inverter_out_*."""
    from givenergy_modbus.model.inverter import Model
    from givenergy_modbus.model.plant import PlantCapabilities

    inv = mock_client.plant.inverter
    inv.e_pv_generation_today = None
    inv.e_pv_generation_total = None
    inv.e_inverter_out_today = 6.2
    inv.e_inverter_out_total = 4321.0
    # The library None-propagates every PV-derived field on AC/AIO (deliberate:
    # the corrected formula failed modbus's evidence gate) — mirror it, or the
    # platform would faithfully re-create the rows the migration removes.
    inv.e_self_consumption_today = None
    inv.e_self_consumption_total = None
    inv.e_pv_direct_today = None
    inv.e_consumption_today = None
    mock_client.plant.capabilities = PlantCapabilities(
        device_type=model or Model.AC,
        inverter_address=0x32,
        meter_addresses=[],
        lv_battery_addresses=[0x32],
        bcu_stacks=[],
    )


async def test_ac_plant_routes_pv_generation_to_inverter_output(
    hass, mock_client, mock_config_entry
):
    """On Model.AC the Inverter Output pair carries the IR44/45-46 values and
    the PV Generation pair is not created (fields honestly None)."""
    _setup_ac_plant(mock_client)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    expectations = (("inverter_output_today", "6.2"), ("inverter_output_total", "4321.0"))
    for key, expected in expectations:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}")
        assert entity_id is not None, key
        assert hass.states.get(entity_id).state == expected, key
    for key in ("e_pv_generation_today", "e_pv_generation_total"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}") is None, key


async def test_ac_upgrade_migrates_pv_generation_rows_in_place(
    hass, mock_client, mock_config_entry
):
    """An upgraded AC entry's PV Generation rows are RENAMED to the Inverter
    Output unique_ids (same registry row — history rides), then adopted by the
    new sensors; the derived rows that lost their inputs are removed."""
    _setup_ac_plant(mock_client)
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old_today = registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_e_pv_generation_today", config_entry=mock_config_entry
    )
    row_id_before = old_today.id
    registry.async_get_or_create(
        "sensor", DOMAIN, "SA1234G123_e_pv_generation_total", config_entry=mock_config_entry
    )
    for stale in ("e_self_consumption_today", "e_pv_direct_today", "e_consumption_today"):
        registry.async_get_or_create(
            "sensor", DOMAIN, f"SA1234G123_{stale}", config_entry=mock_config_entry
        )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Renamed in place: old unique_ids gone, new ones present on the SAME row.
    old_uid = "SA1234G123_e_pv_generation_today"
    assert registry.async_get_entity_id("sensor", DOMAIN, old_uid) is None
    new_entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, "SA1234G123_inverter_output_today"
    )
    assert new_entity_id is not None
    assert registry.async_get(new_entity_id).id == row_id_before
    assert hass.states.get(new_entity_id).state == "6.2"
    total_uid = "SA1234G123_inverter_output_total"
    assert registry.async_get_entity_id("sensor", DOMAIN, total_uid) is not None
    # Derived rows (inputs lost by upstream None-propagation) removed.
    for stale in ("e_self_consumption_today", "e_pv_direct_today", "e_consumption_today"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{stale}") is None, stale


async def test_hybrid_keeps_pv_generation_and_no_inverter_output(hass, setup_integration):
    """The default hybrid fixture keeps its PV Generation pair (genuine PV) and
    never grows the Inverter Output pair (fields None off AC/AIO)."""
    registry = er.async_get(hass)

    def uid(key):
        return registry.async_get_entity_id("sensor", DOMAIN, f"SA1234G123_{key}")

    assert uid("e_pv_generation_today") is not None
    assert uid("inverter_output_today") is None
    assert uid("inverter_output_total") is None
