"""examples/deskbuddy_live.yaml loaded into Home Assistant, with DeskBuddy and the camera mocked."""
from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs

import pytest
import yaml

from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "deskbuddy_live.yaml"
RING = "binary_sensor.video_doorbell_pro_1_ring"
IMAGE = "image.video_doorbell_pro_1_last_visitor"
BASE = "http://192.0.2.10:8123"
PICTURE = "/api/image_proxy/image.video_doorbell_pro_1_last_visitor?token=t&state=1"
PHOTO = {"url": BASE + PICTURE, "secs": 80}  # 60 of video, then the photo for at least 20
LIVE = {"live": BASE + "/api/qubo_doorbell/live/abc", "secs": 80}


@pytest.fixture
async def desk(hass: HomeAssistant):
    """Returns a function that loads the example; calls are recorded in order."""
    example = yaml.safe_load(EXAMPLE.read_text())
    calls: list = []
    hass.states.async_set(RING, "off")
    hass.states.async_set(IMAGE, "2026-01-01T00:00:00", {"entity_picture": PICTURE})

    async def load(
        live_error: Exception | None = None, video: bool = True, delay: float = 0, during=None, timeouts=None
    ):
        async def rest(call):
            calls.append(dict(call.data))

        async def start_live(call):
            calls.append(("start_live", dict(call.data)))
            if during:
                during()
            await asyncio.sleep(delay)
            if live_error:
                raise live_error
            return {"path": "/api/qubo_doorbell/live/abc", "expires_in": 60, "seconds": 60}

        hass.services.async_register("rest_command", "deskbuddy_doorbell", rest)
        if live_error != "missing":
            hass.services.async_register(
                "qubo_doorbell", "start_live", start_live, supports_response=SupportsResponse.ONLY
            )
        automation = example["automation"]
        if timeouts is not None:  # the same automation, with its two waits cut short
            branches = automation[0]["actions"][2]["parallel"]
            branches[1]["sequence"][0]["timeout"] = branches[2]["sequence"][0]["timeout"] = timeouts
        automation[0]["variables"]["video_on_ring"] = video
        assert await async_setup_component(hass, "automation", {"automation": automation})
        assert await async_setup_component(hass, "script", {"script": example["script"]})
        await hass.async_block_till_done()
        assert hass.states.get("automation.deskbuddy_show_who_is_at_the_door").state == "on"
        return calls

    yield load
    await hass.services.async_call("automation", "turn_off", {"entity_id": "all"}, blocking=True)
    await hass.async_block_till_done()


async def settle(hass):
    for _ in range(20):
        await asyncio.sleep(0.02)


def photo_arrives(hass):
    hass.states.async_set(IMAGE, "2026-01-01T00:01:00", {"entity_picture": PICTURE})


def name_arrives(hass, names=("Priya",)):
    hass.bus.async_fire("qubo_doorbell_capture", {"qubo_kind": "ring", "names": list(names)})


async def press(hass):
    hass.states.async_set(RING, "on")
    await settle(hass)


async def test_order(hass, desk):
    calls = await desk()
    await press(hass)
    assert calls == [{"ring": 1}, ("start_live", {"seconds": 60}), LIVE]
    photo_arrives(hass)
    await settle(hass)
    name_arrives(hass, ["Priya", "Ravi"])
    await hass.async_block_till_done()
    assert calls[3:] == [PHOTO, {"title": "Priya, Ravi"}]


async def test_photo_while_video_is_starting_is_not_missed(hass, desk):
    calls = await desk(delay=0.3, during=lambda: photo_arrives(hass))
    await press(hass)
    name_arrives(hass)
    await hass.async_block_till_done()
    assert calls[0] == {"ring": 1} and PHOTO in calls and LIVE in calls and {"title": "Priya"} in calls


@pytest.mark.parametrize(
    "error", [HomeAssistantError("no"), ServiceValidationError("no"), RuntimeError("bug"), "missing"]
)
async def test_video_failure_leaves_the_photo(hass, desk, error):
    calls = await desk(live_error=error)
    await press(hass)
    photo_arrives(hass)
    await settle(hass)
    name_arrives(hass)
    await hass.async_block_till_done()
    assert [c for c in calls if isinstance(c, dict)] == [{"ring": 1}, PHOTO, {"title": "Priya"}]


async def test_video_off_is_photo_only(hass, desk):
    calls = await desk(video=False)
    await press(hass)
    photo_arrives(hass)
    await settle(hass)
    name_arrives(hass, [])
    await hass.async_block_till_done()
    assert calls == [{"ring": 1}, {**PHOTO, "secs": ""}]  # the usual photo time


async def test_no_new_photo(hass, desk):
    calls = await desk(timeouts=1)
    await press(hass)
    await asyncio.sleep(1.5)
    await hass.async_block_till_done()
    assert calls == [{"ring": 1}, ("start_live", {"seconds": 60}), LIVE]
    assert hass.states.get("automation.deskbuddy_show_who_is_at_the_door").attributes["current"] == 0


async def test_script(hass, desk):
    calls = await desk()
    await hass.services.async_call("script", "deskbuddy_show_live_doorbell", {"seconds": 30}, blocking=True)
    assert calls == [
        ("start_live", {"seconds": 30}),
        {"title": "Front door", "live": LIVE["live"], "secs": 30},
    ]


async def test_rest_command_form(hass, aioclient_mock):
    example = yaml.safe_load(EXAMPLE.read_text())
    aioclient_mock.post("http://deskbuddy.local/api/doorbell")
    assert await async_setup_component(hass, "rest_command", {"rest_command": example["rest_command"]})
    for data in ({"ring": 1}, {"title": "Priya & Ravi", "url": BASE + PICTURE}, {"live": LIVE["live"], "secs": 60}):
        await hass.services.async_call("rest_command", "deskbuddy_doorbell", data, blocking=True)
    bodies = [{k: v[0] for k, v in parse_qs(c[2].decode()).items()} for c in aioclient_mock.mock_calls]
    assert bodies == [
        {"ring": "1"},
        {"ring": "0", "title": "Priya & Ravi", "url": BASE + PICTURE},
        {"ring": "0", "live": LIVE["live"], "secs": "60"},
    ]
    assert aioclient_mock.mock_calls[0][3]["Content-Type"] == "application/x-www-form-urlencoded"
