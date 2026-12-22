from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import time as dt_time

from givenergy_modbus.client import commands
from givenergy_modbus.model import TimeSlot
from givenergy_modbus.model.ems import Ems
from givenergy_modbus.model.slot_map import SlotMap
from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_BATTERY_DATA_ONLY, DOMAIN
from .coordinator import GivEnergyUpdateCoordinator, InverterModel
from .pause import PAUSE_SLOT_REGISTERS, pause_readable, pause_writable
from .sensor import _device_kind


@dataclass(frozen=True, kw_only=True)
class GivEnergyTimeEntityDescription(TimeEntityDescription):
    slot_fn: Callable[[InverterModel], TimeSlot | None] = field(default=lambda _: None)
    is_start: bool = True
    # Writes just the relevant endpoint register. Takes the new value and the
    # current inverter — charge/discharge setters dispatch on inverter.slot_map
    # to handle extended-slot models; the pause setter ignores the inverter.
    setter_fn: Callable[[dt_time, InverterModel], list] = field(default=lambda _, __: [])
    # Battery pause registers this control writes. When set, the control is created
    # only where the library allows writing all of them on this model and firmware —
    # not on whether the slot decodes, which is None for a valid-but-unset slot too.
    pause_registers: frozenset[int] = frozenset()


TIME_DESCRIPTIONS: tuple[GivEnergyTimeEntityDescription, ...] = (
    GivEnergyTimeEntityDescription(
        key="charge_slot_1_start",
        name="Charge Slot 1 Start",
        slot_fn=lambda inv: inv.charge_slot_1,
        is_start=True,
        setter_fn=lambda value, inv: commands.set_charge_slot_start(1, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="charge_slot_1_end",
        name="Charge Slot 1 End",
        slot_fn=lambda inv: inv.charge_slot_1,
        is_start=False,
        setter_fn=lambda value, inv: commands.set_charge_slot_end(1, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="charge_slot_2_start",
        name="Charge Slot 2 Start",
        slot_fn=lambda inv: inv.charge_slot_2,
        is_start=True,
        setter_fn=lambda value, inv: commands.set_charge_slot_start(2, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="charge_slot_2_end",
        name="Charge Slot 2 End",
        slot_fn=lambda inv: inv.charge_slot_2,
        is_start=False,
        setter_fn=lambda value, inv: commands.set_charge_slot_end(2, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="discharge_slot_1_start",
        name="Discharge Slot 1 Start",
        slot_fn=lambda inv: inv.discharge_slot_1,
        is_start=True,
        setter_fn=lambda value, inv: commands.set_discharge_slot_start(1, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="discharge_slot_1_end",
        name="Discharge Slot 1 End",
        slot_fn=lambda inv: inv.discharge_slot_1,
        is_start=False,
        setter_fn=lambda value, inv: commands.set_discharge_slot_end(1, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="discharge_slot_2_start",
        name="Discharge Slot 2 Start",
        slot_fn=lambda inv: inv.discharge_slot_2,
        is_start=True,
        setter_fn=lambda value, inv: commands.set_discharge_slot_start(2, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="discharge_slot_2_end",
        name="Discharge Slot 2 End",
        slot_fn=lambda inv: inv.discharge_slot_2,
        is_start=False,
        setter_fn=lambda value, inv: commands.set_discharge_slot_end(2, value, inv.slot_map),
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="battery_pause_slot_start",
        name="Battery Pause Slot Start",
        slot_fn=lambda inv: inv.battery_pause_slot_1,
        is_start=True,
        setter_fn=lambda value, _inv: commands.set_pause_slot_start(value),
        pause_registers=PAUSE_SLOT_REGISTERS,
        entity_category=EntityCategory.CONFIG,
    ),
    GivEnergyTimeEntityDescription(
        key="battery_pause_slot_end",
        name="Battery Pause Slot End",
        slot_fn=lambda inv: inv.battery_pause_slot_1,
        is_start=False,
        setter_fn=lambda value, _inv: commands.set_pause_slot_end(value),
        pause_registers=PAUSE_SLOT_REGISTERS,
        entity_category=EntityCategory.CONFIG,
    ),
)


# --- EMS plant-level slots (only created for EMS plants) ---


@dataclass(frozen=True, kw_only=True)
class GivEnergyEmsTimeEntityDescription(TimeEntityDescription):
    slot_fn: Callable[[Ems], TimeSlot | None] = field(default=lambda _: None)
    is_start: bool = True
    # EMS setters bake in the slot index and write just the relevant endpoint;
    # unlike the inverter setters they need no slot_map.
    setter_fn: Callable[[dt_time], list] = field(default=lambda _: [])


def _slot_getter(attr: str) -> Callable[[Ems], TimeSlot | None]:
    return lambda ems: getattr(ems, attr)


def _endpoint_setter(cmd: Callable[[int, dt_time], list], idx: int) -> Callable[[dt_time], list]:
    return lambda value: cmd(idx, value)


def _smart_load_slot_getter(idx: int) -> Callable[[InverterModel], TimeSlot | None]:
    # Both single- and three-phase models define smart_load_slot_* as optional
    # pydantic fields (default None), so direct access is safe today. The getattr
    # default is cheap insurance: these entities are created unconditionally, so a
    # future model that drops the field reads as None (entity unavailable) instead
    # of raising AttributeError.
    return lambda inv: getattr(inv, f"smart_load_slot_{idx}", None)


def _smart_load_slot_setter(
    cmd: Callable[[int, dt_time | None], list], idx: int
) -> Callable[[dt_time, InverterModel], list]:
    return lambda value, _inv: cmd(idx, value)


def _smart_load_time_descriptions() -> tuple[GivEnergyTimeEntityDescription, ...]:
    """Start/end time entities for Smart Load slots 1–10 (HR 554–573)."""
    descriptions: list[GivEnergyTimeEntityDescription] = []
    for idx in range(1, 11):
        for endpoint, is_start, cmd in (
            ("start", True, commands.set_smart_load_slot_start),
            ("end", False, commands.set_smart_load_slot_end),
        ):
            descriptions.append(
                GivEnergyTimeEntityDescription(
                    key=f"smart_load_slot_{idx}_{endpoint}",
                    name=f"Smart Load Slot {idx} {endpoint.title()}",
                    slot_fn=_smart_load_slot_getter(idx),
                    is_start=is_start,
                    setter_fn=_smart_load_slot_setter(cmd, idx),
                    entity_category=EntityCategory.CONFIG,
                )
            )
    return tuple(descriptions)


SMART_LOAD_TIME_DESCRIPTIONS: tuple[GivEnergyTimeEntityDescription, ...] = (
    _smart_load_time_descriptions()
)


def _inverter_slot_getter(attr: str) -> Callable[[InverterModel], TimeSlot | None]:
    return lambda inv: getattr(inv, attr, None)


def _slot_map_setter(
    cmd: Callable[[int, dt_time | None, SlotMap], list], idx: int
) -> Callable[[dt_time, InverterModel], list]:
    return lambda value, inv: cmd(idx, value, inv.slot_map)


def _extended_slot_time_descriptions() -> tuple[GivEnergyTimeEntityDescription, ...]:
    """Charge/discharge slots 3-10 on 10-slot models (HR 246-299).

    Created only where the library reports the extended slot map, which it also uses
    to route the writes. Disabled by default: slots 1 and 2 cover typical use, and
    32 extra controls would otherwise crowd every 10-slot install.
    """
    descriptions: list[GivEnergyTimeEntityDescription] = []
    for kind in ("charge", "discharge"):
        for idx in range(3, 11):
            for endpoint, is_start in (("start", True), ("end", False)):
                cmd = getattr(commands, f"set_{kind}_slot_{endpoint}")
                descriptions.append(
                    GivEnergyTimeEntityDescription(
                        key=f"{kind}_slot_{idx}_{endpoint}",
                        name=f"{kind.title()} Slot {idx} {endpoint.title()}",
                        slot_fn=_inverter_slot_getter(f"{kind}_slot_{idx}"),
                        is_start=is_start,
                        setter_fn=_slot_map_setter(cmd, idx),
                        entity_category=EntityCategory.CONFIG,
                        entity_registry_enabled_default=False,
                    )
                )
    return tuple(descriptions)


EXTENDED_SLOT_TIME_DESCRIPTIONS: tuple[GivEnergyTimeEntityDescription, ...] = (
    _extended_slot_time_descriptions()
)


def _ems_time_descriptions() -> tuple[GivEnergyEmsTimeEntityDescription, ...]:
    """Start/end time entities for EMS charge, discharge & export slots 1-3."""
    descriptions: list[GivEnergyEmsTimeEntityDescription] = []
    for kind in ("charge", "discharge", "export"):
        endpoints = (
            ("start", True, getattr(commands, f"set_ems_{kind}_slot_start")),
            ("end", False, getattr(commands, f"set_ems_{kind}_slot_end")),
        )
        for idx in (1, 2, 3):
            for endpoint, is_start, cmd in endpoints:
                descriptions.append(
                    GivEnergyEmsTimeEntityDescription(
                        key=f"ems_{kind}_slot_{idx}_{endpoint}",
                        name=f"EMS {kind.title()} Slot {idx} {endpoint.title()}",
                        slot_fn=_slot_getter(f"{kind}_slot_{idx}"),
                        is_start=is_start,
                        setter_fn=_endpoint_setter(cmd, idx),
                        entity_category=EntityCategory.CONFIG,
                    )
                )
    return tuple(descriptions)


EMS_TIME_DESCRIPTIONS: tuple[GivEnergyEmsTimeEntityDescription, ...] = _ems_time_descriptions()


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
        # Gateway plant (#194): no validated write surface yet — the HR config
        # block reads plausibly but writing through a Gateway is untested.
        return
    entities: list[TimeEntity] = []
    if coordinator.data.ems is not None:
        # EMS plant: the controller owns scheduling. Expose its slots and skip the
        # inverter-level charge/discharge and Smart Load slots — redundant when the
        # EMS is authoritative, and the library only populates the inverter slot
        # registers (incl. HR554-573) on non-EMS inverters, so they'd be a block of
        # permanently-unavailable config entities with silent-no-op writes (#201).
        entities.extend(
            GivEnergyEmsTimeEntity(coordinator, description)
            for description in EMS_TIME_DESCRIPTIONS
        )
    else:
        caps = coordinator.data.capabilities
        entities.extend(
            GivEnergyTimeEntity(coordinator, description)
            for description in TIME_DESCRIPTIONS
            if not description.pause_registers or pause_writable(caps, description.pause_registers)
        )
        entities.extend(
            GivEnergyTimeEntity(coordinator, description)
            for description in SMART_LOAD_TIME_DESCRIPTIONS
        )
        # Not on three-phase: no read-back of HR(240,60) there. ALL_IN_ONE_HYBRID
        # reports both flags, so has_extended_slots alone isn't enough.
        if caps is not None and caps.has_extended_slots and not caps.is_three_phase:
            entities.extend(
                GivEnergyTimeEntity(coordinator, description)
                for description in EXTENDED_SLOT_TIME_DESCRIPTIONS
            )
    async_add_entities(entities)


class GivEnergyTimeEntity(CoordinatorEntity[GivEnergyUpdateCoordinator], TimeEntity):
    _attr_has_entity_name = True
    entity_description: GivEnergyTimeEntityDescription

    def __init__(
        self,
        coordinator: GivEnergyUpdateCoordinator,
        description: GivEnergyTimeEntityDescription,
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
    def native_value(self) -> dt_time | None:
        if self.entity_description.pause_registers and not pause_readable(
            self.coordinator.data.capabilities
        ):
            return None  # write-only (Gen 2 off ARM 920): don't present a cached write echo
        slot = self.entity_description.slot_fn(self.coordinator.data.inverter)
        if slot is None:
            return None
        return slot.start if self.entity_description.is_start else slot.end

    async def async_set_value(self, value: dt_time) -> None:
        client = self.coordinator._client
        if client is None or not client.connected:
            return
        # No gate on slot_fn: a cleared slot decodes to None (raw-60 sentinel)
        # exactly like an absent register, and refusing the write would make a
        # cleared slot unrecoverable (#315). Where presence is checked at all it's
        # decided at creation time (pause_registers; Smart Load slots are
        # created unconditionally, #273); the setter writes only the target register.
        inverter = self.coordinator.data.inverter
        await client.one_shot_command(self.entity_description.setter_fn(value, inverter))
        await self.coordinator.async_request_refresh()


class GivEnergyEmsTimeEntity(CoordinatorEntity[GivEnergyUpdateCoordinator], TimeEntity):
    """Start/end time control for an EMS plant-level charge/discharge slot."""

    _attr_has_entity_name = True
    entity_description: GivEnergyEmsTimeEntityDescription

    def __init__(
        self,
        coordinator: GivEnergyUpdateCoordinator,
        description: GivEnergyEmsTimeEntityDescription,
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
    def native_value(self) -> dt_time | None:
        ems = self.coordinator.data.ems
        if ems is None:
            return None
        slot = self.entity_description.slot_fn(ems)
        if slot is None:
            return None
        return slot.start if self.entity_description.is_start else slot.end

    async def async_set_value(self, value: dt_time) -> None:
        client = self.coordinator._client
        if client is None or not client.connected:
            return
        await client.one_shot_command(self.entity_description.setter_fn(value))
        await self.coordinator.async_request_refresh()
