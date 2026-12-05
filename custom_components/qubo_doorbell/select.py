"""'Photo to name' dropdown: pick one of the last photos with a face, then type a name and press 'Teach face'."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import QuboEntity, is_camera_like
from .faces import NO_PHOTOS, SIGNAL_CANDIDATES


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    rt = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(QuboPhotoSelect(entry.entry_id, d) for d in rt.devices if is_camera_like(d))


class QuboPhotoSelect(QuboEntity, SelectEntity):
    """Newest first; a new photo with a face is selected automatically."""

    _attr_name = "Photo to name"
    _attr_icon = "mdi:image-multiple-outline"

    def __init__(self, entry_id: str, device: Any) -> None:
        super().__init__(entry_id, device)
        self._attr_unique_id = f"{self._uuid}_photo_to_name_select"
        self._paths: dict[str, str] = {}
        self._update()

    def _update(self) -> None:
        rt = self.hass.data[DOMAIN][self._entry_id] if self.hass else None
        if rt is None:
            self._attr_options, self._attr_current_option = [NO_PHOTOS], NO_PHOTOS
            return
        self._paths = rt.candidates.options(self._uuid)
        item = rt.candidates.selected_item(self._uuid)
        current = next((t for t, p in self._paths.items() if item and p == item["path"]), None)
        self._attr_options = list(self._paths) or [NO_PHOTOS]
        self._attr_current_option = current or self._attr_options[0]

    async def async_added_to_hass(self) -> None:
        self._update()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, f"{SIGNAL_CANDIDATES}_{self._entry_id}", self._handle)
        )

    @callback
    def _handle(self) -> None:
        self._update()
        self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        if path := self._paths.get(option):
            self.hass.data[DOMAIN][self._entry_id].candidates.select(self._uuid, path)
