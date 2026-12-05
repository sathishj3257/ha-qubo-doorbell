"""Client for the optional "Qubo vision" app: is there a person, and is it someone enrolled?

The app runs person detection and face recognition locally (see vision_app/ in the repo).
Household faces are enrolled with the `qubo_doorbell.enroll_face` action, which copies a
saved doorbell photo into FACES_DIR/<Name>/. Faces that match nobody are never stored.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from typing import Any
from urllib.parse import quote, unquote

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_VISION_URL, DOMAIN, FACES_DIR
from .history import media_root

_LOGGER = logging.getLogger(__name__)
ANALYZE_TIMEOUT = 30
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,31}$")


def valid_name(name: str) -> bool:
    return bool(NAME_RE.match(name))


async def async_analyze(hass: HomeAssistant, url: str, image: bytes) -> dict[str, Any] | None:
    """Ask the app about one photo; None if it is unreachable or answers nonsense."""
    try:
        async with async_get_clientsession(hass).post(
            f"{url}/analyze",
            data=image,
            headers={"Content-Type": "image/jpeg"},
            timeout=aiohttp.ClientTimeout(total=ANALYZE_TIMEOUT),
        ) as resp:
            if resp.status != 200:
                _LOGGER.warning("Qubo vision: HTTP %s from %s", resp.status, url)
                return None
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
        _LOGGER.warning("Qubo vision unreachable at %s: %s", url, type(err).__name__)
        return None
    if not isinstance(data, dict) or "person" not in data:
        return None
    return data


async def async_reload_faces(hass: HomeAssistant, url: str) -> dict[str, int] | None:
    try:
        async with async_get_clientsession(hass).post(
            f"{url}/reload", timeout=aiohttp.ClientTimeout(total=120)
        ) as resp:
            return (await resp.json()).get("enrolled") if resp.status == 200 else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


def label_for(result: dict[str, Any] | None, qubo_kind: str) -> str:
    """File label: enrolled names, else 'person', else 'nobody'. Qubo's own label if vision failed."""
    if result is None:
        return qubo_kind
    names = [n for n in result.get("names", []) if valid_name(n)]
    if names:
        others = int(result.get("person_count", 0)) > len(names) or result.get("unknown_faces", 0)
        return ", ".join(names) + (" + others" if others else "")
    return "person" if result.get("person") else "nobody"


def media_paths(hass: HomeAssistant, path: str | None) -> dict[str, str | None]:
    """Paths for automations: /media/local/... (Companion app notifications) and media-source id."""
    if not path:
        return {"url": None, "media_id": None}
    rel = os.path.relpath(path, media_root(hass)).replace(os.sep, "/")
    if rel.startswith(".."):
        return {"url": None, "media_id": None}
    return {"url": "/media/local/" + quote(rel), "media_id": "media-source://media_source/local/" + rel}


def resolve_media_file(hass: HomeAssistant, photo: str) -> str | None:
    """A saved photo given as an absolute path, a path under the media folder, or a /media/local URL."""
    root = os.path.realpath(media_root(hass))
    p = photo.strip()
    for prefix in ("media-source://media_source/local/", "/media/local/"):
        if p.startswith(prefix):
            p = p[len(prefix):]
    p = unquote(p)
    full = os.path.realpath(p if os.path.isabs(p) else os.path.join(root, p))
    if not full.startswith(root + os.sep) or not full.lower().endswith((".jpg", ".jpeg", ".png")):
        return None
    return full if os.path.isfile(full) else None


def copy_face(src: str, name: str) -> str:
    dest_dir = os.path.join(FACES_DIR, name)
    os.makedirs(dest_dir, exist_ok=True)
    base = os.path.basename(src).replace(" ", "_")
    dest = os.path.join(dest_dir, base)
    n = 2
    while os.path.exists(dest):
        stem, ext = os.path.splitext(base)
        dest = os.path.join(dest_dir, f"{stem}_{n}{ext}")
        n += 1
    shutil.copyfile(src, dest)
    return dest


def forget_face(name: str) -> bool:
    d = os.path.join(FACES_DIR, name)
    if not os.path.isdir(d):
        return False
    shutil.rmtree(d)
    return True


def checked_name(name: str) -> str:
    name = (name or "").strip()
    if not valid_name(name):
        raise ServiceValidationError("Name: use letters, numbers, spaces, - or _ (max 32 characters).")
    return name


async def async_reload_all(hass: HomeAssistant) -> dict[str, int] | None:
    """Ask every configured vision app to re-read the enrolled faces."""
    result = None
    for entry in hass.config_entries.async_entries(DOMAIN):
        url = (entry.options.get(CONF_VISION_URL) or "").strip()
        if url:
            result = await async_reload_faces(hass, url) or result
    return result


async def async_enroll_file(hass: HomeAssistant, name: str, src: str) -> dict[str, int] | None:
    """Copy one saved photo into the person's face folder; undo it if the app finds no face in it."""
    name = checked_name(name)
    dest = await hass.async_add_executor_job(copy_face, src, name)
    enrolled = await async_reload_all(hass)
    photos = await hass.async_add_executor_job(lambda: len(os.listdir(os.path.dirname(dest))))
    if enrolled is not None and enrolled.get(name, 0) < photos:
        await hass.async_add_executor_job(os.remove, dest)
        await async_reload_all(hass)
        raise ServiceValidationError("No clear face found in that photo; it was not added.")
    _LOGGER.info("Enrolled a face photo for %s", name)
    return enrolled
