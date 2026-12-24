"""Backend for the 'Qubo faces' dashboard card: list recent faces, teach one a name.

The card (www/qubo-faces-card.js) is served by this integration and registered with the
frontend, so it appears in the dashboard card picker without any YAML.
"""
from __future__ import annotations

import base64
import os
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, FACES_DIR
from .faces import face_crop
from .vision import async_enroll_file, valid_name

CARD_URL = f"/{DOMAIN}/qubo-faces-card.js"
THUMB_PX = 240


async def async_register_card(hass: HomeAssistant, version: str) -> None:
    path = os.path.join(os.path.dirname(__file__), "www", "qubo-faces-card.js")
    await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, path, False)])
    add_extra_js_url(hass, f"{CARD_URL}?v={version}")
    websocket_api.async_register_command(hass, ws_faces)
    websocket_api.async_register_command(hass, ws_teach)


def _enrolled_names() -> list[str]:
    try:
        return sorted(n for n in os.listdir(FACES_DIR) if valid_name(n) and os.path.isdir(os.path.join(FACES_DIR, n)))
    except OSError:
        return []


def _thumbs(items: list[dict[str, Any]]) -> list[str | None]:
    out: list[str | None] = []
    for i in items:
        biggest = max(i["faces"], key=lambda f: f["box"][2] * f["box"][3])
        jpg = face_crop(i["path"], biggest["box"], THUMB_PX)
        out.append(base64.b64encode(jpg).decode() if jpg else None)
    return out


@callback
def _all_items(hass: HomeAssistant) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for entry_id, rt in hass.data.get(DOMAIN, {}).items():
        if getattr(rt, "candidates", None) is not None:
            out.extend((entry_id, i) for i in rt.candidates.items)
    out.sort(key=lambda x: x[1]["time"], reverse=True)
    return out


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/faces"})
@websocket_api.async_response
async def ws_faces(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    items = _all_items(hass)
    thumbs = await hass.async_add_executor_job(_thumbs, [i for _e, i in items])
    names = await hass.async_add_executor_job(_enrolled_names)
    photos = []
    for (_entry_id, i), thumb in zip(items, thumbs):
        if thumb is None:
            continue
        biggest = max(i["faces"], key=lambda f: f["box"][2] * f["box"][3])
        photos.append({
            "id": i["path"],
            "time": i["time"],
            "name": biggest.get("name", "unknown"),
            "faces": len(i["faces"]),
            "file": os.path.basename(i["path"]),
            "thumb": f"data:image/jpeg;base64,{thumb}",
        })
    connection.send_result(msg["id"], {"photos": photos, "names": names})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/teach", vol.Required("photo"): str, vol.Required("name"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_teach(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    # Only photos the card was offered can be taught (never an arbitrary path).
    # ("photo", not "id": HA uses msg["id"] for its own message number.)
    match = next(((e, i) for e, i in _all_items(hass) if i["path"] == msg["photo"]), None)
    if match is None:
        connection.send_error(msg["id"], "not_found", "That photo is no longer in the list. Refresh the card.")
        return
    entry_id, item = match
    try:
        enrolled = await async_enroll_file(hass, msg["name"], item["path"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "teach_failed", str(err))
        return
    name = msg["name"].strip()
    hass.data[DOMAIN][entry_id].candidates.mark_named(item["path"], name)
    connection.send_result(msg["id"], {"name": name, "photos": (enrolled or {}).get(name)})
