"""Constants for the 物业宝 integration."""

DOMAIN = "wuyebao"

# Configuration
CONF_USERNAME = "username"
CONF_PASSWORD = "password"

# Defaults
DEFAULT_BASE_URL = "https://wuye.jhws.top"
# App login uses this client_id (captured from reqable). The SIP token
# endpoint uses DEFAULT_SIP_CLIENT_ID below.
DEFAULT_CLIENT_ID = "984136508489469952"

# SIP Client credentials (auto-obtain SIP token)
DEFAULT_SIP_CLIENT_ID = "984136053449428992"
DEFAULT_SIP_CLIENT_SECRET = "b1f9e5b73281b518a46fbf9e612fbcdd"

# API Endpoints
API_TOKEN = "/api/client/anon/token"
API_REFRESH_TOKEN = "/api/client/anon/refresh_token"
API_CLIENT_TOKEN = "/api/client/anon/client_token"
API_OWNER_COMMUNITY = "/api/owner/anon/owners/community"
API_GATES = "/api/device/grant/gates"
API_OWNERS = "/api/owner/grant/owners"
API_CALLS = "/api/call/{page}/{page_size}/grant/calls"

# Community call-records TTL cache (visitor snapshots / auto-open):
# 26 camera entities + the 3s visitor poller + the hub poller share
# one /api/call list fetch per TTL instead of ~70 requests/min.
CALLS_CACHE_TTL = 5.0

# SIP unlock retry backoff (seconds). First attempt is immediate; the two
# extra attempts absorb a dropped MESSAGE right after boot/reconnect.
UNLOCK_RETRY_DELAYS = (0.0, 1.5, 3.0)
API_ALARMS = "/api/alarm/grant/alarms"
API_REPAIRS = "/api/repair/repairs"
API_INVITE_VISITORS = "/api/invitevisitor/grant/invitevisitors"
API_INVITE_VISITOR_CREATE = "/api/invitevisitor/grant"
API_FACE_INFO = "/api/face/grant/faceinfo"
API_CONTENTS = "/api/content/anon/classify/contents"

# Content types for the 小区公告/轮播 content API (classifyId = communityId)
CONTENT_TYPE_CAROUSEL = "TYPE_APP_CAROUSEL_ADS"

# Event fired on the HA event bus whenever a NEW visitor call is detected
# for the owner's own unit door (or a community wall gate).  Other units'
# door calls are intentionally NOT fired (issue #1: whole-community spam).
EVENT_VISITOR_CALL = "wuyebao_visitor_call"

# SIP
DEFAULT_SIP_SERVER = "new-sip.jhws.top"
DEFAULT_SIP_PORT = 58583

# 访客呼叫去重令牌的持久化存储：
# HA 重启后 seen 表不再从零开始，停机窗口内到达的呼叫可以补发事件。
VISITOR_SEEN_STORAGE_VERSION = 1
# 只在停机窗口不超过该秒数时补发事件（避免几小时/几天前的旧呼叫被重放）。
MISSED_CALL_MAX_AGE = 900
# 心跳落盘间隔：saved_at 必须代表"上次还活着"的时间，否则长时间无呼叫后重启
# 会被判定为停机过久而漏补发。令牌有变化时立即落盘。
VISITOR_SEEN_SAVE_INTERVAL = 120

# How many failures in a row make a gate worth flagging in diagnostics.
FAILING_GATE_STREAK = 2

# A door with no successful unlock for this many days is flagged as stale.
STALE_GATE_DAYS = 7

# How many recent unlock outcomes to keep (ring buffer, newest last).
UNLOCK_HISTORY_LIMIT = 20

# Consecutive failures of the same door within this window form one incident.
INCIDENT_GAP_SECONDS = 300
# How many incidents the diagnostics sensor exposes at most.
INCIDENT_LIMIT = 5
# Auto-open alarm:无人值守链路，失败率过高说明门禁或令牌出了问题。
AUTO_OPEN_MIN_SAMPLES = 4
AUTO_OPEN_FAIL_RATE_ALARM = 0.5
# 成功率退化预警：还没坏透，但已经明显不如从前。
DEGRADING_GATE_RATE = 0.8
DEGRADING_MIN_SAMPLES = 5
# 同一把门的开门冷却：成功开门后这么短时间内再要求开门会被忽略，
# 防止自动化抖动把门禁刷到限流（失败重试不受影响）。
UNLOCK_MIN_INTERVAL = 5.0
