"""Diagnostics download: recent events and what Qubo's event endpoints return.

Settings -> Devices & services -> Qubo Doorbell -> (three dots) -> Download diagnostics.
Credentials, tokens and the signed part of links are removed.
"""
from __future__ import annotations

import re
import time
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .entity import is_camera_like

TO_REDACT = {
    CONF_EMAIL, CONF_PASSWORD, "password", "username", "email", "phone", "mobile",
    "token", "accessToken", "refreshToken", "idToken", "access_token", "refresh_token",
    "sessionToken", "authToken", "signature", "credential", "credentials", "secret",
}
_URL = re.compile(r"(\w+://[^\s?\"']+)\?[^\s\"']*")
DAY_MS = 24 * 3600 * 1000


def _scrub(value: Any) -> Any:
    """Keep each link's host and path (to see what it points at), drop its signed query."""
    if isinstance(value, str):
        return _URL.sub(r"\1?<redacted>", value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


async def _try(coro: Any) -> Any:
    try:
        return await coro
    except Exception as err:  # noqa: BLE001
        return {"error": f"{type(err).__name__}: {err}"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    rt = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    out: dict[str, Any] = {"options": dict(entry.options), "devices": []}
    if rt is None:
        return out
    out["connected"] = rt.connected
    out["recent_events"] = list(rt.events)
    now_ms = int(time.time() * 1000)
    for d in rt.devices:
        info = d.info
        dev: dict[str, Any] = {
            "name": info.name,
            "model": info.model,
            "type": getattr(info, "device_type", None),
            "camera_like": is_camera_like(d),
        }
        if is_camera_like(d):
            if hasattr(d, "get_storage_info"):
                dev["storage"] = await _try(d.get_storage_info())
            if hasattr(d, "get_ooi_events"):
                dev["ooi_events"] = await _try(d.get_ooi_events(limit=10))
            if hasattr(d, "get_vms_doorbell_events"):
                dev["vms_events"] = await _try(
                    d.get_vms_doorbell_events(from_timestamp=now_ms - DAY_MS, record_number=10)
                )
            if hasattr(d, "get_events"):
                dev["device_events"] = await _try(d.get_events(start_time=now_ms - DAY_MS, limit=10))
        out["devices"].append(dev)
    return _scrub(async_redact_data(out, TO_REDACT))
