"""Real Home Assistant, real ffmpeg, a fake doorbell (fake_doorbell.py) and a stubbed Qubo cloud.

    uv venv -p 3.14 .venv && uv pip install -p .venv pytest-homeassistant-custom-component pytest-xdist 'qubopy[mqtt]==0.2.0' Pillow
    .venv/bin/pytest -n 8 tests
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from fake_doorbell import FakeDoorbell  # noqa: E402

from custom_components.qubo_doorbell import live, motion, stream  # noqa: E402
from custom_components.qubo_doorbell.const import DOMAIN  # noqa: E402

UUID = "cam-1"
OPTIONS = {
    "history_enabled": True,
    "motion_snapshots": True,
    "video_enabled": True,
    "video_seconds": 6,
    "video_skip_still": False,
    "motion_cooldown": 10,
}


@pytest.fixture(autouse=True, scope="session")
def mock_bluetooth_adapters():
    """The plugin's own version patches names newer Bluetooth libraries no longer have."""
    yield


@pytest.fixture(autouse=True)
def mock_bluetooth():
    """Nothing here uses Bluetooth; the plugin's fixture needs hardware libraries."""


@pytest.fixture
def enable_bluetooth():
    yield


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """The ring/motion sensors' 15 s off-timer outlives a test (ffmpeg processes are checked below)."""
    return True


class FakeDevice:
    def __init__(self, doorbell: FakeDoorbell) -> None:
        self.doorbell = doorbell
        self.info = SimpleNamespace(uuid=UUID, name="Front", model="HCD04C", device_type="VDB", unit_uuid="unit-1")
        self.unit_id, self.device_id = "unit-1", UUID
        self.faults: list[dict] = []  # for the next openings, in order
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.fail_start = False

    async def start_stream(self, quality: str = "high"):
        self.started.append(quality)
        await asyncio.sleep(0.05)
        if self.fail_start:
            raise RuntimeError("cloud said no to rtsps://secret.example/token=abc")
        faults = self.faults.pop(0) if self.faults else {}
        return self.doorbell.url(quality, **faults)

    async def stop_stream(self, app_session_id=None, quality: str = "low"):
        self.stopped.append(quality)
        return True


class Rig:
    def __init__(self, hass, entry, device, doorbell, emit, media: Path, tmp: Path) -> None:
        self.hass, self.entry, self.device, self.doorbell = hass, entry, device, doorbell
        self._emit, self.media, self.tmp = emit, media, tmp

    @property
    def rt(self):
        return self.hass.data[DOMAIN][self.entry.entry_id]

    @property
    def owner(self):
        return self.rt.owners[UUID]

    def event(self, service: str, name: str, **params) -> None:
        self._emit(SimpleNamespace(
            device_uuid=UUID, service=service, event_name=name, operation_state=None,
            parameters=params, timestamp=0,
        ))

    def motion(self) -> None:
        self.event("recordingControl", "stateChanged", cause="MOTION_DETECTED")

    async def start_live(self, **data) -> dict:
        return await self.hass.services.async_call(
            DOMAIN, "start_live", data, blocking=True, return_response=True
        )

    async def until(self, check, timeout: float = 30, what: str = "") -> None:
        end = time.monotonic() + timeout
        while not check():
            assert time.monotonic() < end, f"timed out waiting for {what}"
            await asyncio.sleep(0.05)

    def saved(self, ext: str) -> list[Path]:
        return sorted(self.media.rglob(f"*.{ext}"))

    async def capture_done(self) -> None:
        cap = self.rt.captures[0]
        await self.until(lambda: cap._task is not None and cap._task.done(), 60, "motion capture")


def ffmpeg_pids() -> set[int]:
    """ffmpeg processes started by this test process."""
    import os

    pids = set()
    for p in Path("/proc").iterdir():
        try:
            if p.name.isdigit():
                stat = (p / "stat").read_text()
                name, rest = stat[stat.index("(") + 1:stat.rindex(")")], stat[stat.rindex(")") + 2:].split()
                if name.startswith("ffmpeg") and int(rest[1]) == os.getpid() and rest[0] != "Z":
                    pids.add(int(p.name))
        except OSError:
            pass
    return pids


@pytest.fixture
async def doorbell(socket_enabled):
    fake = FakeDoorbell()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def rig(hass: HomeAssistant, doorbell, tmp_path, hass_client_no_auth, monkeypatch):
    device = FakeDevice(doorbell)
    listeners: list = []

    class Auth:
        def __init__(self, **_kw):
            pass

        async def login_with_email(self, *_a, **_kw):
            return SimpleNamespace(user_uuid="u")

        async def get_valid_access_token(self):
            return "t"

    class Client:
        def __init__(self, *_a, **_kw):
            pass

        async def get_all_devices(self):
            return [device]

    class Listener:
        is_running = subscribed = True

        def __init__(self, *_a, **_kw):
            pass

        def add_event_listener(self, cb):
            listeners.append(cb)

        async def start(self):
            pass

        async def stop(self):
            pass

    media = tmp_path / "media"
    hass.config.media_dirs = {"local": str(media)}
    hass.config.config_dir = str(tmp_path / "config")
    hass.config.components.add("frontend")
    assert await async_setup_component(hass, "http", {})

    async def _no_card(*_a):
        pass

    with (
        patch("custom_components.qubo_doorbell.QuboAuth", Auth),
        patch("custom_components.qubo_doorbell.QuboClient", Client),
        patch("custom_components.qubo_doorbell.QuboMqttListener", Listener),
        patch("custom_components.qubo_doorbell.async_register_card", _no_card),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, data={"email": "a@b.c", "password": "x", "device_id": "d"}, options=OPTIONS
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        rig = Rig(hass, entry, device, doorbell, lambda ev: listeners[-1](ev), media, tmp_path)
        rig.client = await hass_client_no_auth()
        yield rig
        if entry.state.recoverable:
            await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert not ffmpeg_pids(), "ffmpeg left running"
