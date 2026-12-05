"""Qubo vision HTTP service (Home Assistant app).

POST /analyze   body = JPEG/PNG bytes  -> {"person": bool, "names": [...], ...}
POST /reload    re-read enrolled faces -> {"enrolled": {"Name": photos}}
GET  /health    -> {"ok": true, "enrolled": {...}}

Reached only on Home Assistant's internal network (no port is published).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import cv2
from aiohttp import web

from vision import Vision

MODELS = os.environ.get("MODELS_DIR", "/models")
FACES = os.environ.get("FACES_DIR", "/share/qubo_vision/faces")
PORT = int(os.environ.get("PORT", "8099"))
MAX_BODY = 8 * 1024 * 1024

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
_LOGGER = logging.getLogger("qubo_vision")


async def analyze(request: web.Request) -> web.Response:
    data = await request.read()
    if not data:
        return web.json_response({"error": "empty body"}, status=400)
    v: Vision = request.app["vision"]
    started = time.monotonic()
    async with request.app["lock"]:
        try:
            res = await asyncio.to_thread(v.analyze_bytes, data)
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
    out = res.as_dict()
    out["seconds"] = round(time.monotonic() - started, 2)
    _LOGGER.info(
        "analyze: person=%s count=%d names=%s unknown_faces=%d in %.2fs",
        out["person"], out["person_count"], out["names"], out["unknown_faces"], out["seconds"],
    )
    return web.json_response(out)


async def reload_faces(request: web.Request) -> web.Response:
    async with request.app["lock"]:
        used = await asyncio.to_thread(request.app["vision"].load_faces)
    return web.json_response({"enrolled": used})


async def health(request: web.Request) -> web.Response:
    v: Vision = request.app["vision"]
    return web.json_response({"ok": True, "enrolled": {k: len(e) for k, e in v.known.items()}})


def main() -> None:
    cv2.setNumThreads(int(os.environ.get("THREADS", "3")))  # leave a core for Home Assistant
    app = web.Application(client_max_size=MAX_BODY)
    app["vision"] = Vision(MODELS, FACES)
    app["lock"] = asyncio.Lock()
    app.add_routes([
        web.post("/analyze", analyze),
        web.post("/reload", reload_faces),
        web.get("/health", health),
    ])
    _LOGGER.info("Qubo vision listening on :%d (faces in %s)", PORT, FACES)
    web.run_app(app, port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
