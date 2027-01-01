"""The 物业宝 integration."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol
from homeassistant.core import ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    DOMAIN,
    EVENT_VISITOR_CALL,
    MISSED_CALL_MAX_AGE,
    VISITOR_SEEN_SAVE_INTERVAL,
    VISITOR_SEEN_STORAGE_VERSION,
)
from .api import WuYeBaoClient, _gate_location, _unlock_error_hint
from .rtsp_server import RtspServer, VideoSessionManager

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.LOCK,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.CAMERA,
    Platform.BUTTON,
    Platform.IMAGE,
]

# Visitor auto-open: poll call records and open doors whose switch is ON.
CALL_POLL_INTERVAL = 5.0

# Hub-level sensors (repairs / visitors / face / contents / alarms) refresh.
HUB_POLL_INTERVAL = 60.0


async def _hub_data_poller(
    hass: HomeAssistant,
    client: WuYeBaoClient,
) -> None:
    """Periodically refresh hub-level sensor data.

    Caches repairs, visitor invites, face info, homepage contents and alarm
    records on ``client.hub_data``; the hub sensors read it on every poll.
    """
    _LOGGER.info("Hub data poller started")
    while True:
        try:
            tasks = {
                "repairs": client.get_repairs(),
                "visitors": client.get_invite_visitors(),
                "face": client.get_face_info(),
                "contents": client.get_contents(),
                "alarms": client.get_alarms(),
                "call_records": client.get_calls(page=1, page_size=200),
            }
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)
            for key, res in zip(tasks, results, strict=False):
                if isinstance(res, Exception):
                    _LOGGER.debug("Hub data %s error: %s", key, res)
                else:
                    client.hub_data[key] = res
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - polling must never die
            _LOGGER.debug("Hub poll error: %s", err)
        await asyncio.sleep(HUB_POLL_INTERVAL)


async def _visitor_call_poller(
    hass: HomeAssistant,
    client: WuYeBaoClient,
    auto_open_state: dict[str, bool],
    gates: list[dict[str, Any]],
    entry_id: str = "",
) -> None:
    """Poll call records; fire visitor-call events and auto-open gates.

    The last-seen call token of every gate is persisted (``Store``), so a
    restart no longer silently drops the calls that arrived while Home
    Assistant was down: if the stored snapshot is at most
    ``MISSED_CALL_MAX_AGE`` seconds old and a gate already shows a different
    call, that call is replayed as an event with ``recovered: true`` - but the
    door is NOT auto-opened (the visitor has most likely left by then).

    Without a usable stored snapshot the poller only learns the current call
    tokens (so an old call is never re-triggered).  Afterwards, whenever a NEW
    call token appears for a gate the poller:

    1. validates the call belongs to the owner's OWN unit before doing
       anything (issue #1: community-wide spam).  Unit doors are verified
       against the server-side binding-code filtered call list; wall gates
       (no unitId) are community entrances and always pass;
    2. fires the ``wuyebao_visitor_call`` event so automations can notify
       precisely for the owner's unit;
    3. opens the door if that gate's "来访自动开门" switch is ON.
    """
    _LOGGER.info("Visitor auto-open poller started for %d gates", len(gates))
    store: Store | None = None
    seen: dict[str, str] = {}
    saved_at = 0.0
    if entry_id:
        store = Store(
            hass, VISITOR_SEEN_STORAGE_VERSION, f"{DOMAIN}.visitor_seen.{entry_id}"
        )
        try:
            stored = await store.async_load() or {}
            seen = {str(k): str(v) for k, v in (stored.get("seen") or {}).items()}
            saved_at = float(stored.get("saved_at") or 0)
            _LOGGER.info(
                "Loaded %d persisted visitor call tokens (saved %s)",
                len(seen),
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(saved_at))
                if saved_at
                else "never",
            )
        except Exception as err:  # noqa: BLE001 - never block setup on storage
            _LOGGER.debug("Visitor seen store load failed: %s", err)
            seen = {}
            saved_at = 0.0
    # Runtime counters surfaced by the "访客呼叫监测" diagnostics sensor.
    stats: dict[str, Any] = hass.data[DOMAIN].setdefault(
        "visitor_poll_stats",
        {
            "polls": 0,
            "events": 0,
            "recovered": 0,
            "persisted": 0,
            "saved_at": None,
            "errors": 0,
            "last_poll": None,
            "last_event": None,
            "last_event_gate": None,
            "last_error": None,
        },
    )
    stats["persisted"] = len(seen)
    if saved_at:
        stats["saved_at"] = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(saved_at)
        )
    first_pass = True
    last_save = time.monotonic()
    while True:
        try:
            # Server-side filtered list: ONLY the calls addressed to the
            # owner's own flat (binding code filter, HACS review round 2).
            # Without a binding code we must NOT fall back to the community
            # list - that would treat every household's call as our own.
            unit_calls: list[dict[str, Any]] = []
            if client.binding_code:
                try:
                    unit_calls = await client.get_calls(
                        page=1, page_size=200, call_number=client.binding_code
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Own-unit call fetch failed: %s", err)
                    unit_calls = []
            unit_tokens = {client._call_token(c) for c in unit_calls}
            stats["polls"] = int(stats.get("polls") or 0) + 1
            stats["last_poll"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            per_gate = await client.get_latest_calls_per_gate(gates)
            tokens_dirty = False
            for gid, call in per_gate.items():
                token = client._call_token(call)
                prev = seen.get(gid)
                # Call that appeared while HA was down: replay it (event only,
                # no auto-open) when the downtime window is still short.
                recovered = (
                    first_pass
                    and prev is not None
                    and token != prev
                    and bool(saved_at)
                    and (time.time() - saved_at) <= MISSED_CALL_MAX_AGE
                )
                if prev is None:
                    seen[gid] = token
                    tokens_dirty = True
                    continue
                if token == prev:
                    continue
                seen[gid] = token
                tokens_dirty = True
                gate = next(
                    (
                        g
                        for g in gates
                        if str(
                            g.get("id")
                            or g.get("uid")
                            or g.get("deviceNumber")
                            or "unknown"
                        )
                        == gid
                    ),
                    None,
                )
                if gate is None:
                    continue
                # HACS review round 2: EVERY gate (unit doors AND wall
                # gates) only reacts to calls addressed to the owner's own
                # flat.  Wall gates are shared entrances too - opening them
                # for another household's visitor is wrong.  If the call
                # cannot be verified as ours, do nothing.
                own_unit = token in unit_tokens
                if not own_unit:
                    _LOGGER.debug(
                        "Call at gate %s belongs to another unit - ignored", gid
                    )
                    continue
                ts = next(
                    (
                        call.get(k)
                        for k in (
                            "createTime",
                            "callTime",
                            "time",
                            "visitTime",
                            "createDate",
                        )
                        if call.get(k)
                    ),
                    None,
                )
                alias = gate.get("alias") or gate.get("name") or ""
                location = _gate_location(gate)
                hass.bus.async_fire(
                    EVENT_VISITOR_CALL,
                    {
                        "gate_id": gid,
                        "gate_name": alias,
                        "device_number": call.get("deviceNumber"),
                        "devices_type": call.get("devicesType"),
                        "unit_id": call.get("unitId") or gate.get("unitId"),
                        "building_id": call.get("buildingId") or gate.get("buildingId"),
                        "call_type": call.get("callType"),
                        "time": ts,
                        "image_url": call.get("imageUrl"),
                        "location": location["位置"],
                        "building": location["building"],
                        "unit": location["unit"],
                        "floor": location["floor"],
                        "is_unit_door": bool(gate.get("unitId")),
                        "recovered": recovered,
                    },
                )
                if recovered:
                    _LOGGER.info(
                        "Visitor call at gate %s (own unit, recovered after restart)",
                        gid,
                    )
                    stats["recovered"] = int(stats.get("recovered") or 0) + 1
                else:
                    _LOGGER.info("Visitor call at gate %s (own unit)", gid)
                stats["events"] = int(stats.get("events") or 0) + 1
                stats["last_event"] = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime()
                )
                stats["last_event_gate"] = alias or gid
                if recovered:
                    # Deliberately never auto-open a door for a call that was
                    # ring-buffered by a restart: the visitor has probably
                    # already left, and opening a shared entrance minutes
                    # later is worse than missing the bell.
                    if auto_open_state.get(gid):
                        _LOGGER.info(
                            "Recovered call at gate %s -> auto open skipped", gid
                        )
                    continue
                if auto_open_state.get(gid):
                    _LOGGER.info("Visitor call at gate %s -> auto open", gid)
                    started = time.monotonic()
                    ok = True
                    error = ""
                    try:
                        await client.open_door_sip(gate, trigger="自动")
                    except Exception as err:  # noqa: BLE001
                        ok = False
                        error = str(err)
                        _LOGGER.warning("Auto-open gate %s failed: %s", gid, err)
                    client.note_auto_open(ok)
                    unlock = client.unlock_stats(gate)
                    hass.data[DOMAIN].setdefault("auto_open_stats", {})[gid] = {
                        "ok": ok,
                        "time": time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime()
                        ),
                        "duration": round(time.monotonic() - started, 2),
                        "attempts": unlock.get("attempts"),
                        "error": error or unlock.get("error"),
                    }
                    switch = (
                        hass.data[DOMAIN].get("auto_open_switches", {}).get(gid)
                    )
                    if switch is not None:
                        switch.async_write_ha_state()
            if store is not None and (
                tokens_dirty
                or (time.monotonic() - last_save) >= VISITOR_SEEN_SAVE_INTERVAL
            ):
                try:
                    saved_at = time.time()
                    last_save = time.monotonic()
                    await store.async_save(
                        {"seen": seen, "saved_at": saved_at}
                    )
                    stats["persisted"] = len(seen)
                    stats["saved_at"] = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(saved_at)
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Visitor seen store save failed: %s", err)
            first_pass = False
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - polling must never die
            stats["errors"] = int(stats.get("errors") or 0) + 1
            stats["last_error"] = f"{type(err).__name__}: {err}"
            # Log with traceback: a silent debug-level message previously hid
            # a NameError that disabled the event and auto-open entirely.
            _LOGGER.exception("Visitor call poll error")
        await asyncio.sleep(CALL_POLL_INTERVAL)


SERVICE_OPEN_DOOR = "open_door"

OPEN_DOOR_SCHEMA = vol.Schema(
    {
        vol.Optional("gate"): cv.string,
        vol.Optional("entry_id"): cv.string,
    }
)


def _entry_clients(hass: HomeAssistant, entry_id: str | None) -> dict[str, Any]:
    """Return {entry_id: client} for the loaded 物业宝 config entries."""
    data = hass.data.get(DOMAIN, {})
    return {
        key: value
        for key, value in data.items()
        if isinstance(value, WuYeBaoClient)
        and (entry_id is None or key == entry_id)
    }


def _pick_gate(gates: list[dict[str, Any]], needle: str) -> dict[str, Any]:
    """Match a gate by id, device number or human name/alias."""
    text = needle.strip()
    for gate in gates:
        if text == str(gate.get("id") or ""):
            return gate
    for gate in gates:
        if text == str(gate.get("deviceNumber") or ""):
            return gate
    lowered = text.lower()
    for gate in gates:
        for key in ("alias", "name"):
            if lowered == str(gate.get(key) or "").strip().lower():
                return gate
    matches = [
        gate
        for gate in gates
        if lowered in str(gate.get("alias") or gate.get("name") or "").lower()
    ]
    if len(matches) == 1:
        return matches[0]
    raise ServiceValidationError(
        f"找不到唯一的门禁：{needle}"
        + (f"（匹配到 {len(matches)} 个）" if matches else "")
    )


async def _async_handle_open_door(call: ServiceCall) -> dict[str, Any]:
    """Open a door by gate name / id, returning the SIP unlock result."""
    needle = str(call.data.get("gate") or "").strip()
    clients = _entry_clients(call.hass, call.data.get("entry_id"))
    if not clients:
        raise HomeAssistantError("物业宝集成未加载，无法开门")
    if not needle:
        raise ServiceValidationError("缺少参数 gate（门禁名称或 ID）")
    last_error: Exception | None = None
    for client in clients.values():
        try:
            gates = await client.ensure_gates()
        except Exception as err:  # noqa: BLE001
            last_error = err
            continue
        gate = _pick_gate(list(gates or []), needle)
        label = str(gate.get("alias") or gate.get("name") or needle)
        payload: dict[str, Any] = {
            "gate": label,
            "gate_id": str(gate.get("id") or ""),
            "device_number": str(gate.get("deviceNumber") or ""),
        }
        try:
            result = await client.open_door_sip(gate, trigger="服务")
        except Exception as err:  # noqa: BLE001 - reported through the response
            # A door that refuses to open is a result, not a crashed service
            # call: automations get ``ok: false`` plus the retry detail instead
            # of an exception that aborts the whole script.
            last = client.unlock_stats(gate)
            payload.update(
                {
                    "ok": False,
                    "attempts": last.get("attempts"),
                    "duration": last.get("duration"),
                    "error": str(err),
                    "error_hint": _unlock_error_hint(str(err)),
                    "result": None,
                }
            )
            return payload
        last = client.unlock_stats(gate)
        payload.update(
            {
                "ok": True,
                "attempts": last.get("attempts"),
                "duration": last.get("duration"),
                "error": None,
                "error_hint": None,
                "result": result,
            }
        )
        return payload
    raise HomeAssistantError(f"获取门禁列表失败：{last_error}")


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the domain-level door service once per HA start."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_OPEN_DOOR,
        _async_handle_open_door,
        schema=OPEN_DOOR_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up 物业宝 from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    session = async_get_clientsession(hass)
    client = WuYeBaoClient(
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        session=session,
    )
    # Owner's flat number is derived automatically by the API client from the
    # bindingCode (RM-...-<floor>-<room>) fetched after login - there is no
    # manual 房间号 field anymore.  Fall back to a legacy value if the user
    # configured one before v7.0.4 and auto-resolution failed.
    client.room = (entry.data.get("room") or "").strip() or None
    if client.room:
        _LOGGER.info("Room from legacy config: %s", client.room)

    try:
        await client.login()
        _phone = str(client.username or "")
        _masked = f"{_phone[:3]}****{_phone[-4:]}" if len(_phone) >= 8 and _phone.isdigit() else _phone
        _LOGGER.info("Logged in as %s, community: %s", _masked, client.community_name)
        _LOGGER.info("SIP token: %s", "obtained" if client.sip_jwt else "not available")
        # Fetch owner info (contains bindingCode for camera call records and
        # auto-resolves the owner's room for elevator/户户通 calls).
        try:
            await client.get_owners()
        except Exception as err:
            _LOGGER.warning("Failed to get owner info: %s", err)
    except Exception as err:
        # Transient upstream/network failures must be retried by Home
        # Assistant instead of failing the entry: raising ConfigEntryNotReady
        # puts the entry in "retrying" state and shows the reason in the UI,
        # so a short cloud hiccup at boot does not look like a broken
        # integration in the log.
        raise ConfigEntryNotReady(f"登录失败: {err}") from err

    hass.data[DOMAIN][entry.entry_id] = client

    # Pre-warm the gate list right after login and share it across platforms
    # (lock/sensor/switch/camera/button all read the same cached list), so a
    # transient API failure during parallel setup cannot leave some platforms
    # with an empty door list.
    try:
        await client.ensure_gates()
        _LOGGER.info("Pre-warmed gate list: %d gates", len(client.gates or []))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Pre-warm gate list failed: %s", err)

    # Remove legacy "查看监控" button entities (button platform removed in
    # 6.6.6; live monitoring is exposed directly by the camera entities).
    ent_reg = er.async_get(hass)
    for entity_id, ent in list(ent_reg.entities.items()):
        if (
            ent.config_entry_id == entry.entry_id
            and ent.unique_id
            and (
                ent.unique_id.startswith(f"{entry.entry_id}_monitor_")
                # legacy "流地址" sensors removed in 6.6.8 (RTSP URL now
                # exposed as an attribute on the 实时监控 camera entity)
                or ent.unique_id.startswith(f"{entry.entry_id}_stream_")
                # legacy 人脸信息/呼叫记录 sensors replaced by image
                # entities in 7.0.4 (same feature, now shows the picture)
                or ent.unique_id.startswith(f"{entry.entry_id}_face")
                or ent.unique_id.startswith(f"{entry.entry_id}_call_records")
            )
        ):
            ent_reg.async_remove(entity_id)

    # Live video: RTSP server + session manager.  Shared across config
    # entries (multiple user accounts) so the second entry reuses the already
    # bound server instead of fighting for the same port.
    manager: VideoSessionManager | None = hass.data[DOMAIN].get("video_manager")
    rtsp_server: RtspServer | None = hass.data[DOMAIN].get("rtsp_server")
    if manager is None:
        manager = VideoSessionManager()
        rtsp_server = RtspServer(manager)
        hass.data[DOMAIN]["video_manager"] = manager
        hass.data[DOMAIN]["rtsp_server"] = rtsp_server
    # After a config-entry reload the old server object may still be cached
    # here but already stopped (see async_unload_entry) - restart it so live
    # camera streams keep working (v7.0.7 fix).
    if rtsp_server is not None and rtsp_server._server is None:
        if not await rtsp_server.start():
            _LOGGER.warning(
                "RTSP server could not bind %s:%s - live camera streams disabled",
                rtsp_server._host,
                rtsp_server._port,
            )
        else:
            # Watchdog: rebuild monitor sessions whose RTP stream went silent
            # (gates stop pushing video after ~30s -> picture freezes).
            manager.start_watchdog()

    # Door-action counters survive a restart (the "门禁执行监测" sensor and the
    # per-lock "最近开门结果" attributes stay meaningful across reboots).
    door_store: Store = Store(
        hass, 1, f"{DOMAIN}.door_stats.{entry.entry_id}"
    )
    try:
        saved_door = await door_store.async_load()
    except Exception as err:  # noqa: BLE001 - never block setup on storage
        _LOGGER.debug("Door stats load failed: %s", err)
        saved_door = None
    if saved_door:
        client.restore_door_stats(saved_door)

    def _persist_door_stats() -> None:
        hass.async_create_task(
            door_store.async_save(client.door_stats_snapshot())
        )

    client.set_persist_callback(_persist_door_stats)

    # Visitor auto-open: per-gate switch state (isolated per config entry so
    # multiple users never share state) + call poller.
    auto_open_store: dict[str, dict[str, bool]] = hass.data[DOMAIN].setdefault("auto_open", {})
    auto_open_state: dict[str, bool] = auto_open_store.setdefault(entry.entry_id, {})
    try:
        poll_gates = await client.get_gates()
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Failed to get gates for auto-open poller: %s", err)
        poll_gates = []
    poll_task = entry.async_create_background_task(
        hass,
        _visitor_call_poller(
            hass, client, auto_open_state, poll_gates, entry.entry_id
        ),
        "wuyebao-visitor-auto-open",
    )
    hass.data[DOMAIN]["visitor_poll_task"] = poll_task

    # Hub-level sensor data poller (repairs / visitors / face / contents / alarms)
    hub_task = entry.async_create_background_task(
        hass,
        _hub_data_poller(hass, client),
        "wuyebao-hub-data",
    )
    hass.data[DOMAIN]["hub_poll_task"] = hub_task

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        # stop the visitor auto-open poller
        poll_task = hass.data[DOMAIN].get("visitor_poll_task")
        if poll_task:
            poll_task.cancel()
        # stop the hub data poller
        hub_task = hass.data[DOMAIN].get("hub_poll_task")
        if hub_task:
            hub_task.cancel()
        # stop live video sessions / RTSP server
        rtsp_server = hass.data[DOMAIN].get("rtsp_server")
        manager = hass.data[DOMAIN].get("video_manager")
        if manager:
            await manager.shutdown()
        if rtsp_server:
            await rtsp_server.stop()
        # Critical: drop the shared video resources so a config-entry reload
        # re-binds the RTSP port.  Keeping them in hass.data would make
        # async_setup_entry skip rtsp_server.start() and leave every live
        # camera stream dead (v7.0.7 fix).
        hass.data[DOMAIN].pop("rtsp_server", None)
        hass.data[DOMAIN].pop("video_manager", None)
        # Drop media caches now instead of waiting for garbage collection.
        for entity in hass.data[DOMAIN].pop("media_cache_entities", []):
            try:
                entity.clear_media_cache()
            except Exception:  # noqa: BLE001 - cleanup must never block unload
                pass
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok
