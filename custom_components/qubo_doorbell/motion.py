"""Motion photos.

Qubo motion/person alerts don't carry a downloadable photo (only a path on the
doorbell itself), so when one arrives this briefly joins the camera's live stream
(see stream.py), grabs a single frame and optionally a clip with its own ffmpeg,
and saves them into the snapshot history.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import (
    CONF_HISTORY_ENABLED,
    CONF_MOTION_COOLDOWN,
    CONF_MOTION_SNAPSHOTS,
    CONF_VIDEO_ENABLED,
    CONF_VIDEO_SECONDS,
    CONF_VIDEO_SKIP_STILL,
    CONF_VISION_SKIP_EMPTY,
    CONF_VISION_URL,
    DEFAULT_HISTORY_ENABLED,
    DEFAULT_MOTION_COOLDOWN,
    DEFAULT_MOTION_SNAPSHOTS,
    DEFAULT_VIDEO_ENABLED,
    DEFAULT_VIDEO_SECONDS,
    DEFAULT_VIDEO_SKIP_STILL,
    DEFAULT_VISION_SKIP_EMPTY,
    DOMAIN,
    MOTION_CAUSES,
    RING_SNAPSHOT_WINDOW,
    VIEWER_GRACE,
)
from . import clipcheck
from .history import async_save_clip_to_history, async_save_to_history
from .faces import announce
from .stream import StreamOwner, Subscription, feed, kill, redact
from .vision import async_analyze, label_for

_LOGGER = logging.getLogger(__name__)
GRAB_TIMEOUT = 25
MAX_FRAME_BYTES = 5 * 1024 * 1024
# Slack on top of the stream's own start timeout (a previous stream may still be closing).
CLOSE_WAIT = 10


async def _run_ffmpeg(
    args: list[str], stdout: int, timeout: float, sub: Subscription | None = None
) -> tuple[int, bytes, bytes, int] | None:
    """Run ffmpeg; returns (returncode, stdout, stderr, bytes fed), or None on timeout.

    With a subscription, the live stream is fed to its stdin. The process is killed
    on timeout *and* on cancellation (HA stop, entry unload).
    """
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE if sub else None, stdout=stdout, stderr=asyncio.subprocess.PIPE
    )
    feeder = asyncio.create_task(feed(sub, proc)) if sub else None

    async def _read(stream: asyncio.StreamReader | None) -> bytes:
        return await stream.read() if stream else b""

    try:
        async with asyncio.timeout(timeout):
            out, err = await asyncio.gather(_read(proc.stdout), _read(proc.stderr))
            await proc.wait()
    except TimeoutError:
        return None
    finally:
        await kill(proc)
        fed = 0
        if feeder:
            if not feeder.done():
                feeder.cancel()
            result = (await asyncio.gather(feeder, return_exceptions=True))[0]
            fed = result if isinstance(result, int) else 1
    return proc.returncode, out, err, fed


def _from_stream() -> list[str]:
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "mpegts", "-i", "pipe:0"]


async def _grab_frame(sub: Subscription) -> bytes | None:
    res = await _run_ffmpeg(
        _from_stream()
        + ["-frames:v", "1", "-q:v", "4", "-update", "1", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
        asyncio.subprocess.PIPE,
        GRAB_TIMEOUT + CLOSE_WAIT,
        sub,
    )
    if res is None or (sub.ended and not res[3]):
        _LOGGER.warning("Qubo motion photo: stream did not deliver a frame within %ss", GRAB_TIMEOUT)
        return None
    rc, data, err, _fed = res
    if rc != 0 or data[:3] != b"\xff\xd8\xff" or len(data) > MAX_FRAME_BYTES:
        _LOGGER.warning(
            "Qubo motion photo: ffmpeg failed (rc=%s, %d bytes): %s",
            rc, len(data), redact(err.decode(errors="replace"))[-300:],
        )
        return None
    return data


def _read_and_remove(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            data = f.read()
        os.remove(path)
    except OSError:
        return None
    return data


def _cleanup(*paths: str) -> None:
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


async def _record(sub: Subscription, seconds: int, jpg: str | None, mp4: str) -> bool:
    """Record a clip (video and AAC copied as they are) and optionally the first frame as JPEG."""
    args = _from_stream()
    if jpg:
        args += ["-map", "0:v:0", "-frames:v", "1", "-q:v", "4", "-update", "1", "-f", "image2", "-c:v", "mjpeg", jpg]
    args += [
        "-map", "0:v:0", "-map", "0:a:0?", "-t", str(seconds),
        "-c", "copy", "-bsf:a", "aac_adtstoasc",
        "-movflags", "+faststart", "-f", "mp4", mp4,
    ]
    res = await _run_ffmpeg(args, asyncio.subprocess.DEVNULL, seconds + GRAB_TIMEOUT + CLOSE_WAIT, sub)
    if res is None:
        _LOGGER.warning("Qubo motion clip: recording did not finish in time")
        return False
    rc, _out, err, fed = res
    if not fed:
        _LOGGER.warning("Qubo motion clip: stream did not deliver anything")
        return False
    if rc != 0:
        _LOGGER.warning(
            "Qubo motion clip: ffmpeg failed (rc=%s): %s",
            rc, redact(err.decode(errors="replace"))[-300:],
        )
        return False
    return True


class MotionCapture:
    """Listens to one camera's events and saves a frame on motion/person alerts."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, device: Any, owner: StreamOwner) -> None:
        self.hass = hass
        self.entry = entry
        self.device = device
        self.owner = owner
        self.uuid = device.info.uuid
        self._last_ring = 0.0
        self._last_viewer = 0.0
        self._last_grab = 0.0
        self._busy = False
        self._task: asyncio.Task | None = None

    @callback
    def handle(self, data: dict[str, Any]) -> None:
        if data["device_uuid"] != self.uuid:
            return
        now = time.monotonic()
        svc, ev = data.get("service"), data.get("event_name")
        params = data.get("parameters") or {}
        if svc == "doorbell" or (svc == "call" and ev == "incomingCall"):
            self._last_ring = now  # ring photos come from Qubo itself
            return
        ours = self._busy or self.owner.caused_recent_events()
        if svc in ("p2pStreaming", "streamControl") and not ours:
            self._last_viewer = now  # someone is watching in the Qubo app
            return
        if svc != "recordingControl" or ev != "stateChanged":
            return
        kind = MOTION_CAUSES.get(str(params.get("cause", "")).upper())
        if not kind or params.get("record", "start") != "start":
            return
        opts = self.entry.options
        if not opts.get(CONF_HISTORY_ENABLED, DEFAULT_HISTORY_ENABLED):
            return
        want_photo = opts.get(CONF_MOTION_SNAPSHOTS, DEFAULT_MOTION_SNAPSHOTS)
        want_video = opts.get(CONF_VIDEO_ENABLED, DEFAULT_VIDEO_ENABLED)
        if not (want_photo or want_video):
            return
        cooldown = int(opts.get(CONF_MOTION_COOLDOWN, DEFAULT_MOTION_COOLDOWN))
        if self._busy or now - self._last_grab < cooldown:
            return
        if now - self._last_ring < RING_SNAPSHOT_WINDOW or now - self._last_viewer < VIEWER_GRACE or self.owner.gave_way():
            return
        self._busy = True
        self._last_grab = now
        seconds = int(opts.get(CONF_VIDEO_SECONDS, DEFAULT_VIDEO_SECONDS)) if want_video else 0
        # Entry-scoped so a reload/unload cancels an in-flight capture (and its ffmpeg).
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_capture(kind, want_photo, seconds), f"{DOMAIN} motion capture"
        )

    async def async_stop(self) -> None:
        """Abandon a capture in progress (unload), before its stream is taken away."""
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.wait([self._task], timeout=10)

    async def _async_clip_is_still(self, mp4: str) -> bool:
        """True only if the clip was checked and nothing moved. Any doubt keeps the clip."""
        res = await _run_ffmpeg(clipcheck.ffmpeg_args(mp4), asyncio.subprocess.PIPE, GRAB_TIMEOUT)
        if res is None or res[0] != 0 or not res[1]:
            _LOGGER.debug("Qubo clip motion check failed; keeping the clip")
            return False
        peak = await self.hass.async_add_executor_job(clipcheck.peak_change_percent, res[1])
        _LOGGER.debug("Qubo clip motion check: peak %.2f%% of pixels changed", peak)
        return peak < clipcheck.KEEP_PERCENT

    async def _async_capture(self, kind: str, want_photo: bool, seconds: int) -> None:
        when = dt_util.now()
        started = time.monotonic()
        photo: bytes | None = None
        tmp_dir = self.hass.config.path(DOMAIN, "tmp")
        stem = os.path.join(tmp_dir, f"{self.uuid}_{int(started * 1000)}")
        jpg, mp4 = (f"{stem}.jpg" if want_photo else None), f"{stem}.mp4"
        clip_ok = False
        clip_moved = False
        try:
            sub: Subscription | None = None
            try:
                # Joins an already open stream (live view), whatever its quality.
                sub = self.owner.subscribe("high", sound=bool(seconds))
                if seconds:
                    await self.hass.async_add_executor_job(lambda: os.makedirs(tmp_dir, exist_ok=True))
                    clip_ok = await _record(sub, seconds, jpg, mp4)
                    if jpg:
                        photo = await self.hass.async_add_executor_job(_read_and_remove, jpg)
                        if photo and photo[:3] != b"\xff\xd8\xff":
                            photo = None
                else:
                    photo = await _grab_frame(sub)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Qubo motion capture failed: %s", redact(f"{type(err).__name__}: {err}"))
            finally:
                if sub:
                    sub.close()
                self._busy = False
            _LOGGER.debug("Qubo %s capture finished in %.1fs", kind, time.monotonic() - started)
            opts = self.entry.options
            vision_url = (opts.get(CONF_VISION_URL) or "").strip()
            vis = await async_analyze(self.hass, vision_url, photo) if photo and vision_url else None
            label = label_for(vis, kind)
            nobody = vis is not None and not vis.get("person")
            photo_path = clip_path = None
            if photo and nobody and opts.get(CONF_VISION_SKIP_EMPTY, DEFAULT_VISION_SKIP_EMPTY):
                _LOGGER.info("Qubo %s photo not saved: no person in it", kind)
            elif photo:
                photo_path = await async_save_to_history(
                    self.hass, self.entry.entry_id, photo, "jpg", label, when
                )
            if clip_ok and opts.get(CONF_VIDEO_SKIP_STILL, DEFAULT_VIDEO_SKIP_STILL):
                if await self._async_clip_is_still(mp4):
                    _LOGGER.info("Qubo %s clip discarded: nothing moved once the stream was live", kind)
                    clip_ok = False
            if clip_ok:
                # The photo is frame 0; someone may still walk in later, so an empty photo
                # doesn't name the clip "nobody".
                clip_path = await async_save_clip_to_history(
                    self.hass, self.entry.entry_id, mp4, kind if nobody else label, when
                )
                clip_moved = bool(clip_path)
            announce(
                self.hass, self.entry.entry_id, self.uuid, self.device.info.name,
                kind, label, vis, when, photo_path, clip_path,
            )
        finally:
            # Runs on success, failure and cancellation, so no partial files pile up in tmp.
            if seconds and not clip_moved:
                await self.hass.async_add_executor_job(_cleanup, mp4, *([jpg] if jpg else []))
