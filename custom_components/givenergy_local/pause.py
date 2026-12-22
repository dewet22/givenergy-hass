"""Battery pause control gating (givenergy-modbus 2.16.0).

Whether the pause controls exist follows what the library allows writing for the
detected model and ARM firmware, not whether the registers happen to decode: Gen 3
on ARM 316 reads the HR300 bank yet only some of it is writable there, and Gen 1
can write the pause mode but cannot read it back.
"""

from __future__ import annotations

from givenergy_modbus.model import manifest
from givenergy_modbus.model.plant import PlantCapabilities

PAUSE_MODE_REGISTERS = frozenset({318})
PAUSE_SLOT_REGISTERS = frozenset({319, 320})


def pause_writable(capabilities: PlantCapabilities | None, registers: frozenset[int]) -> bool:
    """True when every register in `registers` is writable on this plant.

    Fails closed: without detected capabilities, or on a model or firmware the
    library has no evidence for, the controls are not created.
    """
    if capabilities is None:
        return False
    writable = manifest.battery_pause_write_registers(
        capabilities.device_type, capabilities.arm_firmware_version
    )
    return registers <= writable


def pause_readable(capabilities: PlantCapabilities | None) -> bool:
    """True when the plant polls the HR300 bank, so a pause value is the inverter's.

    Elsewhere (Gen 1) the library still caches a successful write's echo, which would
    show the last value written as if the inverter had reported it.
    """
    return capabilities is not None and (
        capabilities.has_ac_config_block or capabilities.polls_hr300_for_pause
    )
