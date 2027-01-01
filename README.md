# 物业宝 Home Assistant 集成（wuyebao）

<p align="center">
  <img src="./custom_components/wuyebao/brand/logo.png" alt="物业宝" width="128"/>
</p>

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg?logo=homeassistantcommunitystore)](https://github.com/hacs/default)
[![HACS Action](https://github.com/RockJesus/ha-wuyebao/actions/workflows/hacs.yaml/badge.svg)](https://github.com/RockJesus/ha-wuyebao/actions/workflows/hacs.yaml)
[![hassfest](https://github.com/RockJesus/ha-wuyebao/actions/workflows/hassfest.yaml/badge.svg)](https://github.com/RockJesus/ha-wuyebao/actions/workflows/hassfest.yaml)
[![GitHub Release](https://img.shields.io/github/v/release/RockJesus/ha-wuyebao?logo=github)](https://github.com/RockJesus/ha-wuyebao/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

[中文](#中文) | [English](#english)

## English

**WuYeBao** is a Home Assistant integration for the 物业宝 (WuYeBao) property-management platform used by residential communities in mainland China. The cloud service is only available in mainland China, so this integration is only useful with a Chinese phone number and an active 物业宝 account.

It connects Home Assistant to your community's door-access system and exposes:

- 🔓 **Lock entities** for every gate of the community (community entrances + every building/unit door) — SIP-based remote door release
- 📹 **Live camera streams** (built-in RTSP server, loopback only) and per-gate "latest visitor" snapshot cameras
- 🚪 **Visitor auto-open** switch per gate, strictly limited to calls addressed to *your own flat*
- 🛎️ The `wuyebao_visitor_call` event fired for your own visitor calls, with snapshot URL, for precise automations
- 🛗 Elevator-call buttons per unit door, 户户通 (intercom) call button, QR-code door opening
- 📋 Sensors for community notices, alarms, repair tickets, visitor codes and call records

Verified in production with 27 gates / 190+ entities on Home Assistant 2026.10.

> ⚠️ **Privacy by design**: visitor snapshots, call events and auto-open only ever react to calls addressed to your own binding number (`callNumber`). Neighbours' visitors are never exposed, logged or auto-opened. The built-in RTSP server binds to `127.0.0.1` only.

### Installation

This integration is part of the **HACS default catalog**: in HACS → Integrations, search for **物业宝** (or `wuyebao`) and download, then restart Home Assistant. Manual installation is described below (中文).

---

## 中文

## 功能特性

- ✅ 用户名密码登录（client_id 与 App 对齐）
- ✅ Token 自动刷新（长期有效，突破7天限制）
- ✅ 门禁设备列表自动发现（**返回小区全部门**：小区门 + 各楼栋单元门，按楼栋/单元正确命名；实体按稳定 gate id 注册，更新不会删除已有门）
- ✅ 门锁实体（每个门禁一个实体，支持 SIP 开门）
- ✅ **来访自动开门**开关（每个门独立，开启后检测到该门访客呼叫立即自动开门，状态持久化）
- ✅ 最近访客摄像头实体（每个门一个，显示最后一次访客按门铃的抓拍照片，附访客时间属性；该门尚无访客时显示内置「暂无访客记录」占位图，不出现破损图）
- ✅ **实时视频流**（内置 RTSP 服务器，支持 go2rtc / ffmpeg 拉流观看监控，小区门/单元门均可实时观看；**自动续流**——画面中断自动重建会话）
- ✅ 实时监控摄像头属性直接显示 RTSP 地址（`rtsp://127.0.0.1:8556/<gate-id>`，仅 Home Assistant 主机本机可达）
- ✅ 传感器：用户名、小区信息、门禁流媒体地址（每门）、gate-id（每门）
- ✅ 诊断传感器「访客呼叫监测」：事件数 + 轮询次数/最近轮询时间/最近呼叫门/重启补发次数/错误次数，一个实体看清"按铃为什么没触发"（含 `已存令牌数`、`上次存活时间`、`重启补发次数`）
- ✅ **重启不丢呼叫**：已见呼叫令牌落盘，HA 重启（停机 ≤15 分钟）后到达的呼叫会以 `recovered: true` 补发一次事件
- ✅ 诊断传感器「串流会话监测」：当前活跃 RTSP 会话数 + 订阅者数/已出流会话/累计新建/看门狗重建/限流与空闲关闭/客户端断开关闭，用于排查"监控卡住"和会话泄漏
- ✅ **重复开门防抖**：同一把门开门成功后 5 秒内再要求开门会被忽略并计数（`被抑制的重复请求`），失败重试不受影响——自动化抖动不会把门禁刷到限流
- ✅ **独立的事故传感器「开门事故监测」**：状态值 = 未恢复的事故个数，属性只有事故本身，面板与自动化不用再从 30+ 个属性里挑
- ✅ **未恢复事故可直接驱动自动化**：`未恢复事故` / `未恢复事故数` + 每条的 `已持续分钟`，附现成可粘的提醒自动化（见下）
- ✅ **事故是否恢复、坏了多久**：每条「开门事故」都带 `恢复时间` / `状态` / `持续分钟`，能看出是自愈的还是还在坏
- ✅ **成功率退化预警**：门没坏透、也没长期不动，但成功率掉到 80% 以下（满 5 次）就会被列出来——比「连续失败」更早一步
- ✅ **自动开门失败率告警**：样本满 4 次且失败率过半时，「集成健康度」会直接点亮——这条链路没人值守，出问题得主动喊
- ✅ **按来源统计开门**：面板 / 服务 / 自动 / 重试按钮四种来源分开计数，失败率不会被自动开门「稀释」
- ✅ **「重试失败的门」按钮**：诊断说某把门连续失败时，按一下就对那把门重试一次开门；没有失败的门时直接拒绝，不会误开别处
- ✅ **`wuyebao.open_door` 服务**：按门名/ID/设备号开门（不用先找实体），可返回开门结果供自动化判断
- ✅ 开门记录重启不丢：累计开门统计与每把锁的「最近开门结果」落盘 `.storage`
- ✅ 诊断传感器「门禁执行监测」：累计开门次数/成功/失败/成功率/平均耗时 + 最近一次开门（门、结果、耗时、尝试次数、错误）+ 按门拆分（每把门的成功/失败/成功率/连续失败次数）+ 连续失败 2 次及以上的门 + 超过 7 天没成功开过的门 + 最近 20 次开门记录（时间/门/结果/人话原因/耗时）+ 把这些记录里同门 5 分钟内连续失败聚合成「开门事故」（次数、起止时间、原因） + 自动开门与 SIP 令牌刷新失败计数
- ✅ 诊断传感器「集成健康度」：一个数字看整套集成是否有问题（0 = 正常），属性 `异常项` 列出具体是门禁连续失败 / 门禁长期未成功 / 图片下载失败 / 访客轮询出错 / 串流被限流 / 串流会话重建中的哪几项，面板上挂一个实体即可
- ✅ 诊断传感器「图片下载失败（1小时）」：最近 1 小时图片下载失败次数 + 成功/失败累计、最近错误与时间，用于判断上游图片服务是否异常
- ✅ 主站实体：访客开门码（数量+有效期）、生成访客码按钮、人脸信息（图片实体，直接显示人脸照片）、小区公告、门禁报警、报修记录、呼叫记录（图片实体，直接显示最近呼叫抓拍图）
- ✅ **呼叫电梯**（每个单元门一个按钮，SIP call_elevator）
- ✅ **户户通呼叫**（主站按钮，SIP INVITE 呼叫室内机，可看室内机画面）
- ✅ **扫码开门二维码**（每门一个按钮，生成可刷新二维码，本地算法生成）

## 安装

### 方法一：HACS 安装（推荐）

本集成已进入 **HACS 默认目录**（[hacs/default](https://github.com/hacs/default)），无需再手动添加自定义仓库：

1. 确保已安装 [HACS](https://hacs.xyz/)
2. 打开 Home Assistant，进入 **HACS** → **集成**（Integrations）
3. 点击右下角 **+ 浏览并添加存储库**（Explore & add repositories）
4. 搜索 **物业宝** 或 **wuyebao**，点击进入
5. 点击 **下载**（Download），等待下载完成
6. 按提示 **重启 Home Assistant**

#### 后续更新

- HACS 检测到新版本后，集成卡片会出现 **更新**（Update）按钮，点击更新并重启 Home Assistant 即可

<details>
<summary>旧版手动添加自定义仓库的方式（现已不需要，仅供备用）</summary>

1. HACS → 右上角 **⋮** → **自定义存储库**（Custom repositories）
2. 存储库地址：`https://github.com/RockJesus/ha-wuyebao`，类别：**集成**
3. 回到 HACS 首页 → 集成 → 搜索 **物业宝** → 下载 → 重启 HA

</details>

### 方法二：手动安装

1. 到 Releases 页面下载最新版安装包（`wuyebao-ha-vX.Y.Z.zip`）：https://github.com/RockJesus/ha-wuyebao/releases
2. 解压后得到 `custom_components/wuyebao/` 文件夹
3. 将其复制到 Home Assistant 的 `custom_components/` 目录（覆盖旧版本）
4. 重启 Home Assistant

## 配置

1. 在 Home Assistant 中，进入 **设置** > **设备与服务**
2. 点击 **添加集成**
3. 搜索 "物业宝"
4. 输入手机号和密码
5. 点击提交（房间号由登录后的绑定编码**自动获取**，无需手动填写，呼叫电梯/户户通开箱即用）

## 实体说明

### 门锁实体

每个门禁设备会自动创建一个门锁实体：

- **名称**：根据设备别名/楼栋单元自动命名（如"小区门"、"单元门"）
- **状态**：始终显示锁定，解锁后 10 秒自动恢复锁定
- **解锁**：调用 `lock.unlock` 服务发送开门指令

**属性**：
- `device_id` - 设备 ID
- `device_type` - 设备类型（outdoor/wall）

### 开关实体

- **来访自动开门**（每门一个）：开启后，检测到该门有新的访客呼叫时立即自动开门；开关状态持久化保存，重启后保持

### 访客事件

`wuyebao_visitor_call` 在**本户**门禁产生新的呼叫时触发（只响应绑定房号的呼叫，其他住户的呼叫一律忽略），事件数据：

| 字段 | 说明 |
| --- | --- |
| `gate_id` / `gate_name` | 门禁 ID 与名称 |
| `device_number` / `call_type` | 设备号与呼叫类型 |
| `time` | 呼叫时间（上游原值） |
| `image_url` | 本次呼叫抓拍地址 |
| `location` | 门位置的现成文案，如「4栋1单元」「小区门」「单元门」，可直接推送 |
| `building` / `unit` / `floor` | 楼栋、单元、楼层编码（上游没有的字段为 `null`），用于更精细的判断 |
| `is_unit_door` | 单元门为 true，小区门为 false |
| `recovered` | `true` 表示这条是重启后补发的（HA 停机期间到达） |

**自动化示例（可直接粘到 automations.yaml）**

有访客按楼下门口机 → 手机收到带位置的推送和抓拍 → 通知上直接点「开门」：

```yaml
automation:
  - alias: 访客呼叫 - 推送并开门
    trigger:
      - platform: event
        event_type: wuyebao_visitor_call
    action:
      - service: notify.mobile_app_你的手机
        data:
          title: "门口有访客：{{ trigger.event.data.location }}"
          message: "{{ trigger.event.data.gate_name }} · {{ trigger.event.data.time }}"
          data:
            image: "{{ trigger.event.data.image_url }}"
            actions:
              - action: OPEN_DOOR
                title: 开门
      - wait_for_trigger:
          - platform: event
            event_type: mobile_app_notification_action
            event_data:
              action: OPEN_DOOR
        timeout: "00:01:30"
        continue_on_timeout: true
      - choose:
          - conditions:
              - condition: template
                value_template: "{{ wait.trigger is not none }}"
            sequence:
              - service: wuyebao.open_door
                data:
                  gate: "{{ trigger.event.data.gate_name }}"
                response_variable: door_result
              - service: notify.mobile_app_你的手机
                data:
                  message: >-
                    开门{{ '成功' if door_result.ok else '失败：' ~ door_result.error_hint }}
```

要把「只有楼栋门才自动开」这类规则写进去时，用 `trigger.event.data.building` / `unit` 判断即可，不需要按门名硬编码。

**重启补发规则**：集成把每个门"最近一次已见呼叫"的令牌存在 `.storage`，重启后若停机窗口不超过 15 分钟且某门的呼叫已变化，就补发一次事件（`recovered: true`），**但不自动开门**——人可能已经走了，晚几分钟开公共门比漏按更糟。停机更久则只重新记录、不补发。

### 服务

**`wuyebao.open_door`** — 按门禁开门，适合自动化 / 脚本按名字开门，不必先查实体 ID。

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `gate` | 是 | 门禁名称（如「小区门」「单元门」）、门禁 ID 或设备号、门禁 ID 或设备号；名称支持唯一模糊匹配 |
| `entry_id` | 否 | 配置了多个物业宝账号时指定配置项 |

勾选「返回结果」（`response_variable`）即可拿到执行结果，方便自动化判断成功与否：

```yaml
action:
  - service: wuyebao.open_door
    data:
      gate: 小区门
    response_variable: door_result
  - condition: template
    value_template: "{{ door_result.ok }}"
```

走的是和锁实体完全相同的 SIP 开门链路（含 3 次重试与令牌刷新）。

- **开门失败不会中断脚本**：服务返回 `ok: false`，并带上 `attempts`（试了几次）、`duration`（秒）、`error`（原始错误，排查用）与 `error_hint`（人话结论，如「门禁无响应（超时）」「门禁拒绝（令牌无效或已过期）」「网络连接失败（门禁或服务器不可达）」），推送里直接用 `error_hint` 即可
- **参数错误才报错**：门名找不到唯一匹配、集成未加载时仍然抛错（避免"以为开了其实没开"）
- 每次结果都写进「门禁执行监测」：`连续失败的门` 列出连续失败 2 次及以上的门（临时掉线），`长期未成功的门` 列出超过 7 天没成功开过、或试过但从未成功过的门（可能被物业停用、拆机）
- `长期未成功的门` 只统计有尝试记录的门：装好还没开过的门不会出现在列表里
- 权限与隐私过滤不变（只对本账号可见的门生效）

### 传感器实体

- **用户名** - 当前登录账号
- **小区** - 所在小区名称
- **门禁流媒体地址**（每门一个）：`rtsp://127.0.0.1:8556/<gate-id>`，**仅 Home Assistant 主机本机可达**（RTSP 服务器只绑定回环地址，不做局域网暴露）；go2rtc / ffmpeg 若与 HA 同机可直接复制使用
- **gate-id**（每门一个）：该门的门禁设备 ID
- **访客开门码**（主站）：值显示当前有效访客码数量（隐私：开门密码不进入实体状态，仅在生成后的系统通知中显示一次），属性含各码的起止时间（格式化显示）与有效状态
- **小区公告**（主站）：首页轮播/公告内容数与图片链接
- **门禁报警**（主站）：报警记录数与最新报警
- **报修记录**（主站）：未完成报修工单数

### 图片实体（image）

- **人脸信息**（主站）：直接显示最近的人脸抓拍照片（自动刷新，URL 变化即更新）
- **呼叫记录**（主站）：直接显示最近一次访客呼叫的抓拍照片（自动刷新，URL 变化即更新）

### 按钮实体

- **生成访客码**（主站）：点击后为当前业主生成 6 位访客开门密码（默认 1 小时有效，与 App 一致），生成后通过系统通知显示密码
- **呼叫电梯**（每个单元门一个）：点击后通过 SIP MESSAGE 呼叫该单元的电梯（`call_elevator`，目标为单元门 OD 地址，呼叫目标楼层为配置的房间号），电梯到达后自动停靠
- **户户通呼叫**（主站）：点击后通过 SIP INVITE 呼叫**自家室内机**（RM 地址，由房间号推导楼层/房号），建立音视频会话后可在 `rtsp://127.0.0.1:8556/rm-<房间号>`（仅 HA 主机本机可达）观看室内机画面（配合 go2rtc 可转 WebRTC）

### 摄像头实体

每个带摄像头的门禁设备（小区门、单元门）会自动创建两个摄像头实体：

**最近访客摄像头**
- **名称**：根据设备别名/楼栋单元自动命名（如"小区门最近访客"、"单元门最近访客"）
- **图像**：显示该门禁设备**最后一次访客按门铃后的抓拍照片**（呼叫记录严格按设备匹配，不会串图）；该门近期无访客呼叫时显示内置「暂无访客记录」占位图
- **属性**：`最近访客时间`（该抓拍记录的生成时间，为空表示该门近期无访客呼叫）、`gate_id`、`device_number`
- **挂载**：与门锁实体挂载在同一设备下

**实时监控摄像头（实时视频流）**
- **名称**：如"小区门实时监控"、"单元门实时监控"
- **机制**：集成内置 RTSP 服务器，通过 SIP INVITE 建立监控会话，H264 RTP 流经内置 RTSP 服务器转发（`rtsp://127.0.0.1:8556/<gate-id>`，仅 HA 主机本机可达）
- **go2rtc 集成**：在 go2rtc 配置中添加摄像头属性中的 `rtsp_url` 源即可转 WebRTC 实时观看
- **自动重试**：无媒体时自动挂断重试（最多 5 次，退避 4/6/10/15s），设备忙（486）时自动等待设备释放会话后重拨
- **自动续流**：门口机约 30s 后停止推流导致画面冻结时，看门狗自动检测静默并重建监控会话，持续观看无需手动操作
- **NAT 打洞**：自动复制 App 的 "probing data" + RTCP 打洞机制打通媒体通道（0.5s 持续打洞）

**工作原理**：
1. 登录后获取业主信息（含室内机 `bindingCode`）
2. 调用呼叫记录接口获取该室内机收到的门口机呼叫记录
3. 按设备严格匹配呼叫记录中的 `imageUrl`（阿里云 OSS 抓拍图）
4. 摄像头实体展示匹配的最新抓拍图
5. 实时视频流：RTSP 客户端拉流时，集成通过 SIP REGISTER → INVITE 建立与门口机的监控会话，收到 H264 RTP 后转发给 RTSP 客户端

**说明**：
- 单元门（outdoor）有呼叫记录，最近访客/实时监控均可正常显示
- 小区门（wall）如无呼叫/报警记录，摄像头显示"不可用"（不会错误显示其他门的图像）
- 可在物业宝 App 中按铃呼叫单元门，生成新的抓拍记录

**属性**：
- `gate_id` - 门禁设备 ID
- `device_number` - 设备号（a/b=小区门、数字=单元门）
- `rtsp_url` - RTSP 实时流地址（实时监控摄像头）
- `最近访客时间` - 最近访客抓拍记录时间（最近访客摄像头）

## API 说明

本集成基于物业宝 App 抓包分析，主要接口：

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/client/anon/token` | POST | 登录获取 Token（请求头需带 App 的 client_id） |
| `/api/client/anon/refresh_token` | GET | 刷新 Token |
| `/api/client/anon/client_token` | GET | 获取 SIP Token |
| `/api/device/grant/gates` | GET | 获取门禁列表 |
| `/api/owner/anon/owners/community` | GET | 获取业主信息 |
| `/api/owner/grant/owners` | GET | 获取业主详情（含室内机 bindingCode、unitId） |
| `/api/call/{page}/{size}/grant/calls` | GET | 获取呼叫记录（含门口机抓拍图） |
| `/api/repair/repairs` | GET | 获取报修记录 |
| `/api/invitevisitor/grant/invitevisitors` | GET | 获取访客开门码列表 |
| `/api/invitevisitor/grant` | POST | 生成访客开门码 |
| `/api/face/grant/faceinfo` | GET | 获取人脸信息 |
| `/api/content/anon/classify/contents` | GET | 获取小区公告/轮播 |
| `/api/alarm/grant/alarms` | GET | 获取门禁报警记录 |

**开门机制**：开门通过 SIP MESSAGE 发送，目标地址为设备 SIP 账号，消息体为 JSON 格式的解锁指令。

## 注意事项

- 本集成仅供学习交流使用
- 请遵守物业宝相关服务条款
- 开门功能已支持小区门、单元门
- 摄像头实体显示最近呼叫抓拍图；实时监控直接通过"实时监控"摄像头实体观看
- 如有问题请提交 Issue

## 开发

### 环境要求

- Home Assistant 2024.6+
- Python 3.10+

### 目录结构

```
wuyebao-ha/
├── custom_components/
│   └── wuyebao/
│       ├── __init__.py      # 集成入口（含 RTSP 服务器生命周期）
│       ├── const.py         # 常量定义
│       ├── api.py           # API 客户端
│       ├── config_flow.py   # 配置流程
│       ├── manifest.json    # 集成清单
│       ├── lock.py          # 门锁平台
│       ├── switch.py        # 开关平台（来访自动开门）
│       ├── button.py        # 按钮平台（生成访客码）
│       ├── sensor.py        # 传感器平台
│       ├── image.py         # 图片实体平台（人脸信息/呼叫记录）
│       ├── camera.py        # 摄像头平台（实时视频流）
│       ├── sip.py           # SIP 客户端（开门）
│       ├── sip_video.py     # SIP 监控呼叫（INVITE/RTP/打洞）
│       ├── rtsp_server.py   # 内置 RTSP 服务器
│       └── translations/    # 翻译文件
├── README.md                # 说明文档
├── LICENSE                  # 开源协议
└── hacs.json                # HACS 配置
```

## License

MIT License

## 开门事故提醒（可选）

一把门连续开门失败、且之后一直没有成功时，可以主动提醒。实体：`sensor.wu_ye_bao_zhu_zhan_men_jin_zhi_xing_jian_ce`。

属性 `未恢复事故` 每行含 `门` / `开始` / `结束` / `次数` / `提示` / `已持续分钟`，下面这段在"未恢复超过 10 分钟"时推送到手机（把 `notify.mobile_app_xxx` 换成你自己的服务）：

```yaml
automation:
  - alias: 物业宝 开门事故未恢复提醒
    trigger:
      - platform: template
        value_template: >-
          {{ state_attr('sensor.wu_ye_bao_zhu_zhan_men_jin_zhi_xing_jian_ce',
                        '未恢复事故数') | int(0) > 0 }}
        for: "00:10:00"
    action:
      - service: notify.mobile_app_xxx
        data:
          title: 门禁可能有问题
          message: >-
            {% set rows = state_attr('sensor.wu_ye_bao_zhu_zhan_men_jin_zhi_xing_jian_ce',
                                     '未恢复事故') or [] %}
            {% for r in rows[:3] %}
            {{ r['门'] }}：自 {{ r['开始'][11:16] }} 起连续失败 {{ r['次数'] }} 次，
            已 {{ r['已持续分钟'] }} 分钟未恢复（{{ r['提示'] or '未知原因' }}）
            {% endfor %}
```

想看是哪把门坏、坏了多久，直接看门禁执行监测的 `开门事故` 属性。
