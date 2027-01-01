"""Sensor platform for 物业宝."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .api import WuYeBaoClient, _health_issues
from .rtsp_server import RTSP_PORT

_LOGGER = logging.getLogger(__name__)

# Keep strong references to backfill tasks so they are not garbage-collected.
_BACKFILL_TASKS: list[asyncio.Task] = []


def _schedule_backfill(coro: Any) -> None:
    """Schedule a gate-list backfill coroutine and keep it alive."""
    task = asyncio.ensure_future(coro)
    _BACKFILL_TASKS.append(task)
    task.add_done_callback(_BACKFILL_TASKS.remove)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up 物业宝 sensors based on a config entry."""
    client: WuYeBaoClient = hass.data[DOMAIN][entry.entry_id]

    # The built-in RTSP server binds 127.0.0.1 only (HACS review: no
    # unauthenticated LAN exposure).  Advertise the loopback address and
    # note it is only reachable from the Home Assistant host itself.
    rtsp_host = "127.0.0.1"

    entities = [
        WuYeBaoCommunitySensor(client, entry.entry_id),
        WuYeBaoUserSensor(client, entry.entry_id),
        WuYeBaoRepairSensor(client, entry.entry_id),
        WuYeBaoVisitorSensor(client, entry.entry_id),
        WuYeBaoNoticeSensor(client, entry.entry_id),
        WuYeBaoAlarmSensor(client, entry.entry_id),
        WuYeBaoImageStatsSensor(client, entry.entry_id),
        WuYeBaoVisitorPollSensor(entry.entry_id),
        WuYeBaoStreamSessionSensor(entry.entry_id),
        WuYeBaoDoorActivitySensor(client, entry.entry_id),
        WuYeBaoIncidentSensor(client, entry.entry_id),
        WuYeBaoHealthOverviewSensor(client, entry.entry_id),
    ]

    # One stream-address sensor per gate device (mounted on the same device
    # as the lock/camera entities).  Uses the same stable gate id as lock.py.
    try:
        gates = await client.ensure_gates()
        _LOGGER.info("Found %d gates for sensors", len(gates))
    except Exception as err:  # noqa: BLE001 - gate list is best-effort
        _LOGGER.error("Failed to get gates for sensors: %s", err)
        gates = []
    entities.extend(
        sensor
        for gate in gates
        for sensor in (
            WuYeBaoGateStreamSensor(client, entry.entry_id, gate, rtsp_host),
            WuYeBaoGateIdSensor(client, entry.entry_id, gate),
        )
    )

    async_add_entities(entities)

    if not gates:
        # Transient API hiccup right after HA restart: retry later so the
        # per-gate sensors are created once the cached list becomes available.
        _schedule_backfill(
            _retry_add_sensors(hass, client, entry.entry_id, rtsp_host, async_add_entities)
        )


async def _retry_add_sensors(
    hass: HomeAssistant,
    client: WuYeBaoClient,
    entry_id: str,
    rtsp_host: str,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Re-add per-gate sensors after a transient empty gate list at setup."""
    for delay in (45, 120, 300):
        await asyncio.sleep(delay)
        try:
            gates = await client.ensure_gates()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Retry sensors: failed to fetch gates: %s", err)
            continue
        if not gates:
            _LOGGER.warning("Retry sensors: gate list still empty (delay %ss)", delay)
            continue
        _LOGGER.info("Retry sensors: adding %d gate sensors", len(gates))
        async_add_entities(
            sensor
            for gate in gates
            for sensor in (
                WuYeBaoGateStreamSensor(client, entry_id, gate, rtsp_host),
                WuYeBaoGateIdSensor(client, entry_id, gate),
            )
        )
        return


class WuYeBaoCommunitySensor(SensorEntity):
    """Community info sensor."""

    _attr_has_entity_name = True
    _attr_name = "小区信息"
    _attr_icon = "mdi:home-city"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._attr_unique_id = f"{entry_id}_community"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    @property
    def native_value(self) -> str:
        """Return the state of the sensor."""
        return self._client.community_name or "未知小区"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        return {
            "community_id": self._client.community_id,
            "community_code": self._client.community_code,
            "owner_id": self._client.owner_id,
        }


class WuYeBaoUserSensor(SensorEntity):
    """User info sensor."""

    _attr_has_entity_name = True
    _attr_name = "用户信息"
    _attr_icon = "mdi:account"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._attr_unique_id = f"{entry_id}_user"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    @property
    def native_value(self) -> str:
        """Return a MASKED phone number (privacy: HACS review)."""
        phone = str(self._client.username or "")
        if len(phone) >= 8 and phone.isdigit():
            return f"{phone[:3]}****{phone[-4:]}"
        return phone

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        return {
            "user_id": self._client.user_id,
        }


def _build_gate_device_name(client: WuYeBaoClient, gate: dict[str, Any]) -> str:
    """Build a human-friendly device name from gate data (same as lock.py)."""
    alias = gate.get("alias", "")
    if alias:
        return alias
    community = gate.get("communityName") or client.community_name or ""
    area = gate.get("areaName", "")
    building = gate.get("buildingName", "")
    unit = gate.get("unitName", "")
    device_number = gate.get("deviceNumber", "")
    gate_type = gate.get("type", "")
    parts = []
    if community:
        parts.append(community)
    if area:
        parts.append(area)
    if building:
        parts.append(building)
    if unit:
        parts.append(unit)
    if gate_type == "wall":
        parts.append("围墙门")
    if device_number:
        parts.append(f"门口机{device_number}")
    return " ".join(parts) if parts else f"门禁-{device_number or gate.get('id', 'unknown')}"


def _gate_device_info(client: WuYeBaoClient, entry_id: str, gate: dict[str, Any]) -> DeviceInfo:
    """Device info matching lock.py / camera.py so entities merge under the gate device."""
    gate_id = str(
        gate.get("id") or gate.get("uid") or gate.get("deviceNumber") or "unknown"
    )
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry_id}_{gate_id}")},
        name=_build_gate_device_name(client, gate),
        manufacturer="深圳家和云联",
        model="物业宝 门禁设备",
    )


class WuYeBaoGateStreamSensor(SensorEntity):
    """Stream-address sensor attached to each gate device.

    Exposes the RTSP stream address (rtsp://<host>:8556/<gate-id>) for
    go2rtc / ffmpeg.  The device is shared with the lock/camera entities of
    the same gate so it appears mounted under the gate device.
    """

    _attr_has_entity_name = True
    _attr_name = "门禁流媒体地址"
    _attr_icon = "mdi:video-stream"

    def __init__(
        self,
        client: WuYeBaoClient,
        entry_id: str,
        gate: dict[str, Any],
        rtsp_host: str,
    ) -> None:
        """Initialize the sensor."""
        self._client = client
        self._gate = gate
        self._rtsp_host = rtsp_host
        gate_id = str(
            gate.get("id") or gate.get("uid") or gate.get("deviceNumber") or "unknown"
        )
        self._gate_id = gate_id
        self._rtsp_url = f"rtsp://{rtsp_host}:{RTSP_PORT}/{gate_id}"
        self._attr_unique_id = f"{entry_id}_gate_{gate_id}_gateid"
        # Same identifiers as lock.py / camera.py so this sensor mounts on the
        # gate device instead of creating a new one.
        self._attr_device_info = _gate_device_info(client, entry_id, gate)

    @property
    def native_value(self) -> str:
        """Return the RTSP stream address for this gate."""
        return self._rtsp_url

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        return {
            "gate_id": self._gate_id,
            "rtsp_url": self._rtsp_url,
            "rtsp_host": self._rtsp_host,
            "rtsp_port": RTSP_PORT,
            "gate_uid": self._gate.get("uid"),
            "device_number": self._gate.get("deviceNumber"),
            "gate_type": self._gate.get("type"),
            "building_name": self._gate.get("buildingName"),
            "unit_name": self._gate.get("unitName"),
            "area_name": self._gate.get("areaName"),
            "community_name": self._gate.get("communityName"),
        }


class WuYeBaoGateIdSensor(SensorEntity):
    """Gate-ID sensor attached to each gate device.

    Exposes the stable gate id used by the SIP monitor / door unlock, handy
    for automations and diagnostics (e.g. building rtsp://host:8556/<gate-id>
    streams).  Mounted on the same gate device as the stream sensor / lock /
    cameras.
    """

    _attr_has_entity_name = True
    _attr_name = "gate-id"
    _attr_icon = "mdi:identifier"
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        client: WuYeBaoClient,
        entry_id: str,
        gate: dict[str, Any],
    ) -> None:
        """Initialize the sensor."""
        self._client = client
        self._gate = gate
        gate_id = str(
            gate.get("id") or gate.get("uid") or gate.get("deviceNumber") or "unknown"
        )
        self._gate_id = gate_id
        self._attr_unique_id = f"{entry_id}_gate_{gate_id}_id"
        # Same identifiers as lock.py / camera.py so this sensor mounts on the
        # gate device instead of creating a new one.
        self._attr_device_info = _gate_device_info(client, entry_id, gate)

    @property
    def native_value(self) -> str:
        """Return the stable gate id for this gate."""
        return self._gate_id

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        return {
            "rtsp_url": f"rtsp://127.0.0.1:{RTSP_PORT}/{self._gate_id}",
            "gate_uid": self._gate.get("uid"),
            "device_number": self._gate.get("deviceNumber"),
            "gate_type": self._gate.get("type"),
            "building_name": self._gate.get("buildingName"),
            "unit_name": self._gate.get("unitName"),
            "area_name": self._gate.get("areaName"),
            "community_name": self._gate.get("communityName"),
        }


class _WuYeBaoHubSensor(SensorEntity):
    """Base class for hub-level sensors (mounted on the 物业宝 主站 device).

    Data is cached on the API client by the hub poller in __init__.py and
    read here on every HA poll (default 30 s).
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:home"

    def __init__(self, client: WuYeBaoClient, entry_id: str, key: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._key = key
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )
        self._attr_native_value: Any = None
        self._attr_extra_state_attributes: dict[str, Any] = {}

    async def async_update(self) -> None:
        """Refresh state from the client cache (fresh data is fetched by the
        hub poller in __init__.py)."""
        data = self._client.hub_data.get(self._key)
        self._attr_native_value = self._value_from(data)
        self._attr_extra_state_attributes = self._attrs_from(data)

    def _value_from(self, data: Any) -> Any:
        raise NotImplementedError

    def _attrs_from(self, data: Any) -> dict[str, Any]:
        return {}


class WuYeBaoVisitorPollSensor(SensorEntity):
    """Diagnostics sensor: visitor-call poller health and activity.

    Primary value = visitor-call events fired since start. Attributes expose
    poll cadence, the last event (time + gate), how many calls were replayed
    after a restart (``recovered``) and poller errors, so "为什么没有触发访客
    事件" can be answered from one entity.
    """

    _attr_has_entity_name = True
    _attr_name = "访客呼叫监测"
    _attr_icon = "mdi:doorbell-video"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry_id: str) -> None:
        """Initialize the sensor."""
        self._attr_unique_id = f"{entry_id}_visitor_poll_stats"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    async def async_update(self) -> None:
        """Read the counters kept by the visitor-call poller."""
        stats = self.hass.data.get(DOMAIN, {}).get("visitor_poll_stats", {})
        self._attr_native_value = stats.get("events", 0)
        self._attr_extra_state_attributes = {
            "轮询次数": stats.get("polls"),
            "最近轮询时间": stats.get("last_poll"),
            "最近呼叫时间": stats.get("last_event"),
            "最近呼叫门": stats.get("last_event_gate"),
            "重启补发次数": stats.get("recovered", 0),
            "已存令牌数": stats.get("persisted", 0),
            "上次存活时间": stats.get("saved_at"),
            "错误次数": stats.get("errors"),
            "最近错误": stats.get("last_error"),
        }


class WuYeBaoDoorActivitySensor(SensorEntity):
    """Diagnostics sensor: door action results (manual + auto-open).

    Primary value = door actions attempted since start. Attributes split
    success/failure, average duration, the last action (gate + result +
    attempts + error) and the auto-open / SIP-token-refresh failure counts,
    so "门到底开开过没有、为什么没开" needs no log digging.
    """

    _attr_has_entity_name = True
    _attr_name = "门禁执行监测"
    _attr_icon = "mdi:door-open"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "次"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._attr_unique_id = f"{entry_id}_door_activity_stats"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    async def async_update(self) -> None:
        """Read the aggregate door-action counters from the API client."""
        stats = self._client.door_stats()
        last = stats.get("last") or {}
        self._attr_native_value = stats.get("total", 0)
        self._attr_extra_state_attributes = {
            "累计成功": stats.get("ok"),
            "累计失败": stats.get("fail"),
            "成功率": (
                f"{stats['success_rate']}%" if stats.get("success_rate") is not None else None
            ),
            "平均耗时": stats.get("avg_duration"),
            "最近开门门": last.get("gate"),
            "最近开门结果": (
                "成功" if last.get("ok") else ("失败" if last else None)
            ),
            "最近开门时间": last.get("time"),
            "最近开门耗时": last.get("duration"),
            "最近开门尝试次数": last.get("attempts"),
            "最近开门错误": last.get("error"),
            "自动开门次数": stats.get("auto"),
            "自动开门失败": stats.get("auto_fail"),
            "SIP令牌刷新失败": stats.get("token_refresh_fail"),
            "被抑制的重复请求": stats.get("suppressed"),
            "按门统计": stats.get("per_gate") or [],
            "成功率最低的门": (stats.get("per_gate") or [{}])[0].get("gate"),
            "连续失败的门": stats.get("failing_gates") or [],
            "长期未成功的门": stats.get("stale_gates") or [],
            "长期未成功门数": len(stats.get("stale_gates") or []),
            "最近开门记录": stats.get("history") or [],
            "记录条数": len(stats.get("history") or []),
            "开门事故": stats.get("incidents") or [],
            "事故数": len(stats.get("incidents") or []),
            "未恢复事故": [
                row
                for row in (stats.get("incidents") or [])
                if row.get("状态") == "未恢复"
            ],
            "未恢复事故数": len(
                [
                    row
                    for row in (stats.get("incidents") or [])
                    if row.get("状态") == "未恢复"
                ]
            ),
            "成功率偏低的门": stats.get("degrading_gates") or [],
            "成功率偏低门数": len(stats.get("degrading_gates") or []),
            "按来源统计": stats.get("by_trigger") or [],
            "自动开门成功率": (
                round(
                    (int(stats.get("auto") or 0) - int(stats.get("auto_fail") or 0))
                    / int(stats.get("auto") or 1)
                    * 100,
                    1,
                )
                if int(stats.get("auto") or 0)
                else None
            ),
            "重试开门次数": sum(
                int(row.get("成功") or 0) + int(row.get("失败") or 0)
                for row in (stats.get("by_trigger") or [])
                if row.get("来源") == "重试按钮"
            ),
        }


class WuYeBaoIncidentSensor(SensorEntity):
    """Diagnostics sensor: only the door incidents, nothing else.

    The 门禁执行监测 sensor carries 30+ attributes; on a phone that is a wall
    of text, and an automation template has to wade through it. This entity
    answers one question — "is a door broken right now, and for how long" —
    with the unrecovered count as its state, so a dashboard card or a
    notification can just read it.
    """

    _attr_has_entity_name = True
    _attr_name = "开门事故监测"
    _attr_icon = "mdi:alert-decagram-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "个"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._attr_unique_id = f"{entry_id}_door_incidents"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    async def async_update(self) -> None:
        """Publish incidents and how long the broken ones have been broken."""
        incidents = self._client.door_stats().get("incidents") or []
        open_rows = [row for row in incidents if row.get("状态") == "未恢复"]
        self._attr_native_value = len(open_rows)
        self._attr_extra_state_attributes = {
            "状态": "有未恢复事故" if open_rows else "正常",
            "事故数": len(incidents),
            "未恢复事故数": len(open_rows),
            "未恢复事故": open_rows,
            "开门事故": incidents,
            "最近事故": incidents[0] if incidents else None,
            "说明": (
                "状态值 = 未恢复的事故个数；已恢复的只留在 开门事故 里"
                "（持续分钟 为坏了多久，未恢复的看 已持续分钟）"
            ),
        }


class WuYeBaoHealthOverviewSensor(SensorEntity):
    """Diagnostics sensor: one number telling whether anything needs a look.

    Primary value = number of abnormal items across the other diagnostics
    (door failures/streaks, stale doors, image download failures, visitor
    poller errors, RTSP rate-limiting). 0 means everything looks normal;
    attributes list the items themselves so the dashboard needs a single
    entity instead of four.
    """

    _attr_has_entity_name = True
    _attr_name = "集成健康度"
    _attr_icon = "mdi:shield-check"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "项"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._attr_unique_id = f"{entry_id}_health_overview"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    async def async_update(self) -> None:
        """Aggregate the other diagnostics into a single issue count."""
        manager = self.hass.data.get(DOMAIN, {}).get("video_manager")
        sessions = manager.stats() if manager is not None else None
        visitor = self.hass.data.get(DOMAIN, {}).get("visitor_poll_stats", {})
        stats = self._client.door_stats()
        issues = _health_issues(
            stats,
            self._client.image_download_stats(),
            sessions,
            visitor,
            stats,
        )
        self._attr_native_value = len(issues)
        self._attr_extra_state_attributes = {
            "状态": "正常" if not issues else "需关注",
            "异常项": issues,
            "异常项数": len(issues),
            "检查项": [
                "门禁连续失败",
                "门禁长期未成功",
                "图片下载失败",
                "访客轮询出错",
                "串流被限流",
                "串流会话重建中",
                "自动开门失败率偏高",
                "门禁成功率偏低",
            ],
        }


class WuYeBaoStreamSessionSensor(SensorEntity):
    """Diagnostics sensor: built-in RTSP session health.

    Primary value = sessions currently held open. Attributes expose subscriber
    count, how many sessions already deliver media, lifetime create/rebuild/
    rate-limit/idle-close counters and how many gates are addressable. A value
    hovering near the gate count with ``累计新建`` climbing forever means
    sessions are leaking (SIP calls never closed), which eventually makes the
    door device refuse new calls.
    """

    _attr_has_entity_name = True
    _attr_name = "串流会话监测"
    _attr_icon = "mdi:video-switch"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "个"

    def __init__(self, entry_id: str) -> None:
        """Initialize the sensor."""
        self._attr_unique_id = f"{entry_id}_rtsp_session_stats"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    async def async_update(self) -> None:
        """Read the counters kept by the RTSP session manager."""
        manager = self.hass.data.get(DOMAIN, {}).get("video_manager")
        if manager is None:
            self._attr_native_value = 0
            self._attr_extra_state_attributes = {
                "串流服务": "未启动",
                "活跃会话数": 0,
                "订阅者数": 0,
            }
            return
        stats = manager.stats()
        self._attr_native_value = stats.get("active", 0)
        self._attr_extra_state_attributes = {
            "串流服务": "运行中",
            "活跃会话数": stats.get("active"),
            "订阅者数": stats.get("subscribers"),
            "已出流会话数": stats.get("with_media"),
            "可拉流设备数": stats.get("stream_addressable"),
            "正在重建会话数": stats.get("restarting"),
            "累计新建会话": stats.get("created"),
            "累计看门狗重建": stats.get("rebuilds"),
            "累计限流关闭": stats.get("rate_limited"),
            "累计空闲关闭": stats.get("idle_closed"),
            "累计断开关闭": stats.get("teardown_closed"),
            "累计拒绝订阅": stats.get("subscribe_denied"),
        }


class WuYeBaoImageStatsSensor(SensorEntity):
    """Diagnostics sensor: image download health over the last hour.

    Upstream OSS occasionally drops a face/visitor snapshot; a climbing
    failure count with a recent ``最近失败时间`` means the upstream image CDN is
    degraded, while the value staying at 0 means picture downloads are healthy.
    Primary value = failures in the last hour.
    """

    _attr_has_entity_name = True
    _attr_name = "图片下载失败（1小时）"
    _attr_icon = "mdi:image-broken-variant"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "次"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._attr_unique_id = f"{entry_id}_image_download_stats"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_hub")},
            name="物业宝 主站",
            manufacturer="深圳家和云联",
            model="物业宝 集成",
        )

    async def async_update(self) -> None:
        """Read the counters kept by the API client."""
        stats = self._client.image_download_stats()
        self._attr_native_value = stats["fail_1h"]
        self._attr_extra_state_attributes = {
            "成功_1小时": stats["ok_1h"],
            "失败_1小时": stats["fail_1h"],
            "累计成功": stats["ok_total"],
            "累计失败": stats["fail_total"],
            "最近错误": stats["last_error"],
            "最近失败时间": stats["last_failure"],
        }


class WuYeBaoRepairSensor(_WuYeBaoHubSensor):
    """报修工单 sensor (count of records + latest items)."""

    _attr_name = "报修记录"
    _attr_icon = "mdi:hammer-wrench"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        super().__init__(client, entry_id, "repairs")

    def _value_from(self, data: Any) -> Any:
        return len(data) if isinstance(data, list) else None

    def _attrs_from(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, list) or not data:
            return {"count": 0, "items": []}
        items = []
        for r in data[:10]:
            items.append(
                {
                    "id": r.get("id"),
                    "title": r.get("title") or r.get("content") or r.get("type") or "",
                    "state": r.get("state"),
                    "create_time": r.get("createTime"),
                }
            )
        return {"count": len(data), "items": items}


class WuYeBaoVisitorSensor(_WuYeBaoHubSensor):
    """访客开门码 sensor (active visitor codes).

    Primary value = the password of the newest valid visitor code; attributes
    carry the formatted start/end window plus validity for each code.
    """

    _attr_name = "访客开门码"
    _attr_icon = "mdi:account-key"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        super().__init__(client, entry_id, "visitors")

    def _value_from(self, data: Any) -> Any:
        """Return the NUMBER of active visitor codes.

        Security (HACS review): the door-opening password must never appear
        in entity state / attributes / logs - it is only shown once in the
        persistent notification right after the 访客邀请 button is pressed.
        """
        if not isinstance(data, list) or not data:
            return 0
        import time as _time

        now_ms = int(_time.time() * 1000)
        active = 0
        for v in data:
            start = v.get("startTime") or v.get("start_time")
            end = v.get("endTime") or v.get("end_time")
            try:
                if v.get("password") and int(start) <= now_ms <= int(end):
                    active += 1
            except (TypeError, ValueError):
                pass
        return active

    def _attrs_from(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, list) or not data:
            return {"count": 0, "active": 0, "codes": []}
        import time as _time

        now_ms = int(_time.time() * 1000)
        codes = []
        for v in data[:10]:
            start = v.get("startTime") or v.get("start_time")
            end = v.get("endTime") or v.get("end_time")
            valid = None
            start_fmt = end_fmt = None
            if isinstance(start, (int, str)) and isinstance(end, (int, str)):
                try:
                    s = int(start)
                    e = int(end)
                    valid = s <= now_ms <= e
                    start_fmt = _time.strftime(
                        "%Y-%m-%d %H:%M", _time.localtime(s / 1000)
                    )
                    end_fmt = _time.strftime(
                        "%Y-%m-%d %H:%M", _time.localtime(e / 1000)
                    )
                except (TypeError, ValueError):
                    valid = None
            codes.append(
                {
                    "id": v.get("id"),
                    "start_time": start_fmt,
                    "end_time": end_fmt,
                    "start_time_ms": start,
                    "end_time_ms": end,
                    "valid": valid,
                }
            )
        active = [c for c in codes if c.get("valid") is True]
        return {
            "count": len(data),
            "active": len(active),
            "codes": codes,
        }


class WuYeBaoNoticeSensor(_WuYeBaoHubSensor):
    """小区公告 sensor (homepage carousel ads / notices)."""

    _attr_name = "小区公告"
    _attr_icon = "mdi:bullhorn"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        super().__init__(client, entry_id, "contents")

    def _value_from(self, data: Any) -> Any:
        if not isinstance(data, list) or not data:
            return None
        # data: [{"classify": {...}, "contents": [...]}]
        contents = data[0].get("contents") or []
        return len(contents)

    def _attrs_from(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, list) or not data:
            return {"count": 0, "images": []}
        classify = data[0].get("classify") or {}
        contents = data[0].get("contents") or []
        return {
            "count": len(contents),
            "type": classify.get("type"),
            "classify_id": classify.get("classifyId"),
            "images": [c.get("imageUrl") for c in contents[:20]],
            "latest_image": contents[0].get("imageUrl") if contents else None,
        }


class WuYeBaoAlarmSensor(_WuYeBaoHubSensor):
    """门禁报警 sensor (alarm records count + latest)."""

    _attr_name = "门禁报警"
    _attr_icon = "mdi:shield-alert"

    def __init__(self, client: WuYeBaoClient, entry_id: str) -> None:
        """Initialize the sensor."""
        super().__init__(client, entry_id, "alarms")

    def _value_from(self, data: Any) -> Any:
        return len(data) if isinstance(data, list) else None

    def _attrs_from(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, list) or not data:
            return {"count": 0, "latest": []}
        latest = []
        for a in data[:10]:
            latest.append(
                {
                    "id": a.get("id"),
                    "device": a.get("deviceNumber") or a.get("deviceNo"),
                    "type": a.get("devicesType") or a.get("deviceType"),
                    "image": a.get("imageUrl") or a.get("image") or a.get("url"),
                    "time": a.get("createTime") or a.get("alarmTime"),
                }
            )
        return {"count": len(data), "latest": latest}
