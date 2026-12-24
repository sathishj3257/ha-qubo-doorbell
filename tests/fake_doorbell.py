"""Stand-in for the doorbell's cloud stream: a tiny RTSP (TCP interleaved) server.

The media is made once by ffmpeg, which *publishes* it into this server (H.264 + AAC, 10 fps,
GOP 30). Players then get it paced like the real thing: one buffered frame at once, a gap,
then live video and audio. Faults are chosen per URL: ?gap=1.5&die=4&freeze=6
(sound=1: the sound runs from the start, only the picture has the gap, as the real one does;
die: close the socket after that many seconds; freeze: stop sending but keep it open).
"""
from __future__ import annotations

import asyncio
import struct
import subprocess
from urllib.parse import parse_qs, urlsplit

SIZES = {"high": (1312, 2304), "low": (480, 640)}
CLIP_SECONDS = 30


_MEDIA: dict[str, tuple[str, list[tuple[float, int, bytes]]]] = {}  # made once per process


class FakeDoorbell:
    def __init__(self) -> None:
        self.media = _MEDIA
        self.server: asyncio.Server | None = None
        self.port = 0
        self.plays: list[str] = []  # paths, one per PLAY
        self.playing = 0
        self._writers: set[asyncio.StreamWriter] = set()

    def url(self, quality: str = "high", **faults: float) -> str:
        query = "&".join(f"{k}={v}" for k, v in faults.items())
        return f"rtsp://127.0.0.1:{self.port}/{quality}" + (f"?{query}" if query else "")

    async def start(self, qualities: tuple[str, ...] = ("high", "low")) -> None:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        for q in qualities:
            if q not in self.media:
                await self._publish(q)

    async def stop(self) -> None:
        self.server.close()
        for w in list(self._writers):
            w.close()
        await asyncio.sleep(0.05)

    async def _publish(self, quality: str) -> None:
        w, h = SIZES[quality]
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
            "-t", str(CLIP_SECONDS), "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-g", "30", "-keyint_min", "30", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-b:v",
            "1500k" if quality == "high" else "500k", "-c:a", "aac", "-b:a", "32k",
            "-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://127.0.0.1:{self.port}/publish-{quality}",
            stdout=subprocess.DEVNULL,
        )
        if await proc.wait():
            raise RuntimeError("could not make the test media")
        for _ in range(100):
            if quality in self.media and self.media[quality][1]:
                return
            await asyncio.sleep(0.05)
        raise RuntimeError("publisher sent nothing")

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        sdp, packets, channels, sender = "", [], {}, None
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":  # interleaved data from the publisher (or RTCP from a player)
                    ch, size = struct.unpack("!BH", await reader.readexactly(3))
                    data = await reader.readexactly(size)
                    if ch in (0, 2):
                        packets.append((ch, data))
                    continue
                head = (first + await reader.readuntil(b"\r\n\r\n")).decode()
                lines = head.split("\r\n")
                method, url = lines[0].split()[:2]
                hdr = {k.lower(): v.strip() for k, v in (x.split(":", 1) for x in lines[1:] if ":" in x)}
                body = await reader.readexactly(int(hdr.get("content-length", 0)))
                parsed = urlsplit(url)
                name = parsed.path.strip("/").split("/")[0]
                extra, content = "", b""
                if method == "OPTIONS":
                    extra = "Public: OPTIONS, DESCRIBE, SETUP, PLAY, ANNOUNCE, RECORD, TEARDOWN\r\n"
                elif method == "ANNOUNCE":
                    sdp = body.decode()
                    publishing = name.removeprefix("publish-")
                elif method == "DESCRIBE":
                    quality = name
                    content = self.media[quality][0].encode()
                    extra = f"Content-Type: application/sdp\r\nContent-Base: rtsp://127.0.0.1:{self.port}/{quality}/\r\n"
                    faults = {k: float(v[0]) for k, v in parse_qs(parsed.query).items()}
                elif method == "SETUP":
                    stream = int(url.rsplit("streamid=", 1)[1])
                    transport = hdr["transport"]
                    channels[stream] = int(transport.split("interleaved=")[1].split("-")[0])
                    extra = f"Transport: {transport}\r\n"
                writer.write(
                    f"RTSP/1.0 200 OK\r\nCSeq: {hdr.get('cseq', 1)}\r\nSession: 1234\r\n{extra}"
                    f"Content-Length: {len(content)}\r\n\r\n".encode() + content
                )
                await writer.drain()
                if method == "PLAY":
                    self.plays.append(quality)
                    sender = asyncio.create_task(self._send(writer, quality, channels, faults))
                elif method == "TEARDOWN":
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if packets:
                self.media[publishing] = (sdp, _timeline(packets))
            if sender:
                sender.cancel()
            self._writers.discard(writer)
            writer.close()

    async def _send(self, writer, quality, channels, faults) -> None:
        gap = faults.get("gap", 1.5)
        die, freeze = faults.get("die"), faults.get("freeze")
        loop = asyncio.get_running_loop()
        start = loop.time()
        self.playing += 1
        try:
            _sdp, timeline = self.media[quality]
            first_ts = timeline[0][2][4:8]
            if faults.get("sound"):
                timeline = sorted(
                    timeline, key=lambda x: x[0] + (gap if x[1] == 0 and x[2][4:8] != first_ts else 0)
                )
            for at, ch, data in timeline:
                early = ch == 0 and data[4:8] == first_ts
                if ch and faults.get("sound"):
                    pass
                elif not early:  # everything after the buffered frame is live: shifted by the gap
                    at += gap
                    rate = 90000 if ch == 0 else 16000
                    ts = (struct.unpack("!I", data[4:8])[0] + int(gap * rate)) & 0xFFFFFFFF
                    data = data[:4] + struct.pack("!I", ts) + data[8:]
                if die is not None and at >= die:
                    await asyncio.sleep(max(0, start + die - loop.time()))
                    writer.close()
                    return
                if freeze is not None and at >= freeze:
                    await asyncio.sleep(3600)
                wait = start + at - loop.time()
                if wait > 0:
                    await asyncio.sleep(wait)
                writer.write(struct.pack("!BBH", 0x24, channels[ch // 2], len(data)) + data)
                await writer.drain()
            writer.close()
        except ConnectionError:
            pass
        finally:
            self.playing -= 1


def _timeline(packets: list[tuple[int, bytes]]) -> list[tuple[float, int, bytes]]:
    """(seconds, channel, packet) in sending order."""
    base: dict[int, int] = {}
    out = []
    for ch, data in packets:
        ts = struct.unpack("!I", data[4:8])[0]
        base.setdefault(ch, ts)
        out.append((((ts - base[ch]) & 0xFFFFFFFF) / (90000 if ch == 0 else 16000), ch, data))
    out.sort(key=lambda x: x[0])
    return out
