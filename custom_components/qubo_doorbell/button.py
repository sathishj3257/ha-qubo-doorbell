"""'Teach face' button: enrol the last motion photo under the name typed in 'Name for photo'."""
from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_VISION_URL, DOMAIN
from .entity import QuboEntity, is_camera_like
from .vision import async_enroll_file


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    rt = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(QuboTeachButton(entry, d) for d in rt.devices if is_camera_like(d))


class QuboTeachButton(QuboEntity, ButtonEntity):
    """Teach the vision app the face selected in 'Photo to name' as the typed name."""

    _attr_name = "Teach face"
    _attr_icon = "mdi:face-recognition"

    def __init__(self, entry: ConfigEntry, device: Any) -> None:
        super().__init__(entry.entry_id, device)
        self._entry = entry
        self._attr_unique_id = f"{self._uuid}_teach_face"

    async def async_press(self) -> None:
        if not (self._entry.options.get(CONF_VISION_URL) or "").strip():
            raise HomeAssistantError("Set the Qubo vision app address in the integration options first.")
        rt = self.hass.data[DOMAIN][self._entry_id]
        name = await self._typed_name(rt)
        item = rt.candidates.selected_item(self._uuid)
        if not name:
            raise HomeAssistantError("Type a name in 'Name for photo' first (then press Teach face).")
        if item is None:
            raise HomeAssistantError("No photo with a face yet. Wait for the next visitor.")
        enrolled = await async_enroll_file(self.hass, name, item["path"])
        rt.candidates.mark_named(item["path"], name)
        count = (enrolled or {}).get(name)
        persistent_notification.async_create(
            self.hass,
            f"Saved this face as **{name}**" + (f" ({count} photos of {name} now)." if count else "."),
            title="Qubo: face taught",
            notification_id=f"{DOMAIN}_teach_face",
        )

    async def _typed_name(self, rt: Any) -> str:
        """The name box saves when it loses focus; a quick button press can arrive first, so wait briefly."""
        reg = er.async_get(self.hass)
        text_id = reg.async_get_entity_id("text", DOMAIN, f"{self._uuid}_name_for_photo")
        for _ in range(10):
            name = rt.pending_name.get(self._uuid, "")
            if not name and text_id and (st := self.hass.states.get(text_id)):
                name = st.state if st.state not in ("unknown", "unavailable") else ""
            if name.strip():
                return name.strip()
            await asyncio.sleep(0.2)
        return ""
