"""Dependency-free regression tests using small HA boundary doubles.

These exercise our lifecycle and coordination logic, not HA's media pipeline.
Run: python -m unittest discover -s tests -v
"""
import asyncio
from enum import IntFlag
import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "qubo_doorbell"


class Features(IntFlag):
    ON_OFF = 1
    STREAM = 2


class Entity:
    def async_write_ha_state(self):
        pass

    async def async_will_remove_from_hass(self):
        pass


class Camera(Entity):
    def __init__(self):
        self.stream = None

    async def async_create_stream(self):
        if self.stream is None:
            # Use the HA method name, so misnaming it async_stream_source fails.
            source = await self.stream_source()
            if not source:
                return None
            self.stream = types.SimpleNamespace(_thread=None, stop=AsyncMock())
        return self.stream

    async def stream_source(self):
        return None


class HomeAssistantError(Exception):
    pass


def module(name, **attrs):
    result = types.ModuleType(name)
    result.__dict__.update(attrs)
    return result


def load_modules():
    package = "custom_components.qubo_doorbell"
    stubs = {
        "custom_components": module("custom_components", __path__=[]),
        package: module(package, __path__=[str(ROOT)]),
        "homeassistant": module("homeassistant", __path__=[]),
        "homeassistant.components": module("homeassistant.components", __path__=[]),
        "homeassistant.components.camera": module("camera", Camera=Camera, CameraEntityFeature=Features),
        "homeassistant.config_entries": module("config_entries", ConfigEntry=object),
        "homeassistant.core": module("core", HomeAssistant=object, callback=lambda fn: fn),
        "homeassistant.exceptions": module("exceptions", HomeAssistantError=HomeAssistantError),
        "homeassistant.helpers": module("helpers", __path__=[]),
        "homeassistant.helpers.entity": module("entity", Entity=Entity),
        "homeassistant.helpers.device_registry": module("device_registry", DeviceInfo=dict),
        "homeassistant.helpers.entity_platform": module("entity_platform", AddEntitiesCallback=object),
        "homeassistant.util": module("util", dt=types.SimpleNamespace()),
        f"{package}.history": module("history", async_save_clip_to_history=AsyncMock(), async_save_to_history=AsyncMock()),
    }
    loaded = {}
    with patch.dict(sys.modules, stubs):
        for name in ("const", "entity", "camera", "motion"):
            spec = importlib.util.spec_from_file_location(f"{package}.{name}", ROOT / f"{name}.py")
            obj = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = obj
            spec.loader.exec_module(obj)
            loaded[name] = obj
    return loaded


MODULES = load_modules()
camera = MODULES["camera"]
motion = MODULES["motion"]
const = MODULES["const"]


class CameraTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = types.SimpleNamespace(
            info=types.SimpleNamespace(uuid="test-device", name="Doorbell", model="HCD04C", device_type="doorbell"),
            start_stream=AsyncMock(return_value="rtsps://example.invalid/live?token=private"),
            stop_stream=AsyncMock(return_value=False),
        )
        self.camera = camera.QuboLiveCamera("test-entry", self.device)

    async def test_device_link_and_tcp_transport(self):
        self.assertEqual(self.camera._attr_unique_id, "test-device_live_stream")
        self.assertEqual(self.camera._attr_device_info["identifiers"], {("qubo_doorbell", "test-device")})
        self.assertEqual(self.camera._stream_options, {"rtsp_transport": "tcp"})
        self.device.start_stream.assert_not_awaited()

    async def test_initial_requests_share_stream_before_worker_starts(self):
        first, second = await asyncio.gather(self.camera.async_create_stream(), self.camera.async_create_stream())
        self.assertIs(first, second)
        self.device.start_stream.assert_awaited_once_with(quality="high")
        self.assertTrue(self.camera.has_active_viewer)

    async def test_running_worker_is_reused_after_startup_grace(self):
        first = await self.camera.async_create_stream()
        first._thread = Mock(is_alive=Mock(return_value=True))
        self.camera._stream_requested_at = float("-inf")
        self.assertIs(first, await self.camera.async_create_stream())
        self.device.start_stream.assert_awaited_once()

    async def test_idle_worker_gets_fresh_url(self):
        first = await self.camera.async_create_stream()
        self.camera._stream_requested_at = float("-inf")
        self.assertIsNot(first, await self.camera.async_create_stream())
        first.stop.assert_awaited_once()
        self.assertEqual(self.device.start_stream.await_count, 2)

    async def test_off_stops_consumer_and_on_allows_reconnect(self):
        first = await self.camera.async_create_stream()
        await self.camera.async_turn_off()
        first.stop.assert_awaited_once()
        self.device.stop_stream.assert_awaited_once_with(quality="high")
        self.assertFalse(self.camera.is_on)
        self.assertIsNone(await self.camera.async_create_stream())
        await self.camera.async_turn_on()
        self.assertIsNotNone(await self.camera.async_create_stream())
        self.assertEqual(self.device.start_stream.await_count, 2)

    async def test_error_does_not_expose_signed_url(self):
        self.device.start_stream.side_effect = RuntimeError("rtsps://example.invalid/?token=private")
        with self.assertLogs(camera._LOGGER, level="WARNING") as logs:
            with self.assertRaises(HomeAssistantError) as error:
                await self.camera.async_create_stream()
        self.assertNotIn("private", str(error.exception) + str(logs.output))
        self.assertFalse(self.camera.has_active_viewer)

    async def test_empty_url_is_rejected(self):
        self.device.start_stream.return_value = None
        with self.assertRaises(HomeAssistantError):
            await self.camera.async_create_stream()
        self.assertIsNone(self.camera.stream)

    async def test_cancelled_start_releases_reservation(self):
        self.device.start_stream.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.camera.async_create_stream()
        self.assertFalse(self.camera.has_active_viewer)

    async def test_thumbnail_reads_saved_photo_without_opening_video(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test-device_last_visitor.jpg"
            path.write_bytes(b"visitor-image")

            async def executor(fn):
                return fn()

            self.camera.hass = types.SimpleNamespace(
                config=types.SimpleNamespace(path=lambda *parts: str(path)),
                async_add_executor_job=executor,
            )
            self.assertEqual(await self.camera.async_camera_image(), b"visitor-image")
            path.unlink()
            self.assertIsNone(await self.camera.async_camera_image())
        self.device.start_stream.assert_not_awaited()

    async def test_unload_never_stops_an_unowned_motion_stream(self):
        await self.camera.async_will_remove_from_hass()
        self.device.stop_stream.assert_not_awaited()
        self.assertFalse(hasattr(self.device, "_ha_live_camera"))

    async def test_motion_capture_and_live_start_are_mutually_exclusive(self):
        entry = types.SimpleNamespace(options={const.CONF_HISTORY_ENABLED: True, const.CONF_MOTION_SNAPSHOTS: True})
        tasks = Mock(side_effect=lambda coro, *args: coro.close())
        capture = motion.MotionCapture(types.SimpleNamespace(async_create_background_task=tasks), entry, self.device)
        capture._last_grab = capture._last_ring = capture._last_viewer = float("-inf")
        event = {"device_uuid": "test-device", "service": "recordingControl", "event_name": "stateChanged", "parameters": {"cause": "MOTION_DETECTED"}}
        self.camera._starting = True
        capture.handle(event)
        tasks.assert_not_called()
        self.camera._starting = False
        capture.handle(event)
        tasks.assert_called_once()
        self.assertTrue(capture._busy)
        with self.assertRaises(HomeAssistantError):
            await self.camera.stream_source()
        self.device.start_stream.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
