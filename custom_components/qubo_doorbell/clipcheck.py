"""Decide whether a recorded clip shows anything moving.

Qubo's cloud stream starts with one buffered frame from about the alert time,
then a 1-4 s gap, then live video. By the live part a passer-by has often
gone, which leaves a 15 s clip of an empty corridor. The photo (that first
frame) is still worth keeping; the clip is kept only if the live part moves.

Pure Python (no Home Assistant imports) so it can be tested on its own.
"""
from __future__ import annotations

# Frames are decoded by ffmpeg to tiny greyscale images of this size.
# (Width is fixed; height follows the doorbell's 9:16 portrait aspect.)
WIDTH = 64
HEIGHT = 112
# A pixel counts as "changed" if its grey level moved by more than this.
PIXEL_DELTA = 25
# Keep the clip if any pair of frames has at least this % of pixels changed.
# Calibrated on 88 HCD04C clips: empty corridor <= 1.1 %, people >= 2.1 %.
KEEP_PERCENT = 1.5


def ffmpeg_args(path: str) -> list[str]:
    """ffmpeg command that writes the clip as raw 8-bit grey frames to stdout."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path, "-an",
        "-vf", f"scale={WIDTH}:{HEIGHT}:flags=area,format=gray",
        # passthrough: don't pad the start-up gap with copies of the stale
        # frame 0, or the first live frame after it would look like motion.
        "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1",
    ]


def peak_change_percent(raw: bytes, width: int = WIDTH, height: int = HEIGHT) -> float:
    """Largest share of changed pixels between consecutive frames, in percent.

    Frame 0 (the stale buffered frame) is skipped, so the jump from it to the
    live picture doesn't count as motion.
    """
    size = width * height
    count = len(raw) // size
    peak = 0
    prev = None
    for i in range(1, count):
        frame = raw[i * size:(i + 1) * size]
        if prev is not None:
            changed = sum(1 for a, b in zip(frame, prev) if a - b > PIXEL_DELTA or b - a > PIXEL_DELTA)
            if changed > peak:
                peak = changed
        prev = frame
    return peak * 100.0 / size
