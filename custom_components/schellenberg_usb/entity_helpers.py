"""Entity-construction helpers shared by more than one platform."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo

from .api import SchellenbergUsbApi
from .const import DOMAIN, SchellenbergConfigEntry
from .runtime_translation_text import (
    runtime_translation_text as _runtime_translation_text,
)


def hub_device_info(
    api: SchellenbergUsbApi,
    entry: SchellenbergConfigEntry,
    hass: HomeAssistant | None,
) -> DeviceInfo:
    """Build the hub DeviceInfo shared by sensor.py and switch.py entities."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Schellenberg USB Stick",
        manufacturer="Schellenberg",
        model=_runtime_translation_text(hass, "device_model"),
        sw_version=api.device_version,
    )
