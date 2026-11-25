"""On-demand cloud video for Qubo cameras and doorbells."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import time
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import QuboEntity, is_camera_like

_LOGGER = logging.getLogger(__name__)
START_TIMEOUT = 25
STOP_TIMEOUT = 10
STARTUP_GRACE = 30


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Attach a live camera to each existing camera-like device."""
    runtime = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        QuboLiveCamera(entry.entry_id, device)
        for device in runtime.devices
        if is_camera_like(device) and hasattr(device, "start_stream")
    )


class QuboLiveCamera(QuboEntity, Camera):
    """Share one authenticated cloud stream through Home Assistant."""

    _attr_name = "Live stream"
    _attr_icon = "mdi:doorbell-video"
    _attr_supported_features = CameraEntityFeature.STREAM | CameraEntityFeature.ON_OFF

    def __init__(self, entry_id: str, device: Any) -> None:
        QuboEntity.__init__(self, entry_id, device)
        Camera.__init__(self)
        self._attr_unique_id = f"{self._uuid}_live_stream"
        self._stream_options = {"rtsp_transport": "tcp"}
        self._view_lock = asyncio.Lock()
        self._live_enabled = True
        self._starting = False
        self._cloud_session_open = False
        self._stream_requested_at = float("-inf")
        device._ha_live_camera = self

    @property
    def is_on(self) -> bool:
        return self._live_enabled

    @property
    def has_active_viewer(self) -> bool:
        """Reserve the cloud session while starting or serving video."""
        if self._starting:
            return True
        if self.stream is None:
            return False
        # Stream currently has no public running property. HA clears its worker
        # on idle. Keep the just-created stream while its first client starts it.
        worker = getattr(self.stream, "_thread", None)
        return bool(worker and worker.is_alive()) or (
            time.monotonic() - self._stream_requested_at < STARTUP_GRACE
        )

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Use the saved visitor photo; thumbnail polling must not start video."""
        path = Path(self.hass.config.path(DOMAIN, f"{self._uuid}_last_visitor.jpg"))

        def read() -> bytes | None:
            try:
                return path.read_bytes()
            except OSError:
                return None

        return await self.hass.async_add_executor_job(read)

    async def stream_source(self) -> str | None:
        """Mint an ephemeral URL only when Home Assistant requests live video."""
        if not self._live_enabled:
            return None
        motion = getattr(self._device, "_ha_motion_capture", None)
        if motion is not None and motion._busy:
            raise HomeAssistantError("Qubo motion capture is in progress; retry shortly.")
        self._starting = True
        try:
            async with asyncio.timeout(START_TIMEOUT):
                url = await self._device.start_stream(quality="high")
            if not url:
                raise HomeAssistantError("Qubo did not return a live stream.")
            self._cloud_session_open = True
            self._stream_requested_at = time.monotonic()
            return str(url)
        except Exception as err:  # noqa: BLE001
            # Exceptions can contain signed URLs. Only log the exception type.
            _LOGGER.warning("Qubo live stream could not start (%s)", type(err).__name__)
            raise HomeAssistantError(
                "Could not start Qubo live video. Close the Qubo app and retry."
            ) from None
        finally:
            self._starting = False

    async def async_create_stream(self):
        """Reuse active video; refresh signed URLs after the idle worker stops."""
        async with self._view_lock:
            if not self._live_enabled:
                return None
            if self.stream is not None and not self.has_active_viewer:
                await self._async_stop_live()
            return await super().async_create_stream()

    async def _async_stop_live(self) -> None:
        """Stop the local consumer and attempt cloud session teardown."""
        if self.stream is not None:
            await self.stream.stop()
            self.stream = None
        if not self._cloud_session_open:
            return
        self._cloud_session_open = False
        try:
            async with asyncio.timeout(STOP_TIMEOUT):
                stopped = await self._device.stop_stream(quality="high")
            if not stopped:
                _LOGGER.debug("Qubo cloud stream stop was not acknowledged")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Qubo cloud stream stop was not acknowledged")

    async def async_turn_off(self) -> None:
        """Release live video and prevent new viewers until turned on."""
        self._live_enabled = False
        async with self._view_lock:
            await self._async_stop_live()
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        self._live_enabled = True
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Release resources on integration unload."""
        self._live_enabled = False
        async with self._view_lock:
            await self._async_stop_live()
        if getattr(self._device, "_ha_live_camera", None) is self:
            del self._device._ha_live_camera
        await super().async_will_remove_from_hass()
