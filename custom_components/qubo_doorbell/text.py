"""'Name for last photo' text box, used by the 'Teach face' button."""
from __future__ import annotations

from typing import Any

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import QuboEntity, is_camera_like


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    rt = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(QuboNameText(entry.entry_id, d) for d in rt.devices if is_camera_like(d))


class QuboNameText(QuboEntity, TextEntity):
    """Type who is in the selected photo, then press 'Teach face'."""

    _attr_name = "Name for photo"
    _attr_icon = "mdi:account-edit-outline"
    _attr_mode = TextMode.TEXT
    _attr_native_min = 0
    _attr_native_max = 32
    _attr_pattern = r"^$|^[A-Za-z0-9][A-Za-z0-9 _-]{0,31}$"

    def __init__(self, entry_id: str, device: Any) -> None:
        super().__init__(entry_id, device)
        self._attr_unique_id = f"{self._uuid}_name_for_photo"
        self._attr_native_value = ""

    async def async_set_value(self, value: str) -> None:
        self._attr_native_value = value.strip()
        self.hass.data[DOMAIN][self._entry_id].pending_name[self._uuid] = self._attr_native_value
        self.async_write_ha_state()
