"""Qubo Doorbell integration (unofficial, built on qubopy)."""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, EVENT_HOMEASSISTANT_STOP, Platform
import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.loader import async_get_integration
from qubopy import QuboAuth, QuboAuthError, QuboClient, QuboConnectionError, QuboMqttListener

from .const import CONF_DEVICE_ID, CONF_VISION_URL, DOMAIN, EVENT_QUBO, MAX_EVENT_LOG, SIGNAL_EVENT
from .entity import is_camera_like
from .card import async_register_card
from .faces import FaceCandidates, async_backfill
from .history import history_base
from .live import async_setup_live, end_sessions
from .motion import MotionCapture
from .stream import StreamOwner
from .vision import async_enroll_file, async_reload_all, checked_name, forget_face, resolve_media_file

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.IMAGE, Platform.TEXT, Platform.BUTTON, Platform.SELECT]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
# qubopy's connect/disconnect have no overall time limit; a stuck one must not hang setup or unload.
LISTENER_START_TIMEOUT = 45
LISTENER_STOP_TIMEOUT = 20
# Reconnect if the real-time connection is stopped, or not subscribed for this long.
WATCHDOG_INTERVAL = timedelta(minutes=1)
UNSUBSCRIBED_GRACE = 180
ENROLL_SCHEMA = vol.Schema({vol.Required("name"): cv.string, vol.Required("photo"): cv.string})
FORGET_SCHEMA = vol.Schema({vol.Required("name"): cv.string})


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the live view and the face enrolment actions (for the optional Qubo vision app)."""

    async def _enroll(call: ServiceCall) -> ServiceResponse:
        src = await hass.async_add_executor_job(resolve_media_file, hass, call.data["photo"])
        if src is None:
            raise ServiceValidationError(
                "Photo not found: give a .jpg path inside Media, e.g. qubo_doorbell/2026-12-05/10-09-12 person.jpg"
            )
        return {"enrolled": await async_enroll_file(hass, call.data["name"], src)}

    async def _forget(call: ServiceCall) -> ServiceResponse:
        name = checked_name(call.data["name"])
        removed = await hass.async_add_executor_job(forget_face, name)
        return {"removed": removed, "enrolled": await async_reload_all(hass)}

    hass.services.async_register(DOMAIN, "enroll_face", _enroll, ENROLL_SCHEMA, SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "forget_face", _forget, FORGET_SCHEMA, SupportsResponse.OPTIONAL)
    async_setup_live(hass)
    integration = await async_get_integration(hass, DOMAIN)
    await async_register_card(hass, str(integration.version or "0"))
    return True


class QuboRuntime:
    """Holds the live Qubo session for one config entry."""

    def __init__(self, auth: Any, client: Any, devices: list[Any]) -> None:
        self.auth = auth
        self.client = client
        self.devices = devices
        self.listener: Any = None
        # One live-stream owner per camera.
        self.owners: dict[str, StreamOwner] = {}
        self.captures: list[MotionCapture] = []
        self.events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENT_LOG)
        self.connected = False
        # Recent photos with faces (for naming), and the name typed per camera.
        self.candidates: Any = None
        self.pending_name: dict[str, str] = {}
        self.reconnecting = False
        self.unsubscribed_since: float | None = None


async def _stop_listener(listener: Any) -> None:
    try:
        await asyncio.wait_for(listener.stop(), LISTENER_STOP_TIMEOUT)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Qubo real-time connection did not stop cleanly: %s", type(err).__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Log in, discover devices and start the real-time event listener."""
    session = async_get_clientsession(hass)
    auth = QuboAuth(device_id=entry.data[CONF_DEVICE_ID], session=session)
    try:
        await auth.login_with_email(
            entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD], device_attribute="Home Assistant"
        )
        client = QuboClient(auth, session=session)
        devices = [
            d for d in await client.get_all_devices()
            if (d.info.model or "").lower() != "mobile" and not (d.info.name or "").startswith("MobileApp_")
        ]
    except QuboAuthError as err:
        raise ConfigEntryAuthFailed(f"Qubo login failed: {err}") from err
    except (QuboConnectionError, OSError) as err:
        raise ConfigEntryNotReady(f"Cannot reach Qubo cloud: {err}") from err

    rt = QuboRuntime(auth, client, devices)
    rt.candidates = FaceCandidates(hass, entry.entry_id)
    await rt.candidates.async_load()
    names = {d.info.uuid: d.info.name for d in devices}
    unit_uuids = sorted({d.info.unit_uuid for d in devices if d.info.unit_uuid})

    @callback
    def _on_event(ev: Any) -> None:
        data = {
            "device_uuid": ev.device_uuid,
            "device_name": names.get(ev.device_uuid, ev.device_uuid),
            "service": ev.service,
            "event_name": ev.event_name,
            "operation_state": ev.operation_state,
            "parameters": ev.parameters,
            "qubo_timestamp": ev.timestamp,
            "received": time.time(),
        }
        rt.events.appendleft(data)
        _LOGGER.info("Qubo event from %s: %s / %s %s", data["device_name"], ev.service, ev.event_name, ev.parameters)
        hass.bus.async_fire(EVENT_QUBO, data)
        async_dispatcher_send(hass, f"{SIGNAL_EVENT}_{entry.entry_id}", data)

    async def _on_auth_failure() -> None:
        _LOGGER.warning("Qubo session expired; re-logging in")
        try:
            await auth.login_with_email(
                entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD], device_attribute="Home Assistant"
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Qubo re-login failed: %s", err)
            entry.async_start_reauth(hass)

    listener = QuboMqttListener(
        client, unit_uuids=unit_uuids or None, loop=hass.loop, on_auth_failure=_on_auth_failure
    )
    listener.add_event_listener(_on_event)
    try:
        await asyncio.wait_for(listener.start(), LISTENER_START_TIMEOUT)
        rt.connected = True
    except Exception as err:  # noqa: BLE001
        await _stop_listener(listener)
        raise ConfigEntryNotReady(f"Qubo real-time connection failed: {type(err).__name__}: {err}") from err
    rt.listener = listener

    async def _reconnect() -> None:
        rt.reconnecting = True
        rt.connected = False
        try:
            _LOGGER.warning("Qubo real-time connection lost; reconnecting")
            await _stop_listener(listener)
            try:
                await auth.get_valid_access_token()
            except Exception:  # noqa: BLE001
                await auth.login_with_email(
                    entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD], device_attribute="Home Assistant"
                )
            await asyncio.wait_for(listener.start(), LISTENER_START_TIMEOUT)
            rt.connected = True
            _LOGGER.warning("Qubo real-time connection restored")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Qubo reconnect failed (%s); retrying in a minute", type(err).__name__)
        finally:
            rt.unsubscribed_since = None
            rt.reconnecting = False

    @callback
    def _watchdog(_now: Any) -> None:
        """qubopy can stop listening for good (e.g. token refused on reconnect); restart it."""
        if rt.reconnecting:
            return
        if listener.is_running and listener.subscribed:
            rt.unsubscribed_since = None
            rt.connected = True
            return
        if listener.is_running:
            # Give qubopy's own reconnect a chance first.
            now = time.monotonic()
            if rt.unsubscribed_since is None:
                rt.unsubscribed_since = now
            if now - rt.unsubscribed_since < UNSUBSCRIBED_GRACE:
                return
        entry.async_create_background_task(hass, _reconnect(), f"{DOMAIN} reconnect")

    entry.async_on_unload(async_track_time_interval(hass, _watchdog, WATCHDOG_INTERVAL))

    async def _keep_token_fresh(_now: Any) -> None:
        try:
            await auth.get_valid_access_token()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Qubo token refresh failed: %s", err)
            await _on_auth_failure()

    entry.async_on_unload(async_track_time_interval(hass, _keep_token_fresh, timedelta(minutes=20)))

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = rt
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    for d in devices:
        if is_camera_like(d) and hasattr(d, "start_stream"):
            owner = rt.owners[d.info.uuid] = StreamOwner(hass, entry, d)
            entry.async_on_unload(async_dispatcher_connect(hass, f"{SIGNAL_EVENT}_{entry.entry_id}", owner.handle))
            cap = MotionCapture(hass, entry, d, owner)
            entry.async_on_unload(async_dispatcher_connect(hass, f"{SIGNAL_EVENT}_{entry.entry_id}", cap.handle))
            rt.captures.append(cap)

    @callback
    def _stop_live(_event: Any) -> None:
        end_sessions(hass, rt.owners.values())  # open viewers would delay the shutdown

    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _stop_live))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    vision_url = (entry.options.get(CONF_VISION_URL) or "").strip()
    base = history_base(hass, entry.options)
    if vision_url and base:
        for d in devices:
            if is_camera_like(d):
                entry.async_create_background_task(
                    hass, async_backfill(hass, entry.entry_id, d.info.uuid, base, vision_url), f"{DOMAIN} face backfill"
                )
    _LOGGER.info(
        "Qubo connected: %d device(s): %s",
        len(devices),
        ", ".join(f"{d.info.name} ({d.info.model})" for d in devices),
    )
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: Any) -> bool:
    """Allow removing stale devices from the UI."""
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Stop the listener and unload platforms."""
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    rt: QuboRuntime | None = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if rt:
        for cap in rt.captures:
            await cap.async_stop()
        for session in end_sessions(hass, rt.owners.values()):
            await session.async_wait_closed()
        for owner in rt.owners.values():
            await owner.async_shutdown()
    if rt and rt.listener:
        await _stop_listener(rt.listener)
    return ok
