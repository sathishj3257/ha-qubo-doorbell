"""Recent photos with faces, for naming people from the UI ('Photo to name' + 'Teach face').

Every motion or ring photo the vision app finds a face in is remembered here (last
MAX_CANDIDATES per doorbell, kept across restarts). Also home to `announce`, which tells
automations and sensors what a capture contained.
"""
from __future__ import annotations

from datetime import datetime
import io
import logging
import os
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, EVENT_CAPTURE, SIGNAL_CAPTURE
from .vision import async_analyze, media_paths

_LOGGER = logging.getLogger(__name__)
MAX_CANDIDATES = 10
BACKFILL_CHECKS = 40
SIGNAL_CANDIDATES = f"{DOMAIN}_candidates"
NO_PHOTOS = "No photos with a face yet"


@callback
def announce(
    hass: HomeAssistant, entry_id: str, device_uuid: str, device_name: str, kind: str, label: str,
    vis: dict[str, Any] | None, when: datetime, photo_path: str | None, clip_path: str | None,
) -> None:
    """Fire qubo_doorbell_capture, update the visitor sensors and remember photos with faces."""
    if not (photo_path or clip_path or vis is not None):
        return
    photo, clip = media_paths(hass, photo_path), media_paths(hass, clip_path)
    data: dict[str, Any] = {
        "device_uuid": device_uuid,
        "device_name": device_name,
        "time": when.isoformat(),
        "qubo_kind": kind,
        "label": label,
        "vision": vis is not None,
        "person": None if vis is None else bool(vis.get("person")),
        "person_count": None if vis is None else int(vis.get("person_count", 0)),
        "names": [] if vis is None else list(vis.get("names", [])),
        "unknown_faces": 0 if vis is None else int(vis.get("unknown_faces", 0)),
        "photo": photo["url"],
        "photo_file": photo_path,
        "photo_media_id": photo["media_id"],
        "clip": clip["url"],
        "clip_media_id": clip["media_id"],
    }
    rt = hass.data.get(DOMAIN, {}).get(entry_id)
    if rt is not None and photo_path and vis and vis.get("faces"):
        rt.candidates.add(device_uuid, photo_path, when, vis["faces"])
    hass.bus.async_fire(EVENT_CAPTURE, data)
    async_dispatcher_send(hass, f"{SIGNAL_CAPTURE}_{entry_id}", data)


def _describe(item: dict[str, Any]) -> str:
    names = sorted({f.get("name") for f in item["faces"] if f.get("name") not in (None, "unknown")})
    unknown = sum(1 for f in item["faces"] if f.get("name") in (None, "unknown"))
    parts = list(names)
    if unknown:
        parts.append(f"{unknown} unknown face" + ("s" if unknown > 1 else ""))
    when = dt_util.parse_datetime(item["time"])
    stamp = dt_util.as_local(when).strftime("%d %b %H:%M:%S") if when else item["time"]
    return f"{stamp} · {', '.join(parts) or 'face'}"


class FaceCandidates:
    """Last photos with faces per doorbell, and which one is selected for naming."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry_id}.faces")
        self.items: list[dict[str, Any]] = []
        self.selected: dict[str, str] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        items = [i for i in data.get("items", []) if isinstance(i, dict) and i.get("path")]
        exists = await self.hass.async_add_executor_job(lambda: [os.path.isfile(i["path"]) for i in items])
        self.items = [i for i, ok in zip(items, exists) if ok]
        self.selected = {k: v for k, v in (data.get("selected") or {}).items() if self.get(v)}

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"items": self.items, "selected": self.selected}, 5)
        async_dispatcher_send(self.hass, f"{SIGNAL_CANDIDATES}_{self.entry_id}")

    def get(self, path: str) -> dict[str, Any] | None:
        return next((i for i in self.items if i["path"] == path), None)

    def for_device(self, uuid: str) -> list[dict[str, Any]]:
        return [i for i in self.items if i["device_uuid"] == uuid]

    @callback
    def add(self, uuid: str, path: str, when: datetime, faces: list[dict[str, Any]], select: bool = True) -> None:
        faces = [{"name": f.get("name", "unknown"), "box": f.get("box")} for f in faces if f.get("box")]
        if not faces:
            return
        self.items = [i for i in self.items if i["path"] != path]
        self.items.append({"device_uuid": uuid, "path": path, "time": when.isoformat(), "faces": faces})
        self.items.sort(key=lambda i: i["time"], reverse=True)
        mine = self.for_device(uuid)[MAX_CANDIDATES:]
        self.items = [i for i in self.items if i not in mine]
        if select or uuid not in self.selected:
            self.selected[uuid] = self.for_device(uuid)[0]["path"]
        self._save()

    @callback
    def select(self, uuid: str, path: str) -> None:
        if self.get(path):
            self.selected[uuid] = path
            self._save()

    def selected_item(self, uuid: str) -> dict[str, Any] | None:
        item = self.get(self.selected.get(uuid, ""))
        return item or next(iter(self.for_device(uuid)), None)

    def options(self, uuid: str) -> dict[str, str]:
        """Dropdown text -> photo path (unique texts)."""
        out: dict[str, str] = {}
        for i in self.for_device(uuid):
            text = _describe(i)
            n = 2
            while text in out:
                text = f"{_describe(i)} ({n})"
                n += 1
            out[text] = i["path"]
        return out

    @callback
    def mark_named(self, path: str, name: str) -> None:
        """After teaching, show the name on that photo (biggest face = the one taught)."""
        item = self.get(path)
        if item and item["faces"]:
            biggest = max(item["faces"], key=lambda f: f["box"][2] * f["box"][3])
            biggest["name"] = name
            self._save()


def face_crop(path: str, box: list[int] | None, size: int = 480) -> bytes | None:
    """JPEG of the area around one face (whole photo if no box)."""
    from PIL import Image  # Pillow ships with Home Assistant

    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            if box:
                x, y, w, h = box
                cx, cy, half = x + w / 2, y + h / 2, max(w, h) * 1.6
                im = im.crop((max(0, cx - half), max(0, cy - half), min(im.width, cx + half), min(im.height, cy + half)))
            im.thumbnail((size, size))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=88)
            return buf.getvalue()
    except OSError:
        return None


def _recent_photos(base: str, limit: int) -> list[tuple[str, datetime]]:
    """Newest saved photos first (skipping ones the vision app already called empty)."""
    out: list[tuple[str, datetime]] = []
    if not os.path.isdir(base):
        return out
    for day in sorted(os.listdir(base), reverse=True):
        d = os.path.join(base, day)
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d), reverse=True):
            if not name.lower().endswith(".jpg") or " nobody" in name:
                continue
            try:
                when = datetime.strptime(f"{day} {name[:8]}", "%Y-%m-%d %H-%M-%S")
            except ValueError:
                continue
            out.append((os.path.join(d, name), when.replace(tzinfo=dt_util.get_default_time_zone())))
            if len(out) >= limit:
                return out
    return out


async def async_backfill(hass: HomeAssistant, entry_id: str, uuid: str, base: str, url: str) -> None:
    """First run: look through recent saved photos so the dropdown isn't empty."""
    rt = hass.data.get(DOMAIN, {}).get(entry_id)
    if rt is None or rt.candidates.for_device(uuid):
        return
    photos = await hass.async_add_executor_job(_recent_photos, base, BACKFILL_CHECKS)
    found = 0
    for path, when in photos:
        data = await hass.async_add_executor_job(lambda p=path: open(p, "rb").read())
        vis = await async_analyze(hass, url, data)
        if vis is None:
            return  # app unreachable; try again next start
        if vis.get("faces"):
            rt.candidates.add(uuid, path, when, vis["faces"], select=False)
            found += 1
            if found >= MAX_CANDIDATES:
                break
    _LOGGER.info("Qubo: found %d recent photos with faces to name", found)
