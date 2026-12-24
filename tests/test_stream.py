"""The shared stream, motion capture and the live view, end to end."""
from __future__ import annotations

import asyncio
import io
import json
import logging
from pathlib import Path
import time

from PIL import Image
import pytest

from custom_components.qubo_doorbell import live, motion, stream
from custom_components.qubo_doorbell.const import DOMAIN

from conftest import ffmpeg_pids


class Viewer:
    """Reads the multipart view in the background and keeps every frame with its arrival time."""

    def __init__(self, rig, path: str) -> None:
        self.frames: list[tuple[float, bytes]] = []
        self.status = 0
        self.preamble = b""
        self.headers: dict = {}
        self.began = time.monotonic()
        self.task = asyncio.create_task(self._read(rig, path))

    async def _read(self, rig, path: str) -> None:
        async with rig.client.get(path) as resp:
            self.status, self.headers = resp.status, resp.headers
            if resp.status != 200:
                return
            body = resp.content
            while line := await body.readline():
                if not self.frames:
                    self.preamble += line
                if line != b"--frame\r\n":
                    continue
                head = {}
                while (h := await body.readline()) != b"\r\n":
                    key, value = h.decode().split(":", 1)
                    head[key.lower()] = value.strip()
                assert head["content-type"] == "image/jpeg"
                data = await body.readexactly(int(head["content-length"]))
                self.frames.append((time.monotonic() - self.began, data))

    async def done(self, timeout: float = 30) -> None:
        await asyncio.wait_for(self.task, timeout)

    async def leave(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def probe(path: Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE,
    )
    out = json.loads((await proc.communicate())[0])
    streams = {s["codec_type"]: s for s in out["streams"]}
    return {"duration": float(out["format"]["duration"]), **streams}


def size_of(jpg: Path | bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(jpg) if isinstance(jpg, bytes) else jpg).size


def faststart(mp4: Path) -> bool:
    data = mp4.read_bytes()
    return 0 < data.find(b"moov") < data.find(b"mdat")


async def stream_closed(rig) -> None:
    await rig.until(
        lambda: not rig.owner.is_open and len(rig.device.stopped) == len(rig.device.started)
        and not ffmpeg_pids() and not rig.doorbell.playing,
        15, "the stream to close",
    )


async def v060_capture(url: str, seconds: int, jpg: Path, mp4: Path) -> None:
    """The ffmpeg command of v0.6.0, straight from the stream."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-rtsp_transport", "tcp", "-i", url,
        "-map", "0:v:0", "-frames:v", "1", "-q:v", "4", "-update", "1", "-f", "image2", "-c:v", "mjpeg", str(jpg),
        "-map", "0:v:0", "-map", "0:a:0?", "-t", str(seconds),
        "-c:v", "copy", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", "-f", "mp4", str(mp4),
    )
    assert await proc.wait() == 0


async def test_motion_clip_is_like_before(rig, tmp_path):
    await v060_capture(rig.doorbell.url("high"), 6, tmp_path / "old.jpg", tmp_path / "old.mp4")
    events = []
    rig.hass.bus.async_listen("qubo_doorbell_capture", events.append)
    rig.motion()
    await rig.capture_done()
    await rig.hass.async_block_till_done()
    [jpg], [mp4] = rig.saved("jpg"), rig.saved("mp4")
    assert jpg.name.endswith("motion.jpg") and mp4.name.endswith("motion.mp4")
    assert jpg.read_bytes() == (tmp_path / "old.jpg").read_bytes()  # the buffered first frame
    old, new = await probe(tmp_path / "old.mp4"), await probe(mp4)
    assert new["duration"] == pytest.approx(old["duration"], abs=0.2)
    for key in ("codec_name", "width", "height", "nb_read_frames"):
        assert new["video"][key] == old["video"][key], key
    for key in ("codec_name", "sample_rate", "channels"):
        assert new["audio"][key] == old["audio"][key], key
    assert faststart(mp4)
    assert events[0].data["qubo_kind"] == "motion" and events[0].data["clip"]
    assert rig.device.started == ["high"]
    await stream_closed(rig)
    assert rig.device.stopped == ["high"]


@pytest.mark.parametrize("joins_live", [False, True])
async def test_clip_keeps_the_sound_before_the_first_picture(rig, tmp_path, joins_live):
    """ffmpeg passes the first picture on late; the sound it sends before that is part of the clip."""
    await v060_capture(rig.doorbell.url("high", gap=3, sound=1), 6, tmp_path / "old.jpg", tmp_path / "old.mp4")
    rig.device.faults = [{"gap": 3, "sound": 1}]
    if joins_live:
        await rig.start_live(quality="high")
    rig.motion()
    await rig.capture_done()
    await rig.hass.async_block_till_done()
    old, new = await probe(tmp_path / "old.mp4"), await probe(rig.saved("mp4")[0])
    assert float(new["audio"]["start_time"]) < 0.2
    assert int(new["audio"]["nb_read_frames"]) >= int(old["audio"]["nb_read_frames"]) - 3
    assert new["duration"] == pytest.approx(old["duration"], abs=0.2)


async def test_photo_only(rig):
    rig.hass.config_entries.async_update_entry(rig.entry, options={**rig.entry.options, "video_enabled": False})
    await rig.hass.async_block_till_done()
    rig.motion()
    await rig.capture_done()
    [jpg] = rig.saved("jpg")
    assert size_of(jpg) == (1312, 2304) and not rig.saved("mp4")
    await stream_closed(rig)


async def test_still_clip_is_discarded(rig, monkeypatch):
    rig.hass.config_entries.async_update_entry(rig.entry, options={**rig.entry.options, "video_skip_still": True})
    await rig.hass.async_block_till_done()
    monkeypatch.setattr(motion.clipcheck, "KEEP_PERCENT", 101)
    rig.motion()
    await rig.capture_done()
    assert len(rig.saved("jpg")) == 1 and not rig.saved("mp4")


async def test_live_only(rig):
    began = time.monotonic()
    video = await rig.start_live(seconds=6)
    assert time.monotonic() - began < 0.5
    assert video["path"].startswith("/api/qubo_doorbell/live/") and video["expires_in"] == video["seconds"] == 6
    viewer = Viewer(rig, video["path"])
    await viewer.done()
    assert viewer.headers["Content-Type"] == "multipart/x-mixed-replace; boundary=frame"
    assert viewer.preamble.startswith(b"\r\n\r\n")  # CRLF at once and again while waiting
    first = viewer.frames[0][0]
    print(f"cold start (1.5 s gap): first picture after {first:.2f} s")
    assert first < 5 and len(viewer.frames) > 20
    jpg = viewer.frames[-1][1]
    assert size_of(jpg) == (172, 252) and b"\xff\xc0" in jpg and b"\xff\xc2" not in jpg  # baseline
    assert Image.open(io.BytesIO(jpg)).layer[0][1:3] == (2, 2)  # 4:2:0
    steady = [b - a for (a, _), (b, _) in zip(viewer.frames[5:], viewer.frames[6:])]
    assert 0.08 < sum(steady) / len(steady) < 0.14
    assert rig.device.started == ["low"]
    assert (await rig.client.get(video["path"])).status == 404
    await stream_closed(rig)
    assert rig.device.stopped == ["low"]


async def test_size_and_quality_fields(rig):
    video = await rig.start_live(seconds=5, width=240, height=240, jpeg_quality=40, quality="high")
    viewer = Viewer(rig, video["path"])
    await viewer.done()
    assert size_of(viewer.frames[-1][1]) == (240, 240) and rig.device.started == ["high"]


async def test_live_joins_a_clip(rig):
    rig.motion()
    await asyncio.sleep(4)
    video = await rig.start_live(seconds=6, quality="low")
    viewer = Viewer(rig, video["path"])
    await viewer.done()
    await rig.capture_done()
    print(f"late join: first picture after {viewer.frames[0][0]:.2f} s")
    assert viewer.frames[0][0] < 1.5 and len(viewer.frames) > 35
    assert (await probe(rig.saved("mp4")[0]))["duration"] == pytest.approx(6, abs=0.3)
    assert rig.device.started == ["high"]  # shared, at the quality already open
    await stream_closed(rig)
    assert rig.device.stopped == ["high"]


async def test_motion_and_ring_during_live(rig):
    video = await rig.start_live(seconds=13)
    viewer = Viewer(rig, video["path"])
    await rig.until(lambda: viewer.frames, what="video")
    rig.event("streamControl", "stateChanged")  # caused by our own stream: not a viewer
    rig.motion()
    await asyncio.sleep(1)
    rig.event("doorbell", "doorbellPressed")
    rig.event("call", "incomingCall")
    await rig.capture_done()
    await viewer.done()
    [mp4] = rig.saved("mp4")
    info = await probe(mp4)
    assert info["video"]["width"] == 480 and info["duration"] == pytest.approx(6, abs=0.4)
    assert size_of(rig.saved("jpg")[0]) == (480, 640)
    assert len(viewer.frames) > 90 and rig.device.started == ["low"]
    await stream_closed(rig)


async def test_app_viewer_is_still_noticed(rig, monkeypatch):
    rig.event("p2pStreaming", "stateChanged")
    rig.motion()
    assert rig.rt.captures[0]._task is None and not rig.device.started


@pytest.mark.parametrize("cause", ["closed", "error event", "frozen"])
async def test_early_failure_is_not_reopened(rig, monkeypatch, cause):
    monkeypatch.setattr(stream, "STALL_TIMEOUT", 2.5)
    rig.device.faults = [{"die": 4} if cause == "closed" else {"freeze": 4} if cause == "frozen" else {}]
    video = await rig.start_live(seconds=60)
    viewer = Viewer(rig, video["path"])
    await rig.until(lambda: viewer.frames, what="video")
    if cause == "error event":
        rig.event("streamControl", "error")
    await viewer.done(12)
    assert (await rig.client.get(video["path"])).status == 404
    await stream_closed(rig)
    assert rig.device.started == ["low"] and rig.device.stopped == ["low"]
    rig.motion()  # whoever took the stream is left alone
    assert rig.rt.captures[0]._task is None


@pytest.mark.parametrize("cause", ["closed", "error event", "frozen"])
async def test_long_session_is_renewed(rig, monkeypatch, cause):
    monkeypatch.setattr(stream, "RENEW_AFTER", 3)
    monkeypatch.setattr(stream, "STALL_TIMEOUT", 2.5)
    rig.device.faults = [{"die": 5} if cause == "closed" else {"freeze": 5} if cause == "frozen" else {}]
    video = await rig.start_live(seconds=18)
    viewer = Viewer(rig, video["path"])
    if cause == "error event":
        await asyncio.sleep(5)
        rig.event("streamControl", "error")
    await rig.until(lambda: len(rig.device.started) == 2, what="renewal")
    renewed = time.monotonic() - viewer.began
    await viewer.done()
    assert sum(1 for t, _ in viewer.frames if t > renewed + 1) > 40, "video goes on"
    await stream_closed(rig)
    assert rig.device.started == ["low", "low"] and rig.device.stopped == ["low", "low"]


async def test_stream_that_cannot_start(rig, caplog):
    rig.device.fail_start = True
    video = await rig.start_live(seconds=30)
    viewer = Viewer(rig, video["path"])
    await viewer.done(10)
    assert not viewer.frames
    rig.motion()
    await rig.capture_done()
    assert not rig.saved("jpg") and not rig.saved("mp4") and not rig.rt.captures[0]._busy
    assert "stream did not deliver" in caplog.text and "secret.example" not in caplog.text
    await rig.until(lambda: not rig.owner.is_open and not ffmpeg_pids(), 10, "the stream to close")
    assert rig.device.stopped == []  # nothing was opened


async def test_nothing_arrives(rig, monkeypatch, caplog):
    monkeypatch.setattr(stream, "START_TIMEOUT", 2)
    rig.device.faults = [{"freeze": 0}]
    rig.motion()
    await rig.capture_done()
    assert "nothing arrived within 2s" in caplog.text and not rig.saved("mp4")
    await stream_closed(rig)


async def test_sharing_failure_only_warns(rig, monkeypatch, caplog):
    def broken(_quality):
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.owner, "subscribe", broken)
    rig.motion()
    await rig.capture_done()
    assert "motion capture failed" in caplog.text and not rig.rt.captures[0]._busy


async def test_stream_links_are_not_logged(rig, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.qubo_doorbell")
    rig.device.faults = [{"die": 3}]
    viewer = Viewer(rig, (await rig.start_live(seconds=8))["path"])
    await viewer.done()
    assert not [r for r in caplog.records if r.name.startswith("custom_components") and "rtsp:" in r.getMessage()]


async def test_nobody_connects(rig, monkeypatch):
    monkeypatch.setattr(live, "CONNECT_TIMEOUT", 2)
    video = await rig.start_live(seconds=60)
    await asyncio.sleep(3)
    assert (await rig.client.get(video["path"])).status == 404
    await stream_closed(rig)


async def test_viewers(rig, monkeypatch):
    monkeypatch.setattr(live, "GONE_TIMEOUT", 2)
    video = await rig.start_live(seconds=60)
    assert (await rig.client.get(video["path"][:-1] + "x")).status == 404
    assert (await rig.client.get("/api/qubo_doorbell/live/nothing")).status == 404
    first = Viewer(rig, video["path"])
    await rig.until(lambda: first.frames, what="video")
    second = Viewer(rig, video["path"])  # a reconnect replaces the old connection
    await first.done(5)
    await rig.until(lambda: len(second.frames) > 5, what="second viewer")
    await second.leave()
    await asyncio.sleep(0.5)
    third = Viewer(rig, video["path"])  # back in time: the session lives on
    await rig.until(lambda: len(third.frames) > 25, what="third viewer")
    await third.leave()
    await asyncio.sleep(3.5)
    assert (await rig.client.get(video["path"])).status == 404
    await stream_closed(rig)


async def test_new_live_session_replaces_the_old(rig):
    one = await rig.start_live(seconds=30)
    viewer = Viewer(rig, one["path"])
    await rig.until(lambda: viewer.frames, what="video")
    two = await rig.start_live(seconds=5)
    await viewer.done(5)
    assert (await rig.client.get(one["path"])).status == 404
    newer = Viewer(rig, two["path"])
    await newer.done()
    assert newer.frames and newer.frames[0][0] < 1.5 and rig.device.started == ["low"]


async def test_choosing_the_doorbell(rig):
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import entity_registry as er

    device_id = er.async_get(rig.hass).async_get("image.front_last_visitor").device_id
    assert (await rig.start_live(device=device_id, seconds=5))["path"]
    with pytest.raises(ServiceValidationError):
        await rig.start_live(device="nope")


@pytest.mark.parametrize("what", ["unload", "stop"])
async def test_shutting_down_while_busy(rig, what):
    rig.motion()
    video = await rig.start_live(seconds=60)
    viewer = Viewer(rig, video["path"])
    await rig.until(lambda: viewer.frames, what="video")
    if what == "unload":
        assert await rig.hass.config_entries.async_unload(rig.entry.entry_id)
        assert not ffmpeg_pids() and rig.device.stopped == ["high"]
        assert not rig.saved("mp4"), "an abandoned capture saves nothing"
        assert not list((rig.tmp / "config" / DOMAIN / "tmp").glob("*"))
    else:
        rig.hass.bus.async_fire("homeassistant_stop")
    await viewer.done(5)


def test_slow_consumer_loses_data_up_to_a_keyframe(monkeypatch):
    monkeypatch.setattr(stream, "MAX_QUEUE_BYTES", 1000)
    sub = stream.Subscription(lambda _s: None)
    sub.waiting_keyframe = False
    for _ in range(5):
        sub.push(b"x" * 400)
    assert sub.waiting_keyframe and sub._size <= 1000 and sub.dropped


def test_splitter_finds_keyframes_across_reads(tmp_path):
    import subprocess

    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10", "-t", "7",
         "-c:v", "libx264", "-g", "30", "-sc_threshold", "0", "-f", "mpegts", str(tmp_path / "a.ts")], check=True)
    data = (tmp_path / "a.ts").read_bytes()
    splitter = stream.TsSplitter()
    pieces = [p for i in range(0, len(data), 1000) for p in splitter.feed(data[i:i + 1000])]
    assert b"".join(p for _, p in pieces) == data
    assert sum(k for k, _ in pieces) == 3 and splitter.pat[:1] == b"G" and splitter.pmt
