"""Sensor platform for Schellenberg USB stick status."""

from __future__ import annotations

import logging

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import SchellenbergUsbApi
from .const import (
    SIGNAL_STICK_STATUS_UPDATED,
    SUBENTRY_TYPE_HUB,
    SchellenbergConfigEntry,
)
from .entity_helpers import hub_device_info

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchellenbergConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Schellenberg USB sensor entities."""
    api: SchellenbergUsbApi = entry.runtime_data

    # Create sensor entities for USB stick status
    sensors = [
        SchellenbergConnectionSensor(api, entry, hass),
        SchellenbergVersionSensor(api, entry, hass),
        SchellenbergModeSensor(api, entry, hass),
    ]

    # Find hub subentry id to group sensors
    hub_subentry_id = next(
        (
            s.subentry_id
            for s in entry.subentries.values()
            if s.subentry_type == SUBENTRY_TYPE_HUB
        ),
        None,
    )
    async_add_entities(sensors, config_subentry_id=hub_subentry_id)


class SchellenbergBaseSensor(SensorEntity):
    """Base class for Schellenberg USB stick sensors."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        api: SchellenbergUsbApi,
        entry: SchellenbergConfigEntry,
        hass: HomeAssistant | None = None,
    ) -> None:
        """Initialize the sensor.

        `hass` is accepted here (optionally - tests build these entities
        before hass is attached, exactly like async_setup_entry's normal
        entity lifecycle) only to translate the hub device's "model" string
        at the language Home Assistant is configured in, matching
        __init__.py's hub device registry entry and switch.py's
        SchellenbergLedSwitch for this exact same device identifier;
        self.hass is not assigned yet at this point in the entity lifecycle
        either way.
        """
        self.api = api
        self._attr_device_info = hub_device_info(api, entry, hass)

    @property
    def available(self) -> bool:
        """Return if entity is available.

        USB stick sensors are available when the stick is connected.
        """
        return self.api.is_connected

    async def async_added_to_hass(self) -> None:
        """Subscribe to status updates."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_STICK_STATUS_UPDATED, self._handle_status_update
            )
        )

    @callback
    def _handle_status_update(self) -> None:
        """Handle status update from API."""
        self.async_write_ha_state()


class SchellenbergConnectionSensor(SchellenbergBaseSensor):
    """Sensor for USB stick connection status."""

    _attr_translation_key = "connection_status"
    # ENUM + a translated "state" block in strings.json/translations means the
    # displayed text now follows the user's configured HA language instead of
    # always being the hardcoded English word, matching the rest of the
    # integration (which already ships de/en/es/fr).
    _attr_device_class = SensorDeviceClass.ENUM
    # Plain (non-ClassVar) annotation, matching how the base SensorEntity
    # class itself declares _attr_options - it's a per-instance-overridable
    # `_attr_*` convenience attribute, so redeclaring it as a ClassVar here
    # would be an incompatible override under mypy. RUF012 (mutable class
    # default) is a false positive for this HA convenience-attribute
    # pattern, hence the suppression rather than the suggested ClassVar fix.
    _attr_options: list[str] = ["connected", "disconnected"]  # noqa: RUF012

    def __init__(
        self,
        api: SchellenbergUsbApi,
        entry: SchellenbergConfigEntry,
        hass: HomeAssistant | None = None,
    ) -> None:
        """Initialize the connection sensor."""
        super().__init__(api, entry, hass)
        self._attr_unique_id = f"{entry.entry_id}_connection"

    @property
    def available(self) -> bool:
        """This sensor's whole purpose is reporting connection status, so -
        unlike every other sensor in this module, via the base class's own
        `available` - it must stay available precisely when disconnected
        too. The base class's `self.api.is_connected` gate would otherwise
        make the entity itself go "unavailable" the moment the stick
        disconnects, which in Home Assistant's UI displays as the generic
        "Unavailable" rather than this sensor's own "disconnected" value -
        so the one state this sensor exists to show was never actually
        reachable. Found in review.
        """
        return True

    @property
    def native_value(self) -> str:
        """Return the connection status."""
        return "connected" if self.api.is_connected else "disconnected"

    @property
    def icon(self) -> str:
        """Return the icon based on connection status."""
        return "mdi:usb" if self.api.is_connected else "mdi:usb-off"


class SchellenbergVersionSensor(SchellenbergBaseSensor):
    """Sensor for USB stick firmware version."""

    _attr_translation_key = "firmware_version"

    def __init__(
        self,
        api: SchellenbergUsbApi,
        entry: SchellenbergConfigEntry,
        hass: HomeAssistant | None = None,
    ) -> None:
        """Initialize the version sensor."""
        super().__init__(api, entry, hass)
        self._attr_unique_id = f"{entry.entry_id}_version"

    @property
    def native_value(self) -> str | None:
        """Return the firmware version."""
        return self.api.device_version

    @property
    def icon(self) -> str:
        """Return the icon."""
        return "mdi:chip"


class SchellenbergModeSensor(SchellenbergBaseSensor):
    """Sensor for USB stick operating mode."""

    _attr_translation_key = "operating_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    # See the matching comment on SchellenbergConnectionSensor - plain
    # annotation on purpose, not ClassVar; RUF012 suppressed for the same
    # reason (false positive for this HA convenience-attribute pattern).
    _attr_options: list[str] = [  # noqa: RUF012
        "bootloader",
        "initial",
        "listening",
        "pairing",
        "unknown",
    ]

    def __init__(
        self,
        api: SchellenbergUsbApi,
        entry: SchellenbergConfigEntry,
        hass: HomeAssistant | None = None,
    ) -> None:
        """Initialize the mode sensor."""
        super().__init__(api, entry, hass)
        self._attr_unique_id = f"{entry.entry_id}_mode"

    @property
    def native_value(self) -> str | None:
        """Return the operating mode (a raw api.device_mode value, or None)."""
        return self.api.device_mode

    @property
    def icon(self) -> str:
        """Return the icon based on mode."""
        mode = self.api.device_mode
        if mode == "listening":
            return "mdi:ear-hearing"
        if mode == "bootloader":
            return "mdi:restart"
        if mode == "initial":
            return "mdi:power"
        return "mdi:help-circle"
