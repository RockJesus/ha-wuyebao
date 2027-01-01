"""API client for 物业宝."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from .const import (
    API_TOKEN,
    API_REFRESH_TOKEN,
    API_CLIENT_TOKEN,
    API_OWNER_COMMUNITY,
    API_GATES,
    API_OWNERS,
    API_CALLS,
    API_ALARMS,
    API_REPAIRS,
    API_INVITE_VISITORS,
    API_INVITE_VISITOR_CREATE,
    API_FACE_INFO,
    API_CONTENTS,
    CALLS_CACHE_TTL,
    UNLOCK_RETRY_DELAYS,
    FAILING_GATE_STREAK,
    STALE_GATE_DAYS,
    UNLOCK_HISTORY_LIMIT,
    INCIDENT_GAP_SECONDS,
    INCIDENT_LIMIT,
    AUTO_OPEN_MIN_SAMPLES,
    AUTO_OPEN_FAIL_RATE_ALARM,
    DEGRADING_GATE_RATE,
    DEGRADING_MIN_SAMPLES,
    UNLOCK_MIN_INTERVAL,
    CONTENT_TYPE_CAROUSEL,
    DEFAULT_BASE_URL,
    DEFAULT_CLIENT_ID,
    DEFAULT_SIP_CLIENT_ID,
    DEFAULT_SIP_CLIENT_SECRET,
)
from .sip import WuYeBaoSipClient

_LOGGER = logging.getLogger(__name__)


class WuYeBaoAuthError(Exception):
    """Authentication error."""


class WuYeBaoApiError(Exception):
    """API error."""


def _stale_gate_rows(
    gates: list[dict[str, Any]],
    counters: dict[str, dict[str, Any]],
    now: float,
    days: int,
) -> list[dict[str, Any]]:
    """Doors whose last successful unlock is older than ``days``.

    A door that has never been tried is skipped on purpose: a fresh install
    would otherwise list every gate as a problem. A door that was tried and
    never succeeded is reported as such.
    """
    rows: list[dict[str, Any]] = []
    for gate in gates or []:
        device = str(gate.get("deviceNumber") or "")
        key = f"{gate.get('type') or 'outdoor'}:{device}"
        counter = counters.get(key) or {}
        ok_n = int(counter.get("ok", 0) or 0)
        fail_n = int(counter.get("fail", 0) or 0)
        if not ok_n and not fail_n:
            continue
        last_ok = counter.get("last_ok_time")
        age_days = None
        if isinstance(last_ok, str) and last_ok:
            try:
                stamp = time.mktime(time.strptime(last_ok, "%Y-%m-%d %H:%M:%S"))
                age_days = round((now - stamp) / 86400, 1)
            except (ValueError, OverflowError):
                age_days = None
        if ok_n and (age_days is None or age_days < days):
            continue
        rows.append(
            {
                "gate": str(gate.get("alias") or gate.get("name") or device),
                "reason": "从未成功" if not ok_n else f"已 {age_days} 天未成功",
                "ok": ok_n,
                "fail": fail_n,
                "days_since_ok": age_days,
                "last_ok_time": last_ok,
                "streak_fail": int(counter.get("streak_fail", 0) or 0),
            }
        )
    rows.sort(key=lambda row: (-(row["days_since_ok"] or 9999), -row["fail"]))
    return rows


def _degrading_gate_rows(
    gates: list[dict[str, Any]],
    counters: dict[str, dict[str, Any]],
    rate: float,
    min_samples: int,
    failing_streak: int,
) -> list[dict[str, Any]]:
    """Doors whose success rate slipped below ``rate`` without being broken.

    This is the early warning the other checks miss: a door at 70% is not
    failing twice in a row and is not stale for a week, yet something is
    already wrong. Gates already covered by the "连续失败" check are skipped so
    the same door is never reported twice.
    """
    rows: list[dict[str, Any]] = []
    for gate in gates or []:
        device = str(gate.get("deviceNumber") or "")
        key = f"{gate.get('type') or 'outdoor'}:{device}"
        counter = counters.get(key) or {}
        try:
            ok_n = max(int(counter.get("ok", 0) or 0), 0)
            fail_n = max(int(counter.get("fail", 0) or 0), 0)
            streak = int(counter.get("streak_fail", 0) or 0)
        except (TypeError, ValueError):
            continue
        total = ok_n + fail_n
        if total < max(int(min_samples), 1):
            continue
        if streak >= failing_streak:
            continue
        success = ok_n / total
        if success >= rate:
            continue
        rows.append(
            {
                "gate_key": key,
                "gate": str(gate.get("alias") or gate.get("name") or device),
                "ok": ok_n,
                "fail": fail_n,
                "样本": total,
                "成功率": round(success * 100, 1),
            }
        )
    rows.sort(key=lambda row: (row["成功率"], -row["样本"]))
    return rows


def _parse_stamp(text: Any) -> float | None:
    """Parse a stored ``YYYY-mm-dd HH:MM:SS`` stamp, ``None`` when malformed."""
    try:
        return time.mktime(time.strptime(str(text or ""), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def _door_incidents(
    history: list[dict[str, Any]],
    gap_seconds: int,
    limit: int,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Group consecutive failures of the same door into incidents.

    ``history`` is the newest-first ring buffer shown by the diagnostics
    sensor. Walking it oldest-to-newest, failures of the same door at most
    ``gap_seconds`` apart belong to one incident; a success or a different
    door closes it. Only incidents with 2+ failures are returned (a single
    failure is already visible in the history itself), newest first.

    Each incident also carries its recovery: the first later success of the
    same door, plus how long the door stayed broken. Without it a run of
    failures and the success that ended it read as unrelated lines, and
    "did it fix itself, and how bad was it" cannot be answered.
    """
    rows: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    last_stamp: float | None = None
    successes: list[tuple[float, Any, Any]] = []

    for row in reversed(history or []):
        gate = row.get("门")
        failed = row.get("结果") == "失败"
        stamp = _parse_stamp(row.get("时间"))
        if not failed and stamp is not None:
            successes.append((stamp, gate, row.get("时间")))
        gap_ok = (
            stamp is not None
            and last_stamp is not None
            and (stamp - last_stamp) <= gap_seconds
        )
        if failed and current is not None and current["门"] == gate and gap_ok:
            current["次数"] += 1
            current["结束"] = row.get("时间")
            current["提示"] = row.get("提示") or current["提示"]
            current["_end"] = stamp
        elif failed:
            current = {
                "门": gate,
                "开始": row.get("时间"),
                "结束": row.get("时间"),
                "次数": 1,
                "提示": row.get("提示"),
                "_start": stamp,
                "_end": stamp,
            }
            rows.append(current)
        else:
            current = None
        if stamp is not None:
            last_stamp = stamp

    # A recovery only counts if the door actually stayed working: the next
    # incident on the same door ends the window, otherwise a door that broke
    # again five minutes later would be reported as "recovered" much later.
    next_start: dict[int, float | None] = {}
    last_by_gate: dict[Any, int] = {}
    for idx, row in enumerate(rows):
        if row["次数"] < 2:
            continue
        gate = row["门"]
        if gate in last_by_gate:
            next_start[last_by_gate[gate]] = row.get("_start")
        last_by_gate[gate] = idx

    incidents: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if row["次数"] < 2:
            continue
        start, end = row.get("_start"), row.get("_end")
        window_end = next_start.get(idx)
        recovered: tuple[float, Any, Any] | None = None
        if end is not None:
            for stamp, gate, when in successes:
                if gate != row["门"] or stamp <= end:
                    continue
                if window_end is not None and stamp >= window_end:
                    break
                recovered = (stamp, gate, when)
                break
        row["恢复时间"] = recovered[2] if recovered else None
        row["状态"] = "已恢复" if recovered else "未恢复"
        if recovered and start is not None:
            row["持续分钟"] = round((recovered[0] - start) / 60, 1)
            row["已持续分钟"] = None
        else:
            row["持续分钟"] = None
            # Still broken: "how long has it been broken" is what an
            # automation needs to decide whether to bother anyone.
            if now is not None and start is not None and now > start:
                row["已持续分钟"] = round((now - start) / 60, 1)
            else:
                row["已持续分钟"] = None
        row.pop("_start", None)
        row.pop("_end", None)
        incidents.append(row)

    incidents.reverse()
    return incidents[: max(0, limit)]


def _history_entry(
    gate_label: str,
    ok: bool,
    attempts: int,
    duration: float,
    when: str,
    error: str,
    trigger: str = "未知",
) -> dict[str, Any]:
    """One row of the recent-unlock ring buffer."""
    return {
        "时间": when,
        "门": gate_label,
        "触发": trigger,
        "结果": "成功" if ok else "失败",
        "提示": _unlock_error_hint(error) or None,
        "耗时": duration,
        "尝试次数": attempts,
    }


def _trigger_rows(
    counters: dict[str, dict[str, int]]
) -> list[dict[str, Any]]:
    """Per-trigger unlock tally, busiest source first.

    Knowing *what* asked the door to open matters once auto-open and a manual
    retry share the same gauge: a 60% rate means one problem if it is all
    automation, and another if a human kept pressing a door that was fine.
    """
    rows: list[dict[str, Any]] = []
    for name, value in (counters or {}).items():
        if not isinstance(value, dict):
            continue
        # Counters may come back from storage as anything; a broken row must
        # not take the whole diagnostics sensor down.
        try:
            ok = max(int(value.get("ok") or 0), 0)
            fail = max(int(value.get("fail") or 0), 0)
        except (TypeError, ValueError):
            continue
        total = ok + fail
        if total <= 0:
            continue
        rows.append(
            {
                "来源": str(name),
                "成功": ok,
                "失败": fail,
                "成功率": round(ok / total * 100, 1),
            }
        )
    rows.sort(key=lambda row: (row["成功"] + row["失败"], row["来源"]), reverse=True)
    return rows


def _trim_history(
    history: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    """Keep only the newest ``limit`` rows (oldest dropped first)."""
    if limit <= 0:
        return []
    return history[-limit:]


def _should_suppress(
    last_ok: float | None, now: float, interval: float
) -> bool:
    """True when a door was opened so recently that a repeat is noise.

    Guards against a jittering automation asking for the same door ten times
    a minute: the door is already open, and the gate controller starts
    rate-limiting. Only *successful* unlocks start the window, so a failed
    attempt can be retried immediately.
    """
    if last_ok is None or interval <= 0:
        return False
    return (now - last_ok) < interval


def _unlock_error_hint(error: str | None) -> str:
    """Turn a raw unlock error into one plain-language conclusion.

    The raw text is kept in ``error`` for log digging; automations usually
    only want to know which of a handful of things went wrong, so they can
    pick a message. Unknown shapes fall back to a neutral wording instead of
    inventing a cause.
    """
    text = (error or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if "suppressed" in lowered:
        return "重复请求被忽略（同一门开门成功后短时间内只开一次）"
    if "missing required fields" in lowered:
        return "缺少门禁参数（设备号或账号信息不全）"
    if "sip jwt not available" in lowered:
        return "SIP 令牌不可用（请重新登录集成）"
    if "failed to refresh sip token" in lowered:
        return "SIP 令牌刷新失败（网络或登录态异常）"
    if "timed out" in lowered or "timeout" in lowered or "timedout" in lowered:
        return "门禁无响应（超时）"
    if "connection" in lowered or "network" in lowered or "unreachable" in lowered:
        return "网络连接失败（门禁或服务器不可达）"
    for code in ("401", "403"):
        if f"status={code}" in lowered or f"status: {code}" in lowered:
            return "门禁拒绝（令牌无效或已过期）"
    if "status=500" in lowered or "status: 500" in lowered:
        return "门禁服务端异常（500）"
    if "status=" in lowered or "status: " in lowered:
        return "门禁拒绝（返回非成功状态）"
    return "未知错误，详见 error"


def _gate_location(gate: dict[str, Any]) -> dict[str, Any]:
    """Human-readable gate position from the community/building codes.

    The upstream gate records only carry numeric codes (community / area /
    building / unit / floor), so automations get a pre-built ``位置`` string
    instead of having to know the coding scheme. Codes of 0 or -1 mean
    "not applicable" and are dropped.
    """
    building = str(gate.get("buildingCode") or "").strip()
    unit = str(gate.get("unitCode") or "").strip()
    floor = str(gate.get("floorCode") or "").strip()
    parts: list[str] = []
    if building and building not in ("0", "-1"):
        parts.append(f"{building}栋")
    if unit and unit not in ("0", "-1"):
        parts.append(f"{unit}单元")
    if not parts:
        label = "单元门" if gate.get("unitId") else "小区门"
    else:
        label = "".join(parts)
    valid = ("", "0", "-1")
    return {
        "位置": label,
        "building": building if building not in valid else None,
        "unit": unit if unit not in valid else None,
        "floor": floor if floor not in valid else None,
    }


def _auto_open_alarm(
    auto: int,
    auto_fail: int,
    min_samples: int,
    fail_rate: float,
) -> dict[str, str] | None:
    """Flag auto-open when its failure rate is high enough to matter.

    Auto-open is the only unlock path nobody watches while it runs, so a bad
    rate there means the door stayed shut without anyone noticing. A sample
    floor keeps one unlucky failure from screaming; below it the rate is noise.
    """
    try:
        auto_n = int(auto or 0)
        fail_n = int(auto_fail or 0)
    except (TypeError, ValueError):
        return None
    if auto_n < max(int(min_samples), 1) or auto_n <= 0:
        return None
    fail_n = min(max(fail_n, 0), auto_n)
    rate = fail_n / auto_n
    if rate < fail_rate:
        return None
    return {
        "项目": "自动开门失败率偏高",
        "详情": (
            f"{fail_n}/{auto_n} 次失败（{round(rate * 100, 1)}%），"
            "无人值守链路，建议查门禁与 SIP 令牌"
        ),
    }


def _health_issues(
    doors: dict[str, Any] | None,
    images: dict[str, Any] | None,
    sessions: dict[str, Any] | None,
    visitor: dict[str, Any] | None,
    auto: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Collect the abnormal items the diagnostics sensors already measure.

    Each subsystem contributes only signals that are unambiguously bad, so the
    overview stays quiet in normal use: a door that failed twice in a row, a
    door nobody opened successfully for a week, image downloads failing within
    the last hour, a visitor poller sitting on an error, or RTSP sessions being
    rate-limited. Missing/disabled subsystems contribute nothing.
    """
    issues: list[dict[str, str]] = []
    doors = doors or {}
    failing = doors.get("failing_gates") or []
    if failing:
        issues.append({"项目": "门禁连续失败", "详情": "、".join(str(x) for x in failing)})
    stale = doors.get("stale_gates") or []
    if stale:
        detail = "、".join(
            f"{row.get('gate')}（{row.get('reason')}）" for row in stale[:5]
        )
        issues.append({"项目": "门禁长期未成功", "详情": detail})
    images = images or {}
    if int(images.get("fail_1h") or 0) > 0:
        issues.append(
            {
                "项目": "图片下载失败",
                "详情": f"近1小时 {images.get('fail_1h')} 次，最近错误：{images.get('last_error')}",
            }
        )
    visitor = visitor or {}
    if visitor.get("last_error"):
        issues.append({"项目": "访客轮询出错", "详情": str(visitor.get("last_error"))})
    sessions = sessions or {}
    if int(sessions.get("rate_limited") or 0) > 0:
        issues.append(
            {
                "项目": "串流被限流",
                "详情": f"累计限流关闭 {sessions.get('rate_limited')} 次",
            }
        )
    if int(sessions.get("restarting") or 0) > 0:
        issues.append(
            {
                "项目": "串流会话重建中",
                "详情": f"当前 {sessions.get('restarting')} 个会话在重建",
            }
        )
    degrading = doors.get("degrading_gates") or []
    if degrading:
        detail = "、".join(
            f"{row.get('gate')}（{row.get('成功率')}%，{row.get('样本')} 次）"
            for row in degrading[:5]
        )
        issues.append({"项目": "门禁成功率偏低", "详情": detail})
    auto = auto or {}
    alarm = _auto_open_alarm(
        int(auto.get("auto") or 0),
        int(auto.get("auto_fail") or 0),
        AUTO_OPEN_MIN_SAMPLES,
        AUTO_OPEN_FAIL_RATE_ALARM,
    )
    if alarm:
        issues.append(alarm)
    return issues


class WuYeBaoClient:
    """API client for 物业宝."""

    def __init__(
        self,
        username: str,
        password: str,
        base_url: str = DEFAULT_BASE_URL,
        client_id: str = DEFAULT_CLIENT_ID,
        sip_jwt: str | None = None,
        sip_sid: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Initialize the API client."""
        import uuid

        self.username = username
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.sip_jwt = sip_jwt
        self.sip_sid = sip_sid or uuid.uuid4().hex[:16]
        self._session = session or aiohttp.ClientSession()

        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expires: int = 0
        self._sip_token_expires: int = 0
        # Session generation: bumped on every successful login so media
        # caches held by camera/image entities can detect an account or
        # community switch and drop stale pictures immediately.
        self.session_epoch: int = 0
        # Image download failure bookkeeping: upstream OSS occasionally drops
        # a face/visitor snapshot (HTTP error or connection reset). That is
        # noise, not a fault, so failures are logged at debug level and
        # summarised in at most one WARNING per hour.
        self._img_fail_count: int = 0
        self._img_fail_last_log: float = 0.0
        self._img_fail_last_error: str = ""
        # Rolling outcome counters for the diagnostics sensor:
        # {hour_index: [successes, failures]}, pruned to the current and the
        # previous hour so the sensor can report a 1-hour window.
        # Per-gate unlock outcome bookkeeping (last result / duration), read
        # by the lock entity attributes and by the doorbell auto-open flow.
        self._unlock_stats: dict[str, dict[str, Any]] = {}
        # Lifetime per-gate counters, so a single flaky door can be spotted
        # without digging through the logs.
        self._gate_counters: dict[str, dict[str, int]] = {}
        # Per-trigger tally (面板 / 服务 / 自动 / 重试按钮).
        self._trigger_counters: dict[str, dict[str, int]] = {}
        # Ring buffer of the most recent unlock outcomes (newest last).
        self._unlock_history: list[dict[str, Any]] = []
        # Aggregate door-action counters for the "门禁执行监测" diagnostics
        # sensor: manual presses and doorbell auto-opens land in the same
        # place so one entity answers "开门到底成功过几次、最近为什么失败".
        # Optional persistence hook (set by __init__ so the counters survive a
        # restart); called after every recorded door action.
        self._persist_cb: Any = None
        self._door_stats: dict[str, Any] = {
            "ok": 0,
            "fail": 0,
            "auto": 0,
            "auto_fail": 0,
            "token_refresh_fail": 0,
            "suppressed": 0,
            "duration_sum": 0.0,
            "duration_n": 0,
            "last": {},
        }
        # Last successful unlock per gate (monotonic), for the cooldown.
        self._last_ok_ts: dict[str, float] = {}
        self._img_stats: dict[int, list[int]] = {}
        self._img_total_ok: int = 0
        self._img_total_fail: int = 0
        self._img_last_failure: float = 0.0

        self.user_id: str | None = None
        self.owner_id: str | None = None
        self.community_id: str | None = None
        self.community_name: str | None = None
        self.community_code: int | None = None
        self.binding_code: str | None = None
        self.unit_id: str | None = None
        self.owners: list[dict[str, Any]] = []
        # Owner's flat number (e.g. "1204"), used for elevator call
        # ("call_elevator" room) and 户户通 (RM indoor-unit URI).
        self.room: str | None = None

        # Hub-level cached data (repairs / visitors / face / contents / alarms),
        # refreshed periodically by the hub poller in __init__.py.
        self.hub_data: dict[str, Any] = {}

        # Gate list cache: fetched once at setup (pre-warmed after login),
        # shared by every platform so a transient API failure cannot leave
        # some platforms with an empty door list while others succeed.
        self.gates: list[dict[str, Any]] | None = None
        self._gates_lock = asyncio.Lock()

        # Call-records cache (visitor snapshots / auto-open).  26 camera
        # entities + the 3s visitor poller + the hub poller all call
        # get_calls(); without a TTL cache the same /api/call list is
        # requested ~70x/min, which risks cloud rate-limiting / WAF blocks
        # (a frequent-request symptom observed on some gates).  5s TTL keeps
        # the auto-open latency <=5s while cutting request volume by ~80%.
        self._calls_cache: list[dict[str, Any]] | None = None
        self._calls_cache_ts: float = 0.0
        # Own-unit call-records cache (server-side filter by binding code,
        # issue #1): kept separate from the community-wide cache because the
        # two requests have different parameters.
        self._unit_calls_cache: list[dict[str, Any]] | None = None
        self._unit_calls_cache_ts: float = 0.0

    @property
    def access_token(self) -> str | None:
        """Return access token."""
        return self._access_token

    @property
    def refresh_token(self) -> str | None:
        """Return refresh token."""
        return self._refresh_token

    def _base_headers(self, token: str | None = None) -> dict[str, str]:
        """Build base request headers."""
        headers = {
            "Accept": "application/json",
            "client_id": self.client_id,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        token: str | None = None,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Perform a request and return decoded JSON."""
        url = f"{self.base_url}{path}"
        headers = self._base_headers(token)
        if payload is not None:
            headers["Content-Type"] = "application/json"

        async with self._session.request(
            method,
            url,
            headers=headers,
            json=payload if payload is not None else None,
            params=params,
        ) as resp:
            data = await resp.json(content_type=None)

            if isinstance(data, dict) and "code" in data:
                code = data.get("code")
                try:
                    code_int = int(code)
                except (TypeError, ValueError):
                    code_int = None

                if code_int not in (0,):
                    if code_int == 1003:
                        raise WuYeBaoAuthError("帐号或密码错误")
                    if resp.status == 401 or code_int == 1001:
                        raise WuYeBaoAuthError("令牌无效或已过期")
                    raise WuYeBaoApiError(
                        f"API error: code {code}: {str(data.get('data'))[:200]}"
                    )

            if resp.status >= 400:
                raise WuYeBaoApiError(f"HTTP {resp.status}")

            return data

    async def login(self) -> None:
        """Login with username and password."""
        payload = {
            "username": self.username,
            "password": self.password,
        }

        _LOGGER.debug("Logging in...")
        data = await self._request("POST", API_TOKEN, payload=payload)

        self._access_token = self._find_token(data)
        self._refresh_token = self._find_refresh_token(data)

        if not self._access_token:
            raise WuYeBaoAuthError("登录失败：未返回 accessToken")

        self._token_expires = int(time.time()) + 7 * 24 * 3600
        _LOGGER.info("Login successful")

        # New session: bump the generation and drop per-session caches so
        # no picture or call record from a previous account/community can
        # leak into the new session.
        self.session_epoch += 1
        self._calls_cache = None
        self._calls_cache_ts = 0.0
        self.hub_data.clear()

        # Get community info (optional)
        try:
            await self.get_owner_community()
        except Exception as err:
            _LOGGER.warning("Failed to get community info: %s", err)

        # Auto-obtain SIP token
        try:
            await self.refresh_sip_token()
        except Exception as err:
            _LOGGER.warning("Failed to get SIP token: %s", err)

    async def refresh_sip_token(self) -> None:
        """Auto-obtain SIP access token."""
        headers = {
            "Accept": "application/json",
            "client_id": DEFAULT_SIP_CLIENT_ID,
            "client_secret": DEFAULT_SIP_CLIENT_SECRET,
            "encrypted": "false",
        }

        async with self._session.get(
            f"{self.base_url}{API_CLIENT_TOKEN}",
            headers=headers,
        ) as resp:
            data = await resp.json(content_type=None)

            if isinstance(data, dict) and data.get("code") == 0:
                result = data.get("data", {})
                self.sip_jwt = result.get("accessToken")
                self._sip_token_expires = int(time.time()) + 7 * 24 * 3600
                _LOGGER.info("SIP token refreshed successfully")
            else:
                raise WuYeBaoApiError(f"Failed to get SIP token: {data}")

    async def ensure_sip_token(self) -> None:
        """Refresh the SIP JWT if it is missing or close to expiry."""
        if not self.sip_jwt or self._sip_token_expires < time.time() + 300:
            await self.refresh_sip_token()

    async def refresh_access_token(self) -> None:
        """Refresh access token."""
        if not self._refresh_token:
            raise WuYeBaoAuthError("No refresh token available")

        params = {"refreshToken": self._refresh_token}
        data = await self._request("GET", API_REFRESH_TOKEN, params=params)

        new_token = self._find_token(data)
        new_refresh = self._find_refresh_token(data)

        if not new_token:
            raise WuYeBaoAuthError("Refresh failed: no access token")

        self._access_token = new_token
        self._refresh_token = new_refresh or self._refresh_token
        self._token_expires = int(time.time()) + 7 * 24 * 3600

    def _find_token(self, data: Any) -> str | None:
        """Find access token in response."""
        return self._find_key(data, ("accessToken", "access_token", "token"))

    def _find_refresh_token(self, data: Any) -> str | None:
        """Find refresh token in response."""
        return self._find_key(data, ("refreshToken", "refresh_token"))

    def _find_key(self, data: Any, keys: tuple[str, ...], depth: int = 0) -> str | None:
        """Recursively find a key in data."""
        if data is None or depth > 5:
            return None
        if isinstance(data, dict):
            for key in keys:
                val = data.get(key)
                if isinstance(val, str) and val:
                    return val
            for val in data.values():
                found = self._find_key(val, keys, depth + 1)
                if found:
                    return found
        elif isinstance(data, list):
            for item in data:
                found = self._find_key(item, keys, depth + 1)
                if found:
                    return found
        return None

    async def get_owner_community(self) -> list[dict[str, Any]]:
        """Get owner community info."""
        params = {"phoneNumber": self.username}
        data = await self._request("GET", API_OWNER_COMMUNITY, params=params)

        raw = data.get("data", data)
        if isinstance(raw, list):
            if raw:
                owner = raw[0]
                self.community_id = str(owner.get("communityId", ""))
                self.community_name = owner.get("communityName", "")
                self.community_code = owner.get("communityCode")
                self.owner_id = str(owner.get("id", ""))
                if owner.get("userId"):
                    self.user_id = str(owner.get("userId"))
            self._calls_cache = raw
            self._calls_cache_ts = time.time()
            return raw
        return []

    async def get_gates(self) -> list[dict[str, Any]]:
        """Get gate list (ALL gates in the community).

        We intentionally do NOT filter by unitId/type here: the user wants
        every door of the community (wall gates + all unit doors) exposed in
        HA.  Each gate object carries its own community/building/unit fields,
        so per-gate naming stays correct.  Existing entities are keyed by the
        stable gate id, so reloading never drops doors.

        The result is cached on ``self.gates`` (guarded by a lock) and
        retried a few times so a transient API hiccup during parallel
        platform setup cannot leave some platforms with an empty door list.
        """
        if self.gates is not None:
            return self.gates

        async with self._gates_lock:
            # Double-checked: another platform may have filled the cache
            # while we were waiting for the lock.
            if self.gates is not None:
                return self.gates

            last_err: Exception | None = None
            for attempt in range(6):
                try:
                    params = {}
                    if self.community_id:
                        params["communityId"] = self.community_id

                    data = await self._request(
                        "GET", API_GATES, token=self._access_token, params=params
                    )
                    raw = data.get("data", data)
                    if isinstance(raw, list):
                        self.gates = raw
                        _LOGGER.info("Cached %d gates (attempt %d)", len(raw), attempt + 1)
                        return raw
                    # Non-list payload (e.g. empty/odd shape): treat as empty
                    # but retry - the API may need a moment after login.
                    last_err = WuYeBaoApiError(
                        f"Unexpected gate list shape: {type(raw).__name__}"
                    )
                    _LOGGER.warning(
                        "Gate list attempt %d returned non-list payload: %s",
                        attempt + 1,
                        str(raw)[:160],
                    )
                except Exception as err:  # noqa: BLE001 - retry transient errors
                    last_err = err
                    _LOGGER.warning("Gate list attempt %d failed: %s", attempt + 1, err)
                if attempt < 5:
                    # Backoff 2/4/6/8/10 s: covers the HA-startup window where
                    # the property API may not be reachable yet.
                    await asyncio.sleep(2.0 * (attempt + 1))

            _LOGGER.error("Failed to fetch gate list after retries: %s", last_err)
            return []

    async def ensure_gates(self) -> list[dict[str, Any]]:
        """Return the cached gate list (fetching it if necessary)."""
        if self.gates is not None:
            return self.gates
        return await self.get_gates()

    async def get_owners(self) -> list[dict[str, Any]]:
        """Get owner info (contains bindingCode for camera calls)."""
        params = {}
        if self.community_id:
            params["communityId"] = self.community_id

        data = await self._request("GET", API_OWNERS, token=self._access_token, params=params)
        raw = data.get("data", data)
        if isinstance(raw, list):
            self.owners = raw
            # Save bindingCode (indoor unit SIP number) and unitId for the
            # owner matching THIS logged-in account.  The endpoint returns
            # every owner in the community (thousands), so filtering by the
            # account's phone number is required - otherwise we pick the
            # first (wrong) unit and gates resolve to the wrong building.
            norm_self = "".join(ch for ch in str(self.username) if ch.isdigit())
            for owner in raw:
                owner_phone = "".join(ch for ch in str(owner.get("phoneNumber") or "") if ch.isdigit())
                if not owner_phone or owner_phone != norm_self:
                    continue
                binding = owner.get("bindingCode")
                if binding:
                    self.binding_code = str(binding)
                unit = owner.get("unitId")
                if unit:
                    self.unit_id = str(unit)
                if self.binding_code and self.unit_id:
                    break
            if self.binding_code:
                _LOGGER.info("Binding code: %s", self.binding_code)
                self._resolve_room_from_binding()
            if self.unit_id:
                _LOGGER.info("Unit id: %s", self.unit_id)
            return raw
        return []

    def _resolve_room_from_binding(self) -> None:
        """Auto-derive the owner's flat number (e.g. "1204") from bindingCode.

        The binding code is the indoor-unit SIP number captured from the app:
            RM-<communityCode>-<areaCode>-<buildingCode>-<unitCode>-<floor>-<room>
        e.g. RM-840-1-4-1-12-4  ->  floor 12, room 04  ->  "1204"

        This replaces the old manual "房间号" field in the config flow: the
        room is now always fetched automatically after login, so elevator
        calls and 户户通 work without user configuration.
        """
        try:
            parts = str(self.binding_code or "").split("-")
            if len(parts) < 2:
                return
            floor = str(parts[-2]).strip()
            room_code = str(parts[-1]).strip()
            if not floor.isdigit() or not room_code.isdigit():
                return
            room = floor + room_code.zfill(2)
            self.room = room
            _LOGGER.info("Room auto-resolved from binding code: %s", self.room)
        except Exception as err:  # noqa: BLE001 - best effort
            _LOGGER.warning("Failed to resolve room from binding code: %s", err)

    async def get_calls(
        self, page: int = 1, page_size: int = 200, call_number: str | None = None
    ) -> list[dict[str, Any]]:
        """Get call records (contain door camera snapshot images).

        IMPORTANT: by default we deliberately do NOT pass ``callNumber`` (the
        logged-in user's binding code).  The API then returns call records for
        EVERY door in the community, which lets us match each gate to its own
        visitor snapshot.  Passing the binding code would only ever return
        records from the user's own unit door, making every other gate show
        that unit's picture (cross-gate image mix-up).

        ``call_number``: pass the user's binding code to fetch ONLY the call
        records of the user's own unit door (server-side filter, issue #1).
        Unit-filtered results use a separate TTL cache from the community
        list.
        """
        use_unit_cache = call_number is not None
        # TTL cache shared by every caller (camera snapshots, visitor
        # auto-open poller, hub poller): the community call list is fetched
        # once per CALLS_CACHE_TTL instead of once per entity per poll.
        now = time.time()
        if use_unit_cache:
            if (
                self._unit_calls_cache is not None
                and now - self._unit_calls_cache_ts < CALLS_CACHE_TTL
            ):
                return self._unit_calls_cache
        elif (
            self._calls_cache is not None and now - self._calls_cache_ts < CALLS_CACHE_TTL
        ):
            return self._calls_cache

        params: dict[str, Any] = {}
        if self.community_id:
            params["communityId"] = self.community_id
        if call_number:
            params["callNumber"] = call_number

        path = API_CALLS.format(page=page, page_size=page_size)
        try:
            data = await self._request(
                "GET", path, token=self._access_token, params=params
            )
        except Exception:
            # On transient failure prefer the last known list (entities keep
            # their last state) over re-raising and leaving cameras blank.
            if use_unit_cache:
                if self._unit_calls_cache is not None:
                    return self._unit_calls_cache
            elif self._calls_cache is not None:
                return self._calls_cache
            raise
        raw = data.get("data", data)
        if isinstance(raw, list):
            if use_unit_cache:
                self._unit_calls_cache = raw
                self._unit_calls_cache_ts = time.time()
            else:
                self._calls_cache = raw
                self._calls_cache_ts = time.time()
            return raw
        return []

    async def get_latest_call_image(self, gate: dict[str, Any]) -> str | None:
        """Get the latest call-record snapshot URL matching a gate device.

        Strict matching by deviceNumber + devicesType. No fallback to other
        devices' records (avoids showing wrong door images).
        """
        info = await self.get_latest_call_info(gate)
        return info.get("url") if info else None

    def _call_matches_gate(self, call: dict[str, Any], gate: dict[str, Any]) -> bool:
        """True if a call record belongs to the given gate.

        Call records share ``deviceNumber`` (every unit door is numbered "1")
        so deviceNumber alone is NOT unique:
          1. strong match by unitId  (unit doors: call.unitId == gate.unitId)
          2. fallback by buildingId + deviceNumber
          3. plain deviceNumber match only for gates without unit/building ids
             (wall gates a/b are unique).
        """
        device_number = str(gate.get("deviceNumber", ""))
        gate_type = str(gate.get("type", ""))
        call_dev = str(call.get("deviceNumber", ""))
        call_type = str(call.get("devicesType", ""))
        if call_dev != device_number or call_type != gate_type:
            return False
        gate_unit_id = str(gate.get("unitId", ""))
        gate_building_id = str(gate.get("buildingId", ""))
        call_unit_id = str(call.get("unitId", ""))
        call_building_id = str(call.get("buildingId", ""))
        if gate_unit_id and call_unit_id:
            return call_unit_id == gate_unit_id
        if gate_building_id and call_building_id:
            return call_building_id == gate_building_id
        return True

    def _call_token(self, call: dict[str, Any]) -> str:
        """Stable token identifying one specific call event (dedupe key).

        The token must stay identical while the same call is re-fetched and
        change as soon as a NEW call for the same gate appears.
        """
        for key in ("callId", "id", "createTime", "callTime", "time", "visitTime", "createDate"):
            if call.get(key):
                return f"{call.get('deviceNumber', '')}:{call[key]}"
        return f"{call.get('deviceNumber', '')}:{call.get('imageUrl', '')}"

    async def get_latest_calls_per_gate(
        self, gates: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Fetch call records ONCE and return {gate_id: newest call} per gate.

        Shares the exact matching rules with the visitor camera.  Used by the
        visitor auto-open poller so a single API call covers every gate.
        """
        try:
            # page_size must comfortably exceed the number of gates in the
            # community: with 26 gates a 20-record window can push a gate's
            # newest call out, so its auto-open/visitor-snapshot would be
            # missed until the next poll cycle (or never, if that gate keeps
            # being superseded by busier gates).
            calls = await self.get_calls(page=1, page_size=200)
        except Exception as err:
            _LOGGER.warning("Failed to get call records: %s", err)
            return {}
        if not calls:
            return {}
        result: dict[str, dict[str, Any]] = {}
        for gate in gates:
            gate_id = str(
                gate.get("id") or gate.get("uid") or gate.get("deviceNumber") or "unknown"
            )
            for call in calls:
                if self._call_matches_gate(call, gate):
                    result[gate_id] = call
                    break
        return result

    async def get_latest_call_info(self, gate: dict[str, Any]) -> dict[str, Any] | None:
        """Latest visitor-call record matched to this gate.

        Call records are created when a visitor presses the doorbell, so
        the imageUrl is exactly the "last visitor snapshot" for that door.

        Matching strategy (call records share ``deviceNumber`` - every unit
        door is numbered "1" - so deviceNumber alone is NOT unique):
          1. strong match by unitId  (unit doors: call.unitId == gate.unitId)
          2. fallback by buildingId + deviceNumber
             (call.buildingId == gate.buildingId and same deviceNumber)
          3. final fallback by deviceNumber + devicesType ONLY for gates
             without a unitId/buildingId (wall gates a/b are unique).
        Returns {"url", "time", "deviceNumber", "devicesType", "callType"}.

        Privacy (HACS review round 2): ONLY calls addressed to the owner's
        own flat (binding code / callNumber) are shown, for every gate type -
        unitId matching is not enough because a unit door serves several
        flats, and wall gates are shared entrances.  Without a binding code
        nothing is shown.
        """
        if not self.binding_code:
            return None
        try:
            calls = await self.get_calls(
                page=1, page_size=200, call_number=self.binding_code
            )
        except Exception as err:
            _LOGGER.warning("Failed to get call records: %s", err)
            return None
        # Belt and braces: only records explicitly addressed to our own
        # binding number.
        calls = [c for c in calls if c.get("callNumber") == self.binding_code]

        if not calls:
            return None

        device_number = str(gate.get("deviceNumber", ""))
        gate_type = str(gate.get("type", ""))
        gate_unit_id = str(gate.get("unitId", ""))
        gate_building_id = str(gate.get("buildingId", ""))

        def _record_matches(call: dict[str, Any]) -> bool:
            call_dev = str(call.get("deviceNumber", ""))
            call_type = str(call.get("devicesType", ""))
            if call_dev != device_number or call_type != gate_type:
                return False
            call_unit_id = str(call.get("unitId", ""))
            call_building_id = str(call.get("buildingId", ""))
            if gate_unit_id and call_unit_id:
                # strongest: same unit door
                return call_unit_id == gate_unit_id
            if gate_building_id and call_building_id:
                # unit doors without unitId match: same building + device no.
                return call_building_id == gate_building_id
            # wall gates (a/b) have no unit/building ids - deviceNumber is
            # unique for them, keep the plain match
            return True

        for call in calls:
            if _record_matches(call):
                url = call.get("imageUrl")
                if url:
                    ts = None
                    for key in ("createTime", "callTime", "time", "visitTime", "createDate"):
                        if call.get(key):
                            ts = call[key]
                            break
                    return {
                        "url": str(url),
                        "time": ts,
                        "deviceNumber": device_number,
                        "devicesType": gate_type,
                        "callType": call.get("callType"),
                    }

        return None

    async def get_alarms(
        self, page: int = 1, page_size: int = 20
    ) -> list[dict[str, Any]]:
        """Get alarm records (may contain door camera snapshots)."""
        params: dict[str, Any] = {}
        if self.community_id:
            params["communityId"] = self.community_id
        params["pageNo"] = page
        params["pageSize"] = page_size

        try:
            data = await self._request(
                "GET", API_ALARMS, token=self._access_token, params=params
            )
        except Exception as err:
            _LOGGER.debug("Alarm records unavailable: %s", err)
            return []
        raw = data.get("data", data)
        if isinstance(raw, list):
            return raw
        # Some APIs wrap the list in {"list": [...]}
        if isinstance(raw, dict):
            for key in ("list", "records", "items"):
                val = raw.get(key)
                if isinstance(val, list):
                    return val
        return []

    async def get_repairs(
        self, page: int = 1, page_size: int = 20
    ) -> list[dict[str, Any]]:
        """Get 报修工单 records for the current owner."""
        params: dict[str, Any] = {"ownerId": self.owner_id} if self.owner_id else {}
        params["pageNo"] = page
        params["pageSize"] = page_size
        try:
            data = await self._request(
                "GET", API_REPAIRS, token=self._access_token, params=params
            )
        except Exception as err:
            _LOGGER.debug("Repair records unavailable: %s", err)
            return []
        raw = data.get("data", data)
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            for key in ("list", "records", "items"):
                val = raw.get(key)
                if isinstance(val, list):
                    return val
        return []

    async def get_invite_visitors(self) -> list[dict[str, Any]]:
        """Get 访客邀请 (invite visitor) records for the current owner."""
        params: dict[str, Any] = {"ownerId": self.owner_id} if self.owner_id else {}
        try:
            data = await self._request(
                "GET", API_INVITE_VISITORS, token=self._access_token, params=params
            )
        except Exception as err:
            _LOGGER.debug("Invite visitor records unavailable: %s", err)
            return []
        raw = data.get("data", data)
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            for key in ("list", "records", "items"):
                val = raw.get(key)
                if isinstance(val, list):
                    return val
        return []

    async def create_invite_visitor(
        self, start_time: int | None = None, end_time: int | None = None
    ) -> dict[str, Any] | None:
        """Create a 访客邀请 and return the visitor door code (6-digit password).

        The app default validity is 1 hour (startTime/endTime are ms epochs).
        """
        import time as _time

        now_ms = int(_time.time() * 1000)
        start = start_time or now_ms
        end = end_time or (now_ms + 3600 * 1000)
        payload = {
            "ownerId": self.owner_id,
            "communityId": self.community_id,
            "unitId": self.unit_id,
            "startTime": start,
            "endTime": end,
        }
        try:
            data = await self._request(
                "POST",
                API_INVITE_VISITOR_CREATE,
                token=self._access_token,
                payload=payload,
            )
        except Exception as err:
            _LOGGER.error("Failed to create invite visitor: %s", err)
            return None
        raw = data.get("data", data)
        return raw if isinstance(raw, dict) else None

    async def get_face_info(self, user_id: str | None = None) -> dict[str, Any] | None:
        """Get 人脸信息 for a user (defaults to the current owner).

        HAR evidence: the faceinfo endpoint keys by a ``userId`` value that
        equals the owner's ``id`` from ``/api/owner/anon/owners/community``
        (e.g. owner id 1061966055548784640 == faceinfo userId).  Fall back to
        ``self.user_id`` only as a last resort.
        """
        uid = user_id or self.owner_id
        if not uid:
            uid = self.user_id
        if not uid:
            return None
        params = {"userId": uid}
        try:
            data = await self._request(
                "GET", API_FACE_INFO, token=self._access_token, params=params
            )
        except Exception as err:
            _LOGGER.debug("Face info unavailable: %s", err)
            return None
        raw = data.get("data", data)
        return raw if isinstance(raw, dict) else None

    async def get_contents(
        self, content_type: str = CONTENT_TYPE_CAROUSEL
    ) -> list[dict[str, Any]]:
        """Get 小区公告/首页轮播 contents (classifyId = communityId)."""
        if not self.community_id:
            return []
        params = {"classifyId": self.community_id, "type": content_type}
        try:
            data = await self._request(
                "GET", API_CONTENTS, token=self._access_token, params=params
            )
        except Exception as err:
            _LOGGER.debug("Contents unavailable: %s", err)
            return []
        raw = data.get("data", data)
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            for key in ("list", "records", "items"):
                val = raw.get(key)
                if isinstance(val, list):
                    return val
        return []

    async def get_gate_snapshot(self, gate: dict[str, Any]) -> str | None:
        """Get the latest snapshot URL for a gate from calls, then alarms."""
        # 1) Call records (unit doors normally appear here)
        url = await self.get_latest_call_image(gate)
        if url:
            return url

        # 2) Alarm records (may cover wall gates / other devices)
        device_number = str(gate.get("deviceNumber", ""))
        gate_type = str(gate.get("type", ""))
        try:
            alarms = await self.get_alarms(page=1, page_size=20)
        except Exception as err:
            _LOGGER.warning("Failed to get alarms: %s", err)
            alarms = []

        for alarm in alarms:
            alarm_dev = str(alarm.get("deviceNumber") or alarm.get("deviceNo") or "")
            alarm_type = str(alarm.get("devicesType") or alarm.get("deviceType") or "")
            image = alarm.get("imageUrl") or alarm.get("image") or alarm.get("url")
            if image and (
                (alarm_dev and alarm_dev == device_number and alarm_type == gate_type)
                or (alarm_dev == device_number)
            ):
                return str(image)

        return None

    async def trigger_snapshot(self, gate: dict[str, Any]) -> bool:
        """Trigger a snapshot by sending a SIP monitor message (best-effort)."""
        try:
            result = await self.start_monitor(gate)
            if result.get("ok"):
                _LOGGER.info("Snapshot trigger sent for %s", gate.get("deviceNumber"))
                return True
            _LOGGER.warning(
                "Snapshot trigger failed for %s: status=%s",
                gate.get("deviceNumber"),
                result.get("status"),
            )
        except Exception as err:
            _LOGGER.warning("Snapshot trigger error: %s", err)
        return False

    async def download_image(self, url: str) -> bytes | None:
        """Download image bytes from a URL.

        Failure is not fatal: callers keep serving the last picture they had
        cached. Upstream OSS drops a snapshot now and then, so failures are
        logged at debug level and rolled up into one WARNING per hour to keep
        the log clean while still being diagnosable.
        """
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    self._bump_image_stat(True)
                    return data
                self._note_image_failure(f"HTTP {resp.status}", url)
        except Exception as err:
            self._note_image_failure(f"{type(err).__name__}: {err}", url)
        return None

    def _bump_image_stat(self, ok: bool) -> None:
        """Record one image download outcome in the hourly buckets."""
        hour = int(time.time() // 3600)
        bucket = self._img_stats.setdefault(hour, [0, 0])
        bucket[0 if ok else 1] += 1
        if ok:
            self._img_total_ok += 1
        else:
            self._img_total_fail += 1
        # Keep only the current and previous hour.
        for stale in [h for h in self._img_stats if h < hour - 1]:
            self._img_stats.pop(stale, None)

    def image_download_stats(self) -> dict[str, Any]:
        """Return image download health counters (last 1 hour + totals)."""
        hour = int(time.time() // 3600)
        cur = self._img_stats.get(hour, [0, 0])
        prev = self._img_stats.get(hour - 1, [0, 0])
        last_fail = None
        if self._img_last_failure:
            last_fail = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(self._img_last_failure)
            )
        return {
            "ok_1h": cur[0] + prev[0],
            "fail_1h": cur[1] + prev[1],
            "ok_total": self._img_total_ok,
            "fail_total": self._img_total_fail,
            "last_error": self._img_fail_last_error or None,
            "last_failure": last_fail,
        }

    def _note_image_failure(self, reason: str, url: str) -> None:
        """Count an image download failure; warn at most once per hour."""
        self._img_fail_count += 1
        self._img_fail_last_error = reason
        self._img_last_failure = time.time()
        self._bump_image_stat(False)
        _LOGGER.debug("Image download failed (%s): %s", reason, url)
        now = time.monotonic()
        if now - self._img_fail_last_log >= 3600:
            _LOGGER.warning(
                "Image download failed %s time(s) in the last period, last error: %s "
                "(cached pictures are kept, this is usually upstream noise)",
                self._img_fail_count,
                reason,
            )
            self._img_fail_last_log = now
            self._img_fail_count = 0

    async def open_door_sip(
        self, gate: dict[str, Any], trigger: str = "未知"
    ) -> dict[str, Any]:
        """Open door via SIP MESSAGE.

        ``trigger`` labels who asked for the unlock (面板 / 服务 / 自动 /
        重试按钮); it is kept on every history row so failures can be split by
        source later.
        """
        gate_key = f"{gate.get('type') or 'outdoor'}:{gate.get('deviceNumber') or ''}"
        if _should_suppress(
            self._last_ok_ts.get(gate_key), time.monotonic(), UNLOCK_MIN_INTERVAL
        ):
            self._door_stats["suppressed"] += 1
            self._notify_persist()
            _LOGGER.info(
                "Unlock for %s suppressed (%ss cooldown, trigger=%s)",
                gate.get("deviceNumber"),
                UNLOCK_MIN_INTERVAL,
                trigger,
            )
            raise WuYeBaoApiError("unlock suppressed: requested too soon after a success")
        # Auto-refresh SIP token if expired
        if not self.sip_jwt or self._sip_token_expires < time.time() + 300:
            try:
                await self.refresh_sip_token()
            except Exception as err:
                raise WuYeBaoApiError(f"Failed to refresh SIP token: {err}")

        if not self.sip_jwt:
            raise WuYeBaoApiError("SIP JWT not available")

        community_code = str(gate.get("communityCode") or self.community_code or "0")
        area_code = str(gate.get("areaCode") or "0")
        building_code = str(gate.get("buildingCode") or "0")
        unit_code = str(gate.get("unitCode") or "0")
        floor_code = str(gate.get("floorCode") or "0")
        device_number = str(gate.get("deviceNumber") or "")
        device_type = str(gate.get("type") or "outdoor")

        if not device_number or not self.owner_id:
            raise WuYeBaoApiError(f"Missing required fields: deviceNumber={device_number}, owner_id={self.owner_id}")

        def _do_unlock() -> dict[str, Any]:
            client = WuYeBaoSipClient(
                user=self.username,
                jwt=self.sip_jwt,
                sid=self.sip_sid,
            )
            return client.unlock(
                owner_id=self.owner_id,
                device_type=device_type,
                device_number=device_number,
                community_code=community_code,
                area_code=area_code,
                building_code=building_code,
                unit_code=unit_code,
                floor_code=floor_code,
            )

        gate_key = f"{device_type}:{device_number}"
        started = time.monotonic()
        attempts = 0
        last_error = ""
        # Dialect doors answer a SIP MESSAGE quickly, but the first MESSAGE
        # right after a boot/reconnect can be dropped (registration still
        # settling). Retry twice with backoff before surfacing an error, so a
        # single lost packet does not look like a broken lock.
        for delay in UNLOCK_RETRY_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            attempts += 1
            try:
                result = await asyncio.to_thread(_do_unlock)
            except Exception as err:  # noqa: BLE001 - retried below
                last_error = f"{type(err).__name__}: {err}"
                _LOGGER.warning(
                    "SIP unlock attempt %s/%s errored for %s: %s",
                    attempts,
                    len(UNLOCK_RETRY_DELAYS),
                    device_number,
                    last_error,
                )
                await self._async_refresh_sip_token_quietly()
                continue
            if result.get("ok"):
                self._record_unlock(gate_key, True, attempts, started, "", trigger)
                # Only a successful unlock starts the cooldown window; a
                # failed attempt must stay retryable immediately.
                self._last_ok_ts[gate_key] = time.monotonic()
                return result
            last_error = (
                f"status={result.get('status')} error={result.get('error', '')}"
            )
            _LOGGER.warning(
                "SIP unlock attempt %s/%s rejected for %s: %s",
                attempts,
                len(UNLOCK_RETRY_DELAYS),
                device_number,
                last_error,
            )
            await self._async_refresh_sip_token_quietly()

        self._record_unlock(gate_key, False, attempts, started, last_error, trigger)
        raise WuYeBaoApiError(
            f"SIP unlock failed after {attempts} attempts: {last_error}"
        )

    async def _async_refresh_sip_token_quietly(self) -> None:
        """Best-effort SIP token refresh between unlock retries."""
        try:
            await self.refresh_sip_token()
        except Exception as err:  # noqa: BLE001 - best effort
            self._door_stats["token_refresh_fail"] += 1
            _LOGGER.debug("SIP token refresh between unlock retries failed: %s", err)

    def _record_unlock(
        self,
        gate_key: str,
        ok: bool,
        attempts: int,
        started: float,
        error: str,
        trigger: str = "未知",
    ) -> None:
        """Remember the outcome of the last unlock attempt for this gate."""
        duration = round(time.monotonic() - started, 2)
        self._unlock_stats[gate_key] = {
            "ok": ok,
            "attempts": attempts,
            "duration": duration,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "error": error or None,
        }
        stats = self._door_stats
        stats["ok" if ok else "fail"] += 1
        counter = self._gate_counters.setdefault(
            gate_key, {"ok": 0, "fail": 0, "streak_fail": 0}
        )
        counter["ok" if ok else "fail"] += 1
        # Consecutive failures: a door that just failed twice in a row is far
        # more interesting than one with a bad lifetime ratio.
        counter["streak_fail"] = 0 if ok else int(counter.get("streak_fail", 0)) + 1
        if ok:
            counter["last_ok_time"] = self._unlock_stats[gate_key]["time"]
        stats["duration_sum"] += duration
        stats["duration_n"] += 1
        stats["last"] = {
            "gate": self._gate_label(gate_key),
            "ok": ok,
            "attempts": attempts,
            "duration": duration,
            "time": self._unlock_stats[gate_key]["time"],
            "error": error or None,
            "trigger": trigger,
        }
        trigger_counter = self._trigger_counters.setdefault(
            trigger, {"ok": 0, "fail": 0}
        )
        trigger_counter["ok" if ok else "fail"] += 1
        self._unlock_history.append(
            _history_entry(
                self._gate_label(gate_key),
                ok,
                attempts,
                duration,
                self._unlock_stats[gate_key]["time"],
                error,
                trigger,
            )
        )
        self._unlock_history = _trim_history(
            self._unlock_history, UNLOCK_HISTORY_LIMIT
        )
        self._notify_persist()

    def _notify_persist(self) -> None:
        """Ask the owner of this client to persist the door counters."""
        callback = self._persist_cb
        if callback is None:
            return
        try:
            callback()
        except Exception as err:  # noqa: BLE001 - persistence must never break
            _LOGGER.debug("Door stats persist callback failed: %s", err)

    def set_persist_callback(self, callback: Any) -> None:
        """Register a no-argument callback invoked after door counters change."""
        self._persist_cb = callback

    def door_stats_snapshot(self) -> dict[str, Any]:
        """Serialisable snapshot of the door counters (for ``Store``)."""
        return {
            "counters": dict(self._door_stats),
            "per_gate": {k: dict(v) for k, v in self._unlock_stats.items()},
            "gate_counters": {k: dict(v) for k, v in self._gate_counters.items()},
            "history": [dict(row) for row in self._unlock_history],
            "trigger_counters": {
                k: dict(v) for k, v in self._trigger_counters.items()
            },
        }

    def restore_door_stats(self, payload: dict[str, Any]) -> None:
        """Restore counters saved by a previous run (best effort)."""
        if not isinstance(payload, dict):
            return
        counters = payload.get("counters")
        if isinstance(counters, dict):
            for key in ("ok", "fail", "auto", "auto_fail", "token_refresh_fail",
                        "suppressed", "duration_n"):
                if isinstance(counters.get(key), int):
                    self._door_stats[key] = counters[key]
            if isinstance(counters.get("duration_sum"), (int, float)):
                self._door_stats["duration_sum"] = float(counters["duration_sum"])
            if isinstance(counters.get("last"), dict):
                self._door_stats["last"] = dict(counters["last"])
        per_gate = payload.get("per_gate")
        if isinstance(per_gate, dict):
            for key, value in per_gate.items():
                if isinstance(value, dict):
                    self._unlock_stats[str(key)] = dict(value)
        history = payload.get("history")
        if isinstance(history, list):
            self._unlock_history = _trim_history(
                [dict(row) for row in history if isinstance(row, dict)],
                UNLOCK_HISTORY_LIMIT,
            )
        gate_counters = payload.get("gate_counters")
        if isinstance(gate_counters, dict):
            for key, value in gate_counters.items():
                if not isinstance(value, dict):
                    continue
                ok_n = value.get("ok")
                fail_n = value.get("fail")
                streak = value.get("streak_fail", 0)
                last_ok = value.get("last_ok_time")
                if isinstance(ok_n, int) and isinstance(fail_n, int):
                    restored = {
                        "ok": ok_n,
                        "fail": fail_n,
                        "streak_fail": streak if isinstance(streak, int) else 0,
                    }
                    if isinstance(last_ok, str) and last_ok:
                        restored["last_ok_time"] = last_ok
                    self._gate_counters[str(key)] = restored
        trigger_counters = payload.get("trigger_counters")
        if isinstance(trigger_counters, dict):
            for key, value in trigger_counters.items():
                if not isinstance(value, dict):
                    continue
                ok_n = value.get("ok")
                fail_n = value.get("fail")
                if isinstance(ok_n, int) and isinstance(fail_n, int):
                    self._trigger_counters[str(key)] = {"ok": ok_n, "fail": fail_n}
        if self._unlock_stats:
            _LOGGER.info(
                "Restored door stats: %s total, %s gates with history",
                self._door_stats.get("ok", 0) + self._door_stats.get("fail", 0),
                len(self._unlock_stats),
            )

    def note_auto_open(self, ok: bool) -> None:
        """Record one doorbell-driven auto-open attempt (door poller)."""
        self._door_stats["auto"] += 1
        if not ok:
            self._door_stats["auto_fail"] += 1
        self._notify_persist()

    def _gate_label(self, gate_key: str) -> str:
        """Best-effort human name for a ``type:deviceNumber`` key."""
        number = gate_key.split(":", 1)[-1]
        for gate in self.gates or []:
            if str(gate.get("deviceNumber") or "") == number:
                return str(gate.get("alias") or gate.get("name") or number)
        return number

    def door_stats(self) -> dict[str, Any]:
        """Aggregate door-action counters (diagnostics)."""
        stats = self._door_stats
        ok = int(stats["ok"])
        fail = int(stats["fail"])
        total = ok + fail
        n = int(stats["duration_n"])
        return {
            "total": total,
            "ok": ok,
            "fail": fail,
            "success_rate": round(ok / total * 100, 1) if total else None,
            "avg_duration": round(float(stats["duration_sum"]) / n, 2) if n else None,
            "auto": int(stats["auto"]),
            "auto_fail": int(stats["auto_fail"]),
            "token_refresh_fail": int(stats["token_refresh_fail"]),
            "suppressed": int(stats.get("suppressed") or 0),
            "last": dict(stats["last"]),
            "per_gate": self._per_gate_breakdown(),
            "by_trigger": _trigger_rows(self._trigger_counters),
            "history": [dict(row) for row in reversed(self._unlock_history)],
            "incidents": _door_incidents(
                self._unlock_history,
                INCIDENT_GAP_SECONDS,
                INCIDENT_LIMIT,
                time.time(),
            ),
            "stale_gates": _stale_gate_rows(
                self.gates or [], self._gate_counters, time.time(), STALE_GATE_DAYS
            ),
            "degrading_gates": _degrading_gate_rows(
                self.gates or [],
                self._gate_counters,
                DEGRADING_GATE_RATE,
                DEGRADING_MIN_SAMPLES,
                FAILING_GATE_STREAK,
            ),
            "failing_gates": [
                row["gate"]
                for row in self._per_gate_breakdown()
                if int(row.get("streak_fail") or 0) >= FAILING_GATE_STREAK
            ],
        }

    def _per_gate_breakdown(self) -> list[dict[str, Any]]:
        """Per-gate success ratio, worst first (diagnostics)."""
        rows: list[dict[str, Any]] = []
        for key, counter in self._gate_counters.items():
            ok_n = int(counter.get("ok", 0))
            fail_n = int(counter.get("fail", 0))
            total = ok_n + fail_n
            if not total:
                continue
            last = self._unlock_stats.get(key, {})
            rows.append(
                {
                    "gate": self._gate_label(key),
                    "ok": ok_n,
                    "fail": fail_n,
                    "success_rate": round(ok_n / total * 100, 1),
                    "streak_fail": int(counter.get("streak_fail", 0)),
                    "last_ok_time": counter.get("last_ok_time"),
                    "last_result": "ok" if last.get("ok") else "fail",
                    "last_time": last.get("time"),
                    "last_attempts": last.get("attempts"),
                    "last_error": last.get("error"),
                }
            )
        rows.sort(key=lambda row: (-row["streak_fail"], row["success_rate"], -row["fail"]))
        return rows

    def unlock_stats(self, gate: dict[str, Any]) -> dict[str, Any]:
        """Last unlock result for ``gate`` (empty dict before the first try)."""
        key = f"{gate.get('type') or 'outdoor'}:{gate.get('deviceNumber') or ''}"
        return dict(self._unlock_stats.get(key, {}))

    async def start_monitor(self, gate: dict[str, Any]) -> dict[str, Any]:
        """Start monitoring by sending SIP MESSAGE."""
        # Auto-refresh SIP token if expired
        if not self.sip_jwt or self._sip_token_expires < time.time() + 300:
            try:
                await self.refresh_sip_token()
            except Exception as err:
                raise WuYeBaoApiError(f"Failed to refresh SIP token: {err}")

        if not self.sip_jwt:
            raise WuYeBaoApiError("SIP JWT not available")

        community_code = str(gate.get("communityCode") or self.community_code or "0")
        area_code = str(gate.get("areaCode") or "0")
        building_code = str(gate.get("buildingCode") or "0")
        unit_code = str(gate.get("unitCode") or "0")
        floor_code = str(gate.get("floorCode") or "0")
        device_number = str(gate.get("deviceNumber") or "")
        device_type = str(gate.get("type") or "wall")

        if not device_number or not self.owner_id:
            raise WuYeBaoApiError(f"Missing required fields")

        def _do_monitor() -> dict[str, Any]:
            client = WuYeBaoSipClient(
                user=self.username,
                jwt=self.sip_jwt,
                sid=self.sip_sid,
            )
            return client.monitor(
                owner_id=self.owner_id,
                device_type=device_type,
                device_number=device_number,
                community_code=community_code,
                area_code=area_code,
                building_code=building_code,
                unit_code=unit_code,
                floor_code=floor_code,
            )

        result = await asyncio.to_thread(_do_monitor)

        if not result.get("ok"):
            raise WuYeBaoApiError(
                f"SIP monitor failed: status={result.get('status')} error={result.get('error', '')}"
            )

        return result

    async def call_elevator_sip(self, gate: dict[str, Any]) -> dict[str, Any]:
        """Call the elevator via SIP MESSAGE (app: call_elevator).

        The app sends the SAME OD URI used for unlocking the unit door but
        with body {"id":null,"type":"call_elevator","content":{"room":...}}.
        room is the owner's flat number configured in the config flow.
        """
        if not self.room:
            raise WuYeBaoApiError("房间号未配置：请编辑集成配置填写房间号（如 1204）")

        # Auto-refresh SIP token if expired
        if not self.sip_jwt or self._sip_token_expires < time.time() + 300:
            try:
                await self.refresh_sip_token()
            except Exception as err:
                raise WuYeBaoApiError(f"Failed to refresh SIP token: {err}")

        if not self.sip_jwt:
            raise WuYeBaoApiError("SIP JWT not available")

        community_code = str(gate.get("communityCode") or self.community_code or "0")
        area_code = str(gate.get("areaCode") or "0")
        building_code = str(gate.get("buildingCode") or "0")
        unit_code = str(gate.get("unitCode") or "0")
        floor_code = str(gate.get("floorCode") or "0")
        device_number = str(gate.get("deviceNumber") or "")

        if not device_number:
            raise WuYeBaoApiError("Missing required fields: deviceNumber")

        def _do_call() -> dict[str, Any]:
            client = WuYeBaoSipClient(
                user=self.username,
                jwt=self.sip_jwt,
                sid=self.sip_sid,
            )
            return client.call_elevator(
                room=str(self.room),
                device_number=device_number,
                community_code=community_code,
                area_code=area_code,
                building_code=building_code,
                unit_code=unit_code,
                floor_code=floor_code,
            )

        result = await asyncio.to_thread(_do_call)

        if not result.get("ok"):
            raise WuYeBaoApiError(
                f"SIP elevator call failed: status={result.get('status')} error={result.get('error', '')}"
            )

        return result

    def find_own_gate(self, gates: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Find the owner's own unit-door gate (outdoor, unitId == self.unit_id).

        Used to build the RM (indoor-unit) URI for 户户通.  Falls back to the
        first outdoor gate so the feature still works when unitId matching
        fails.
        """
        if not gates:
            return None
        for g in gates:
            if g.get("type") == "outdoor" and self.unit_id and str(
                g.get("unitId") or ""
            ) == str(self.unit_id):
                return g
        for g in gates:
            if g.get("type") == "outdoor":
                return g
        return None

    def build_household_uri(self, gate: dict[str, Any]) -> str | None:
        """Build the RM indoor-unit SIP URI for 户户通.

        App format (captured from pcap):
            INVITE sip:RM-840-1-4-1-12-4@jhws.top;transport=tcp
        RM-<communityCode>-<areaCode>-<buildingCode>-<unitCode>-<floor>-<room>
        room "1204" -> floor 12, room 04 (leading zero trimmed: "2").
        """
        if not self.room or not gate:
            return None
        room = str(self.room)
        if len(room) >= 3:
            floor = room[:-2]
            room_code = str(int(room[-2:]))
        else:
            floor = room
            room_code = str(int(room))
        community = str(gate.get("communityCode") or self.community_code or "0")
        area = str(gate.get("areaCode") or "0")
        building = str(gate.get("buildingCode") or "0")
        unit = str(gate.get("unitCode") or "0")
        return f"RM-{community}-{area}-{building}-{unit}-{floor}-{room_code}"

    async def async_close(self) -> None:
        """Close the session."""
        await self._session.close()
