from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from givenergy_modbus.client import commands
from givenergy_modbus.model import manifest
from givenergy_modbus.model.ems import Ems
from givenergy_modbus.model.plant import PlantCapabilities
from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_BATTERY_DATA_ONLY, DOMAIN
from .coordinator import GivEnergyUpdateCoordinator, InverterModel
from .sensor import _device_kind

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class GivEnergyNumberEntityDescription(NumberEntityDescription):
    value_fn: Callable[[InverterModel], float | None] = field(default=lambda _: None)
    set_value_cmd: Callable[[float], list] = field(default=lambda _: [])
    # If True, the control isn't created when value_fn reads None at setup — the
    # register isn't present on this device/firmware (e.g. HR313/314 on older
    # firmware). The control-side of the sensor skip_if_none (#207).
    skip_if_none: bool = False
    # For writes the library builds from the inverter model (it needs the slot map
    # and refuses unsupported models itself). Takes precedence over set_value_cmd.
    inverter_cmd: Callable[[InverterModel, int], list] | None = None


NUMBER_DESCRIPTIONS: tuple[GivEnergyNumberEntityDescription, ...] = (
    GivEnergyNumberEntityDescription(
        key="charge_target_soc",
        name="Charge Target SOC",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=4,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.charge_target_soc,
        set_value_cmd=lambda v: commands.set_charge_target_enabled(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyNumberEntityDescription(
        key="battery_soc_reserve",
        name="Battery SOC Reserve",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=4,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.battery_soc_reserve,
        set_value_cmd=lambda v: commands.set_battery_soc_reserve(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
    # Battery charge/discharge RATE cap (HR111/112). The value is a battery
    # C-rate, expressed as a percentage of the pack's C rating (unit C/100, so
    # 50 = 0.5C) — NOT a percentage of inverter power (that's the AC pair,
    # HR313/314, "Inverter … Power Percentage"). The two sit in series, so the
    # effective rate is min(battery C-rate, inverter %, BMS). On an AIO the
    # inverter is the tighter constraint, so this cap only bites well below
    # inverter capacity and is otherwise redundant; on a DC hybrid it IS the
    # binding control and the AC pair is absent. "Rate Limit" (vs the AC pair's
    # "Power Percentage") is the naming that keeps those two knobs distinct.
    # Range stays 0-100 even though the app slider caps at 50: the register
    # tolerates more (hardware has been seen holding 100 via GivTCP), and values
    # above the pack's real C-rate are accepted-but-clamped rather than rejected
    # — hard-capping would break read-modify-write / GivTCP parity. See #281/#287.
    GivEnergyNumberEntityDescription(
        key="battery_charge_limit",
        name="Battery Charge Rate Limit",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.battery_charge_limit,
        set_value_cmd=lambda v: commands.set_battery_charge_limit(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyNumberEntityDescription(
        key="battery_discharge_limit",
        name="Battery Discharge Rate Limit",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.battery_discharge_limit,
        set_value_cmd=lambda v: commands.set_battery_discharge_limit(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyNumberEntityDescription(
        key="battery_discharge_min_power_reserve",
        name="Battery Discharge Min Power Reserve",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=4,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.battery_discharge_min_power_reserve,
        set_value_cmd=lambda v: commands.set_battery_power_reserve(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyNumberEntityDescription(
        key="active_power_rate",
        name="Inverter Max Output Active Power",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.active_power_rate,
        # On an EMS plant this HR50 write is a silent no-op: the controller governs
        # each managed inverter's active power and re-asserts it, so a per-inverter
        # write is accepted but overridden (modbus #304, hardware-confirmed #218).
        # No EMS-controller active-power command exists to route to, and a per-inverter
        # config entry can't tell it's EMS-managed — so this is left as-is on EMS.
        set_value_cmd=lambda v: commands.set_active_power_rate(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
)


# --- AC-config-block controls (AC-coupled inverters + single-phase All-in-One) ---

# DC battery power-limit controls (HR111/112) suppressed on genuinely AC-coupled plants
# (is_ac_coupled) — there the AC pair (HR313/314) is the battery-power control and the DC
# pair targets a different register (modbus #301/#302). The AIO exposes the AC-config
# block but is DC-battery-backed, so HR111/112 stays its operative control (hass#281).
_DC_BATTERY_LIMIT_KEYS = frozenset({"battery_charge_limit", "battery_discharge_limit"})

# The AC charge/discharge power limits (HR313/314) are distinct from the DC-side
# limits above (HR111/112) and are only meaningful on models that expose the
# AC-config register block (HR300+). Gated via PlantCapabilities.has_ac_config_block
# (and not is_three_phase — three-phase AC remaps the read-back to different registers
# than the command writes; see modbus#75). Range is 1–100%, unlike the DC pair's
# 0–100: HR313/314 ERROR on a 0 write (hardware-confirmed on #52 — AC-specific, the
# DC HR111/112 pair does accept 0), so the AC floor is 1 (≈near-zero power).
AC_COUPLED_NUMBER_DESCRIPTIONS: tuple[GivEnergyNumberEntityDescription, ...] = (
    GivEnergyNumberEntityDescription(
        key="battery_charge_limit_ac",
        name="Inverter Charge Power Percentage",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=1,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.battery_charge_limit_ac,
        set_value_cmd=lambda v: commands.set_battery_charge_limit_ac(int(v)),
        skip_if_none=True,  # HR313 absent on older firmware (#207)
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyNumberEntityDescription(
        key="battery_discharge_limit_ac",
        name="Inverter Discharge Power Percentage",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=1,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda inv: inv.battery_discharge_limit_ac,
        set_value_cmd=lambda v: commands.set_battery_discharge_limit_ac(int(v)),
        skip_if_none=True,  # HR314 absent on older firmware (#207)
        entity_category=EntityCategory.CONFIG,
    ),
)


# Three-phase homes of the AC pair: HR1110 (charge) / HR1108 (discharge), which the
# three-phase model already decodes as battery_charge_limit_ac / _discharge_limit_ac
# (givenergy-modbus 2.18.0). Same keys as the single-phase pair: the two are mutually
# exclusive, and both are the inverter's charge/discharge power rate.
THREE_PHASE_AC_LIMIT_REGISTERS = frozenset({1108, 1110})
GATEWAY_RATE_REGISTERS = frozenset({313, 314})
THREE_PHASE_AC_NUMBER_DESCRIPTIONS: tuple[GivEnergyNumberEntityDescription, ...] = (
    replace(
        AC_COUPLED_NUMBER_DESCRIPTIONS[0],
        set_value_cmd=lambda v: commands.set_battery_charge_limit_ac_3ph(int(v)),
    ),
    replace(
        AC_COUPLED_NUMBER_DESCRIPTIONS[1],
        set_value_cmd=lambda v: commands.set_battery_discharge_limit_ac_3ph(int(v)),
    ),
)


def _registers_writable(caps: PlantCapabilities | None, registers: frozenset[int]) -> bool:
    """True when the library allows writing every register in `registers` on this plant."""
    if caps is None:
        return False
    return registers <= manifest.write_safe_registers(caps.device_type, caps.arm_firmware_version)


# --- Per-slot SOC targets (#319) ---

# HR242/245 (charge) and HR272/275 (discharge): the SOC at which slot 1 or 2 stops.
# The library allows the write per model and ARM firmware and raises ValueError
# elsewhere, so creation follows the same manifest fact. Charge slot 2's window is
# HR243/244 on these 10-slot models (givenergy-modbus 2.17.0); which window the
# discharge slot 2 target governs is still open (modbus #451).


def _inverter_getter(attr: str) -> Callable[[InverterModel], float | None]:
    return lambda inv: getattr(inv, attr, None)


def _slot_target_cmd(kind: str, idx: int) -> Callable[[InverterModel, int], list]:
    return lambda inv, soc: getattr(inv, f"set_{kind}_slot_target_soc")(idx, soc)


# The library takes 0-100 for both (2.18.1). Charge goes down to 0, as in the app,
# where unused slots also read 0. Discharge keeps the app's own 4% floor (#319).
_SLOT_TARGET_MIN = {"charge": 0, "discharge": 4}

SLOT_TARGET_NUMBER_DESCRIPTIONS: tuple[GivEnergyNumberEntityDescription, ...] = tuple(
    GivEnergyNumberEntityDescription(
        key=f"{kind}_slot_{idx}_target_soc",
        name=f"{kind.title()} Slot {idx} Target SOC",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=_SLOT_TARGET_MIN[kind],
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=_inverter_getter(f"{kind}_target_soc_{idx}"),
        inverter_cmd=_slot_target_cmd(kind, idx),
        entity_category=EntityCategory.CONFIG,
    )
    for kind in ("charge", "discharge")
    for idx in (1, 2)
)

# Slots 3-10 on single-phase 10-slot models, alongside the slot 3-10 times and like
# them disabled by default. Three-phase allows the write but has no slots 3-10
# times exposed and no read-back (HR(240,60) isn't polled there), so it's left out.
EXTENDED_SLOT_TARGET_NUMBER_DESCRIPTIONS: tuple[GivEnergyNumberEntityDescription, ...] = tuple(
    GivEnergyNumberEntityDescription(
        key=f"{kind}_slot_{idx}_target_soc",
        name=f"{kind.title()} Slot {idx} Target SOC",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=_SLOT_TARGET_MIN[kind],
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=_inverter_getter(f"{kind}_target_soc_{idx}"),
        inverter_cmd=_slot_target_cmd(kind, idx),
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
    )
    for kind in ("charge", "discharge")
    for idx in range(3, 11)
)


# --- EMS plant-level per-slot SoC targets (only created for EMS plants) ---


@dataclass(frozen=True, kw_only=True)
class GivEnergyEmsNumberEntityDescription(NumberEntityDescription):
    value_fn: Callable[[Ems], float | None] = field(default=lambda _: None)
    set_value_cmd: Callable[[float], list] = field(default=lambda _: [])


def _target_getter(attr: str) -> Callable[[Ems], float | None]:
    return lambda ems: getattr(ems, attr)


def _target_setter(cmd: Callable[[int, int], list], idx: int) -> Callable[[float], list]:
    return lambda v: cmd(idx, int(v))


def _ems_number_descriptions() -> tuple[GivEnergyEmsNumberEntityDescription, ...]:
    """Per-slot SoC target controls for EMS charge, discharge & export slots 1-3."""
    descriptions: list[GivEnergyEmsNumberEntityDescription] = []
    for kind in ("charge", "discharge", "export"):
        cmd = getattr(commands, f"set_ems_{kind}_target_soc")
        for idx in (1, 2, 3):
            descriptions.append(
                GivEnergyEmsNumberEntityDescription(
                    key=f"ems_{kind}_target_soc_{idx}",
                    name=f"EMS {kind.title()} Slot {idx} Target SOC",
                    native_unit_of_measurement=PERCENTAGE,
                    native_min_value=4,
                    native_max_value=100,
                    native_step=1,
                    mode=NumberMode.BOX,
                    value_fn=_target_getter(f"{kind}_target_{idx}"),
                    set_value_cmd=_target_setter(cmd, idx),
                    entity_category=EntityCategory.CONFIG,
                )
            )
    return tuple(descriptions)


EMS_NUMBER_DESCRIPTIONS: tuple[GivEnergyEmsNumberEntityDescription, ...] = (
    *_ems_number_descriptions(),
    GivEnergyEmsNumberEntityDescription(
        key="ems_export_power_limit",
        name="EMS Export Power Limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        # Provisional ceiling — the raw register is uint16 (0-65535 W), which is no
        # sensible slider. 6000 W covers a single inverter's rating; confirm a realistic
        # plant-level figure with a real EMS plant (#52) and raise if needed.
        native_max_value=6000,
        native_step=100,
        mode=NumberMode.BOX,
        value_fn=lambda ems: ems.export_power_limit,
        set_value_cmd=lambda v: commands.set_ems_export_power_limit(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyEmsNumberEntityDescription(
        # HR2073, "EV Charger Fast Charge Amount" in the GivEnergy app (givenergy-modbus
        # 2.18.0). The 0-22000 W bound is the library's, taken from GivTCP.
        key="ems_car_charge_boost",
        name="EMS Car Charge Boost",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=22000,
        native_step=100,
        mode=NumberMode.BOX,
        value_fn=lambda ems: ems.car_charge_boost,
        set_value_cmd=lambda v: commands.set_car_charge_boost(int(v)),
        entity_category=EntityCategory.CONFIG,
    ),
)


def _include_number(
    description: GivEnergyNumberEntityDescription, inverter: InverterModel, clean: bool = True
) -> bool:
    """Whether to create a number control at setup (#207).

    A skip_if_none control is dropped when its register reads None — absent on this
    device/firmware (e.g. HR313/314 on older firmware). Guarded so a value_fn that
    raises (a field renamed in givenergy-modbus) skips just that control, not the
    whole platform.
    """
    if not description.skip_if_none:
        return True
    # On a partial seed poll a None may be a transient bank failure, not structural
    # absence — keep the control so a later clean poll recovers it (#208 review).
    if not clean:
        return True
    try:
        value = description.value_fn(inverter)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Skipping number %s: value_fn raised at setup", description.key)
        return False
    if value is None:
        # Expected: the register isn't present on this device/firmware. DEBUG, not
        # WARNING — this is the gate working as designed and recurs every restart,
        # unlike the duplicate/garbled anomalies that warrant a warning.
        _LOGGER.debug("Skipping number %s: register reads None at setup", description.key)
        return False
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: GivEnergyUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    if entry.options.get(CONF_BATTERY_DATA_ONLY, False):
        # Battery-data-only (#95): this unit's controls are owned by its Gateway.
        return
    if coordinator.data.gateway is not None:
        # Gateway plant (#194): no validated write surface beyond the charge/discharge
        # rate pair, which the library admits on GAAA0014 from captures of GivTCP
        # writing HR313/314 at the Gateway (givenergy-modbus 2.18.0). Nothing else is
        # created on a Gateway.
        caps = coordinator.data.capabilities
        if _registers_writable(caps, GATEWAY_RATE_REGISTERS):
            inverter = coordinator.data.inverter
            clean = not coordinator.last_partial_failures
            async_add_entities(
                GivEnergyNumberEntity(coordinator, description)
                for description in AC_COUPLED_NUMBER_DESCRIPTIONS
                if _include_number(description, inverter, clean)
            )
        return
    entities: list[NumberEntity] = []
    if coordinator.data.ems is not None:
        # EMS plant: the controller's slot/target controls are authoritative; all
        # inverter-level controls (standard + AC-coupled) are redundant here (#201).
        entities.extend(
            GivEnergyEmsNumberEntity(coordinator, description)
            for description in EMS_NUMBER_DESCRIPTIONS
        )
    else:
        caps = coordinator.data.capabilities
        # Two distinct facts, deliberately not conflated (hass#281):
        #   has_ac_config_block — register surface: which models answer HR300-359.
        #   is_ac_coupled       — control routing: the plant has no operative DC battery.
        # The AC pair (HR313/314) is created wherever the block is readable; the DC pair
        # (HR111/112) is suppressed only where it isn't the real control. The AIO carries
        # the block yet is DC-battery-backed, so it gets both.
        create_ac_pair = caps is not None and caps.has_ac_config_block and not caps.is_three_phase
        suppress_dc_pair = caps is not None and caps.is_ac_coupled and not caps.is_three_phase
        descriptions: tuple[GivEnergyNumberEntityDescription, ...] = NUMBER_DESCRIPTIONS
        if suppress_dc_pair:
            # On genuinely AC-coupled plants battery power is controlled via the AC pair
            # (HR313/314) created below; the DC pair (HR111/112) targets a different
            # register here and would mislead, so suppress it (modbus #301/#302).
            descriptions = tuple(
                d for d in NUMBER_DESCRIPTIONS if d.key not in _DC_BATTERY_LIMIT_KEYS
            )
        entities.extend(
            GivEnergyNumberEntity(coordinator, description) for description in descriptions
        )
        if caps is not None and manifest.has_capability(
            "has_slot_target_soc", caps.device_type, caps.arm_firmware_version
        ):
            entities.extend(
                GivEnergyNumberEntity(coordinator, description)
                for description in SLOT_TARGET_NUMBER_DESCRIPTIONS
            )
            if caps.has_extended_slots and not caps.is_three_phase:
                entities.extend(
                    GivEnergyNumberEntity(coordinator, description)
                    for description in EXTENDED_SLOT_TARGET_NUMBER_DESCRIPTIONS
                )
        if create_ac_pair:
            inverter = coordinator.data.inverter
            clean = not coordinator.last_partial_failures
            entities.extend(
                GivEnergyNumberEntity(coordinator, description)
                for description in AC_COUPLED_NUMBER_DESCRIPTIONS
                if _include_number(description, inverter, clean)
            )
        elif _registers_writable(caps, THREE_PHASE_AC_LIMIT_REGISTERS):
            inverter = coordinator.data.inverter
            clean = not coordinator.last_partial_failures
            entities.extend(
                GivEnergyNumberEntity(coordinator, description)
                for description in THREE_PHASE_AC_NUMBER_DESCRIPTIONS
                if _include_number(description, inverter, clean)
            )
    async_add_entities(entities)


class GivEnergyNumberEntity(CoordinatorEntity[GivEnergyUpdateCoordinator], NumberEntity):
    _attr_has_entity_name = True
    entity_description: GivEnergyNumberEntityDescription

    def __init__(
        self,
        coordinator: GivEnergyUpdateCoordinator,
        description: GivEnergyNumberEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        serial = coordinator.data.inverter_serial_number
        self._attr_unique_id = f"{serial}_{description.key}"
        model = coordinator.data.inverter.model
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=f"GivEnergy {_device_kind(model)} {serial}",
        )

    @property
    def native_value(self) -> float | None:
        caps = self.coordinator.data.capabilities
        if self.entity_description.inverter_cmd is not None and (
            caps is not None and caps.is_three_phase
        ):
            # Slot targets are write-only on three-phase: HR(240,60) isn't polled
            # there, so a value would only be the cached echo of the last write.
            return None
        return self.entity_description.value_fn(self.coordinator.data.inverter)

    async def async_set_native_value(self, value: float) -> None:
        client = self.coordinator._client
        if client is None or not client.connected:
            return
        description = self.entity_description
        if description.inverter_cmd is not None:
            # Refuse rather than truncate: HA accepts fractional set_value input even
            # with step 1, and int() would silently lower a target (19.9 -> 19).
            if not float(value).is_integer():
                raise HomeAssistantError(f"{description.name} must be a whole percentage")
            try:
                requests = description.inverter_cmd(self.coordinator.data.inverter, int(value))
            except ValueError as err:
                raise HomeAssistantError(str(err)) from err
        else:
            requests = description.set_value_cmd(value)
        await client.one_shot_command(requests)
        await self.coordinator.async_request_refresh()


class GivEnergyEmsNumberEntity(CoordinatorEntity[GivEnergyUpdateCoordinator], NumberEntity):
    """SoC target control for an EMS plant-level charge/discharge slot."""

    _attr_has_entity_name = True
    entity_description: GivEnergyEmsNumberEntityDescription

    def __init__(
        self,
        coordinator: GivEnergyUpdateCoordinator,
        description: GivEnergyEmsNumberEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        serial = coordinator.data.inverter_serial_number
        self._attr_unique_id = f"{serial}_{description.key}"
        model = coordinator.data.inverter.model
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=f"GivEnergy {_device_kind(model)} {serial}",
        )

    @property
    def native_value(self) -> float | None:
        ems = self.coordinator.data.ems
        if ems is None:
            return None
        return self.entity_description.value_fn(ems)

    async def async_set_native_value(self, value: float) -> None:
        client = self.coordinator._client
        if client is None or not client.connected:
            return
        await client.one_shot_command(self.entity_description.set_value_cmd(value))
        await self.coordinator.async_request_refresh()
