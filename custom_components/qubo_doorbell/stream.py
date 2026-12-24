"""One owner per camera for Qubo's single-viewer live stream.

This is the only code that calls start_stream / stop_stream. While anyone wants the picture it
runs one source ffmpeg (video copied, audio to AAC, MPEG-TS on stdout) and hands the bytes to
every consumer. Consumers (the motion clip, the live view) join and leave as they like: the
stream opens with the first one and closes a few seconds after the last. The data since the
last keyframe is kept, so someone joining later gets a picture at once.
"""
from __future__ import annotations

import asyncio
from collections import deque
import logging
import re
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, VIEWER_GRACE

_LOGGER = logging.getLogger(__name__)

# The source must deliver its first byte this soon after we ask for the stream,
START_TIMEOUT = 25
# and after that never be silent for longer than this.
STALL_TIMEOUT = 5
# Qubo ends a session after a few minutes (seen: 207 s). A session that lasted at least this
# long and then broke is renewed once. One that broke earlier is not: most likely someone
# opened the Qubo app, which must win.
RENEW_AFTER = 150
# The stream stays open this long after the last consumer has left.
CLOSE_GRACE = 3
# Events this soon after we closed the stream are still taken as caused by us.
OWN_STREAM_GRACE = 5
MAX_GOP_BYTES = 6 * 1024 * 1024
MAX_LEAD_BYTES = 1024 * 1024
MAX_QUEUE_BYTES = 12 * 1024 * 1024
STOP_TIMEOUT = 10
TS_PACKET = 188


def redact(text: str) -> str:
    """Never log stream links (they carry access tokens)."""
    return re.sub(r"\w+://\S+", "<url>", text)


def source_args(url: str) -> list[str]:
    # No "-fflags nobuffer": it throws away what ffmpeg reads while probing, and that is the
    # buffered frame the stream opens with (the motion photo).
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if url.startswith("rtsp"):
        args += ["-rtsp_transport", "tcp"]
    return args + [
        "-analyzeduration", "1000000", "-probesize", "500000", "-i", url,
        "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "64k",
        # Don't hold video back waiting for audio, and send every packet at once.
        "-max_interleave_delta", "100000", "-muxdelay", "0", "-muxpreload", "0",
        "-flush_packets", "1", "-f", "mpegts", "pipe:1",
    ]


async def kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await asyncio.shield(proc.wait())


async def feed(sub: Subscription, proc: asyncio.subprocess.Process) -> int:
    """Copy a subscription into a process's stdin until either side ends; returns the bytes."""
    total = 0
    try:
        while data := await sub.read():
            proc.stdin.write(data)
            await proc.stdin.drain()
            total += len(data)
    except (BrokenPipeError, ConnectionResetError):
        pass  # the process has all it wants
    finally:
        proc.stdin.close()
    return total


class Subscription:
    """One consumer's queue of MPEG-TS data. A slow one loses data up to the next keyframe."""

    def __init__(self, leave: Any, sound: bool = False) -> None:
        self._leave = leave
        self.sound = sound  # wants the sound that arrives ahead of the first picture
        self._queue: deque[bytes] = deque()
        self._size = 0
        self._wake = asyncio.Event()
        self.waiting_keyframe = True
        self.ended = False
        self.dropped = 0

    def push(self, data: bytes) -> None:
        if self._size + len(data) > MAX_QUEUE_BYTES:
            self.dropped += self._size + len(data)
            self._queue.clear()
            self._size = 0
            self.waiting_keyframe = True
            return
        self._queue.append(data)
        self._size += len(data)
        self._wake.set()

    def end(self) -> None:
        """No more data will come; what is queued can still be read."""
        self.ended = True
        self._wake.set()

    async def read(self) -> bytes:
        """The next piece, or b"" when the stream is over."""
        while not self._queue:
            if self.ended:
                return b""
            self._wake.clear()
            await self._wake.wait()
        data = self._queue.popleft()
        self._size -= len(data)
        return data

    def close(self) -> None:
        self._queue.clear()
        self._size = 0
        self.end()
        self._leave(self)


class TsSplitter:
    """Cuts an MPEG-TS stream where video keyframes start, and remembers PAT and PMT."""

    def __init__(self) -> None:
        self._rest = b""
        self._pmt_pid: int | None = None
        self._video_pid: int | None = None
        self.pat = b""
        self.pmt = b""

    def feed(self, data: bytes) -> list[tuple[bool, bytes]]:
        """Whole packets as (starts with a keyframe, bytes) pieces."""
        data = self._rest + data
        end = len(data) - len(data) % TS_PACKET
        data, self._rest = data[:end], data[end:]
        out: list[tuple[bool, bytes]] = []
        start, key = 0, False
        for i in range(0, end, TS_PACKET):
            if not data[i + 1] & 0x40:  # only packets that start something matter
                continue
            pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
            if pid == self._video_pid:
                if data[i + 3] & 0x20 and data[i + 4] and data[i + 5] & 0x40:  # random access
                    if i > start:
                        out.append((key, data[start:i]))
                    start, key = i, True
            elif pid == 0:
                self.pat = data[i:i + TS_PACKET]
                self._read_pat(self.pat)
            elif pid == self._pmt_pid:
                self.pmt = data[i:i + TS_PACKET]
                self._read_pmt(self.pmt)
        if end > start:
            out.append((key, data[start:]))
        return out

    @staticmethod
    def _section(packet: bytes) -> bytes:
        i = 4 + (1 + packet[4] if packet[3] & 0x20 else 0)  # adaptation field
        i += 1 + packet[i]  # pointer field
        length = (packet[i + 1] & 0x0F) << 8 | packet[i + 2]
        return packet[i:i + 3 + length - 4]  # without the CRC

    def _read_pat(self, packet: bytes) -> None:
        s = self._section(packet)
        for i in range(8, len(s) - 3, 4):
            if s[i] or s[i + 1]:  # program 0 is not a PMT
                self._pmt_pid = (s[i + 2] & 0x1F) << 8 | s[i + 3]
                return

    def _read_pmt(self, packet: bytes) -> None:
        s = self._section(packet)
        i = 12 + ((s[10] & 0x0F) << 8 | s[11])
        while i + 5 <= len(s):
            if s[i] in (0x1B, 0x24):  # H.264 / H.265
                self._video_pid = (s[i + 1] & 0x1F) << 8 | s[i + 2]
                return
            i += 5 + ((s[i + 3] & 0x0F) << 8 | s[i + 4])


class _Session:
    """Everything belonging to one opening of the stream (including a renewal)."""

    def __init__(self, quality: str) -> None:
        self.quality = quality
        self.subs: set[Subscription] = set()
        self.proc: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None
        self.close_timer: asyncio.TimerHandle | None = None
        self.gop = bytearray()  # since the last keyframe
        # What came before the first keyframe. ffmpeg passes the first picture on up to 3 s late,
        # with the sound of those seconds in front of it.
        self.lead = bytearray()
        self.seen_keyframe = False
        self.splitter = TsSplitter()

    def reset(self) -> None:
        self.gop = bytearray()
        self.lead = bytearray()
        self.seen_keyframe = False
        self.splitter = TsSplitter()
        for sub in self.subs:
            sub.waiting_keyframe = True

    def _start(self, sub: Subscription, data: bytes) -> None:
        """The first piece for a consumer: tables, sound in front if wanted, then a keyframe."""
        lead = bytes(self.lead) if sub.sound else b""
        sub.push(self.splitter.pat + self.splitter.pmt + lead + data)

    def add(self, sub: Subscription) -> None:
        if self.gop:
            self._start(sub, bytes(self.gop))
            sub.waiting_keyframe = False
        self.subs.add(sub)

    def data(self, chunk: bytes) -> None:
        for key, piece in self.splitter.feed(chunk):
            if key:
                if self.seen_keyframe:
                    self.lead = bytearray()  # belongs to the first keyframe only
                self.seen_keyframe = True
                self.gop = bytearray(piece)
            elif self.gop:
                self.gop += piece
                if len(self.gop) > MAX_GOP_BYTES:
                    self.gop = bytearray()
                    self.lead = bytearray()
            elif not self.seen_keyframe and len(self.lead) + len(piece) <= MAX_LEAD_BYTES:
                self.lead += piece
            for sub in self.subs:
                if not sub.waiting_keyframe:
                    sub.push(piece)
                elif key:
                    sub.waiting_keyframe = False
                    self._start(sub, piece)

    def end(self) -> None:
        if self.close_timer:
            self.close_timer.cancel()
        for sub in self.subs:
            sub.end()


class StreamOwner:
    """The single holder of one camera's live stream."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, device: Any) -> None:
        self.hass = hass
        self.entry = entry
        self.device = device
        self._session: _Session | None = None
        self._tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()  # a new stream waits until the old one is stopped
        self._closed_at = float("-inf")
        self._yielded_at = float("-inf")

    @property
    def is_open(self) -> bool:
        return self._session is not None

    def caused_recent_events(self) -> bool:
        return self.is_open or time.monotonic() - self._closed_at < OWN_STREAM_GRACE

    def gave_way(self) -> bool:
        """True shortly after our stream broke early, i.e. probably taken over by the app."""
        return time.monotonic() - self._yielded_at < VIEWER_GRACE

    @callback
    def subscribe(self, quality: str, sound: bool = False) -> Subscription:
        """Join the stream, opening it at this quality if it isn't open."""
        session = self._session
        sub = Subscription(self._leave, sound)
        if session is None:
            session = self._session = _Session(quality)
            session.add(sub)
            task = self.entry.async_create_background_task(
                self.hass, self._run(session), f"{DOMAIN} live stream", eager_start=False
            )
            session.task = task
            self._tasks.add(task)
            task.add_done_callback(lambda t, s=session: self._done(t, s))
        else:
            if session.close_timer:
                session.close_timer.cancel()
                session.close_timer = None
            session.add(sub)
        return sub

    @callback
    def _leave(self, sub: Subscription) -> None:
        session = self._session
        if session is None or sub not in session.subs:
            return
        session.subs.discard(sub)
        if not session.subs:
            session.close_timer = self.hass.loop.call_later(CLOSE_GRACE, self._close, session)

    @callback
    def _close(self, session: _Session) -> None:
        if self._session is session and not session.subs:
            self._session = None
            self._closed_at = time.monotonic()
            session.task.cancel()

    @callback
    def _done(self, task: asyncio.Task, session: _Session) -> None:
        self._tasks.discard(task)
        if self._session is session:  # cancelled before it could tidy up itself
            self._session = None
        session.end()

    @callback
    def handle(self, data: dict[str, Any]) -> None:
        """Qubo says the stream failed: stop reading it now instead of waiting for silence."""
        if data["device_uuid"] != self.device.info.uuid:
            return
        if data.get("service") == "streamControl" and data.get("event_name") == "error":
            session = self._session
            if session and session.proc and session.proc.returncode is None:
                _LOGGER.debug("Qubo reported a stream error")
                session.proc.kill()

    async def async_shutdown(self) -> None:
        session, self._session = self._session, None
        if session:
            session.end()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=STOP_TIMEOUT + 5)

    async def _run(self, session: _Session) -> None:
        async with self._lock:
            while True:
                began = time.monotonic()
                url = None
                errors: deque[bytes] = deque(maxlen=4)
                drain = None
                started = renew = False
                try:
                    async with asyncio.timeout(START_TIMEOUT) as limit:
                        url = await self.device.start_stream(quality=session.quality)
                        if not url:
                            _LOGGER.warning("Qubo live stream: no stream URL returned")
                        else:
                            session.proc = await asyncio.create_subprocess_exec(
                                *source_args(str(url)),
                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                            )
                            drain = asyncio.create_task(_keep_tail(session.proc.stderr, errors))
                            while data := await session.proc.stdout.read(65536):
                                started = True
                                limit.reschedule(asyncio.get_running_loop().time() + STALL_TIMEOUT)
                                session.data(data)
                except TimeoutError:
                    _LOGGER.warning(
                        "Qubo live stream: %s",
                        "no data any more (frozen)" if started else f"nothing arrived within {START_TIMEOUT}s",
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Qubo live stream failed: %s", redact(f"{type(err).__name__}: {err}"))
                finally:
                    if self._session is session:  # it ended by itself
                        lasted = time.monotonic() - began
                        renew = bool(started and session.subs and lasted > RENEW_AFTER)
                        if renew:
                            _LOGGER.info("Qubo live stream ended after %.0fs; opening a new one", lasted)
                        else:
                            if started and session.subs:
                                self._yielded_at = time.monotonic()
                                _LOGGER.info(
                                    "Qubo live stream broke after %.0fs (the Qubo app may be viewing); "
                                    "not reopening", lasted,
                                )
                            self._session = None
                            self._closed_at = time.monotonic()
                            session.end()  # tell the consumers before tidying up
                    cleanup = asyncio.ensure_future(self._cleanup(session, url, drain))
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await cleanup
                        raise
                    if errors and not started:
                        _LOGGER.warning(
                            "Qubo live stream: ffmpeg: %s",
                            redact(b"".join(errors).decode(errors="replace"))[-300:],
                        )
                if not renew or self._session is not session:
                    return
                session.reset()

    async def _cleanup(self, session: _Session, url: Any, drain: asyncio.Task | None) -> None:
        if session.proc:
            await kill(session.proc)
            session.proc = None
        if drain:
            drain.cancel()
        if url:
            try:
                await asyncio.wait_for(self.device.stop_stream(quality=session.quality), STOP_TIMEOUT)
            except Exception:  # noqa: BLE001
                pass  # best effort; Qubo closes the session when the socket drops
        self._closed_at = time.monotonic()


async def _keep_tail(reader: asyncio.StreamReader, into: deque[bytes]) -> None:
    while data := await reader.read(512):
        into.append(data)
