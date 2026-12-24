"""Live view: the camera stream as Motion JPEG for small screens (e.g. an ESP32 with a display).

`qubo_doorbell.start_live` returns a short-lived, unguessable path. While that session lasts,
one viewer at a time can read multipart/x-mixed-replace JPEG frames from it without a Home
Assistant login. A converter ffmpeg, fed by the camera's StreamOwner, runs only meanwhile.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import socket
import time
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr

from .const import DOMAIN
from .stream import StreamOwner, feed, kill, redact

_LOGGER = logging.getLogger(__name__)

LIVE_PATH = f"/api/{DOMAIN}/live"
# End the session if nobody connects this soon, or once the viewer has been gone this long.
CONNECT_TIMEOUT = 15
GONE_TIMEOUT = 5
# While there is no new picture, send an empty line this often (the viewer gives up on silence).
KEEPALIVE = 1.0
WRITE_TIMEOUT = 5
SEND_BUFFER = 16 * 1024  # small, so a slow viewer doesn't get a queue of old frames
BOUNDARY = "frame"
MAX_FRAME_BYTES = 1024 * 1024
DATA_SESSIONS = f"{DOMAIN}_live"  # token -> LiveSession

START_LIVE_SCHEMA = vol.Schema(
    {
        vol.Optional("device"): cv.string,
        vol.Optional("seconds", default=60): vol.All(vol.Coerce(int), vol.Range(min=5, max=300)),
        vol.Optional("quality", default="low"): vol.In(["low", "high"]),
        vol.Optional("width", default=172): vol.All(vol.Coerce(int), vol.Range(min=16, max=640)),
        vol.Optional("height", default=252): vol.All(vol.Coerce(int), vol.Range(min=16, max=640)),
        vol.Optional("jpeg_quality", default=85): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
    }
)


def converter_args(width: int, height: int, jpeg_quality: int) -> list[str]:
    """MPEG-TS on stdin to cover-cropped baseline JPEGs (mpjpeg) on stdout, 10 fps at most."""
    qscale = round(2 + (100 - jpeg_quality) * 29 / 99)
    filters = (
        # Drop frames above 10 fps without ever repeating one (the start-up gap stays a gap).
        "select='isnan(prev_selected_t)+gte(t-prev_selected_t,0.095)+lt(t,prev_selected_t)',"
        "setpts=N/10/TB,"
        f"scale={width}:{height}:force_original_aspect_ratio=increase:out_range=pc,"
        f"crop={width}:{height},format=yuvj420p"
    )
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        # Two decoder threads cost 0.1 s of delay but keep up with 1312x2304 on a small computer;
        # the deblocking filter is skipped as it can't be seen at this size.
        "-threads", "2", "-skip_loop_filter", "all", "-analyzeduration", "500000", "-probesize", "500000",
        "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-vf", filters,
        "-c:v", "mjpeg", "-q:v", str(qscale), "-fps_mode", "passthrough",
        "-flush_packets", "1", "-f", "mpjpeg", "pipe:1",
    ]


class LiveSession:
    """One start_live call: a token, a converter and at most one viewer."""

    def __init__(
        self, hass: HomeAssistant, owner: StreamOwner, seconds: int, quality: str, args: list[str]
    ) -> None:
        self.hass = hass
        self.owner = owner
        self.token = secrets.token_urlsafe(24)
        self.args = args
        self.frame = b""
        self.seq = 0
        self.ended = False
        self.changed = asyncio.Event()  # replaced after every change
        self.viewer = 0  # number of the current viewer connection
        self._connected = False
        self._deadline = time.monotonic() + seconds
        self._alone_until = time.monotonic() + CONNECT_TIMEOUT
        self._task: asyncio.Task | None = None
        self._sessions: dict[str, LiveSession] = hass.data.setdefault(DATA_SESSIONS, {})
        self._sessions[self.token] = self
        # Join now, so the stream starts opening before the action has even returned.
        self.sub = owner.subscribe(quality)
        self._task = owner.entry.async_create_background_task(
            hass, self._run(), f"{DOMAIN} live view", eager_start=False
        )
        self._task.add_done_callback(lambda _t: self.end())

    def _notify(self) -> None:
        old, self.changed = self.changed, asyncio.Event()
        old.set()

    @callback
    def attach(self) -> int:
        self.viewer += 1
        self._connected = True
        self._notify()  # the previous viewer, if any, stops
        return self.viewer

    @callback
    def detach(self, viewer: int) -> None:
        if viewer == self.viewer:
            self._connected = False
            self._alone_until = time.monotonic() + GONE_TIMEOUT

    @callback
    def end(self) -> None:
        if self.ended:
            return
        self.ended = True
        self._sessions.pop(self.token, None)
        self.sub.close()
        self._notify()
        if self._task and not self._task.done() and self._task is not asyncio.current_task():
            self._task.cancel()

    async def async_wait_closed(self) -> None:
        if self._task:
            await asyncio.wait([self._task], timeout=5)

    async def _read_frames(self, out: asyncio.StreamReader) -> None:
        while True:
            length = 0
            while line := await out.readline():
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
                elif length and line == b"\r\n":
                    break
            if not line or not 0 < length <= MAX_FRAME_BYTES:
                return
            self.frame = await out.readexactly(length)
            self.seq += 1
            self._notify()

    async def _run(self) -> None:
        proc = None
        tasks: list[asyncio.Task] = []
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.args,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            reader = asyncio.create_task(self._read_frames(proc.stdout))
            tasks = [reader, asyncio.create_task(feed(self.sub, proc))]
            while not reader.done():
                now = time.monotonic()
                if now >= self._deadline or (not self._connected and now >= self._alone_until):
                    break
                await asyncio.wait([reader], timeout=0.2)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Qubo live view failed: %s", redact(f"{type(err).__name__}: {err}"))
        finally:
            for task in tasks:
                task.cancel()
            self.end()
            if proc:
                await kill(proc)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)


class QuboLiveView(HomeAssistantView):
    """The video itself. No login: the token in the path is the permission."""

    url = LIVE_PATH + "/{token}"
    name = f"api:{DOMAIN}:live"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        session: LiveSession | None = self.hass.data.get(DATA_SESSIONS, {}).get(token)
        if session is None or session.ended:
            return web.Response(status=404)
        response = web.StreamResponse(
            headers={
                "Content-Type": f"multipart/x-mixed-replace; boundary={BOUNDARY}",
                "Cache-Control": "no-store",
            }
        )
        response.force_close()
        viewer = session.attach()
        try:
            await response.prepare(request)
            transport = request.transport
            if transport is not None:
                if sock := transport.get_extra_info("socket"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
                transport.set_write_buffer_limits(high=0)
            await self._send(request, response, session, viewer)
            await response.write_eof()
        except (ConnectionError, RuntimeError):
            pass  # the viewer left
        except TimeoutError:
            if request.transport is not None:  # it stopped reading
                request.transport.abort()
        finally:
            session.detach(viewer)
        return response

    @staticmethod
    async def _send(
        request: web.Request, response: web.StreamResponse, session: LiveSession, viewer: int
    ) -> None:
        sent = 0
        data = b"\r\n"  # at once, so the headers go out; more follow as multipart preamble
        while True:
            async with asyncio.timeout(WRITE_TIMEOUT):
                await response.write(data)
                await request.writer.drain()
            changed = session.changed
            if request.transport is None or request.transport.is_closing() or session.viewer != viewer:
                return
            if session.seq == sent:
                if session.ended:
                    return
                try:
                    async with asyncio.timeout(KEEPALIVE):
                        await changed.wait()
                except TimeoutError:
                    data = b"\r\n"
                    continue
                if session.seq == sent:
                    if session.ended or session.viewer != viewer:
                        return
                    data = b""
                    continue
            sent, frame = session.seq, session.frame  # always the newest
            data = (
                f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode()
                + frame + b"\r\n"
            )


def _owner_for(hass: HomeAssistant, device: str | None) -> StreamOwner:
    owners: dict[str, StreamOwner] = {}
    for rt in hass.data.get(DOMAIN, {}).values():
        owners.update(rt.owners)
    if not device:
        if len(owners) != 1:
            raise ServiceValidationError(
                "Choose the doorbell (field 'device')" if owners else "No Qubo camera is set up"
            )
        return next(iter(owners.values()))
    if entry := dr.async_get(hass).async_get(device):
        for domain, uuid in entry.identifiers:
            if domain == DOMAIN and uuid in owners:
                return owners[uuid]
    raise ServiceValidationError("That is not a Qubo camera")


@callback
def end_sessions(hass: HomeAssistant, owners: Any) -> list[LiveSession]:
    """End the live sessions that use one of these owners."""
    ended = [s for s in list(hass.data.get(DATA_SESSIONS, {}).values()) if s.owner in owners]
    for session in ended:
        session.end()
    return ended


@callback
def async_setup_live(hass: HomeAssistant) -> None:
    async def _start_live(call: ServiceCall) -> ServiceResponse:
        owner = _owner_for(hass, call.data.get("device"))
        end_sessions(hass, [owner])  # one per camera; the stream itself stays open
        session = LiveSession(
            hass, owner, call.data["seconds"], call.data["quality"],
            converter_args(call.data["width"], call.data["height"], call.data["jpeg_quality"]),
        )
        return {
            "path": f"{LIVE_PATH}/{session.token}",
            "expires_in": call.data["seconds"],
            "seconds": call.data["seconds"],
        }

    hass.http.register_view(QuboLiveView(hass))
    hass.services.async_register(DOMAIN, "start_live", _start_live, START_LIVE_SCHEMA, SupportsResponse.ONLY)
