# Pai Push-Notify `/pending` 接口契约

StackChan 桌面机器人（官方 `stackchan-main` 固件，分支 `feat/pai-push-notify`）通过 **HTTP 轮询**从本 bridge 拉取待推送的 Pai 事件，命中后在设备本地做一次提醒：**让机器人用自己的头像语音气泡「说」出通知原文（琥珀色气泡）+ 对应表情 + 琥珀色灯 + 叮咚 + 舵机点头**。气泡、表情与灯**一直挂着，没有超时、也没有确认按钮**，直到用户开始跟小智说话（退出 idle）才交还给小智（气泡恢复白底黑字、灯与表情由小智接管）。

这是**推**方向的契约（设备主动拉）。与现有的**拉**方向（小智云 WSS MCP → `pi_ask` 等工具）互不干扰。

- 设备角色：**HTTP 客户端**（轮询方）
- bridge 角色：**HTTP 服务端**，实现 `GET /pending`
- 固件侧实现：`stackchan-main/firmware/main/hal/hal_pai_notify.cpp`
- 设备侧 base URL：`http://192.168.3.210:8787`（编译期 Kconfig `CONFIG_STACKCHAN_PAI_BRIDGE_URL`）

---

## 背景：为什么需要这个接口

现有的**拉**方向（`pi_ask` / `pi_status` 等 WSS MCP 工具）只能在**用户主动开口问**时才触发——是"人找信息"。但很多 Pai 事件是**机器该主动告诉人**的：长任务跑完了、需要确认了、报错了。用户不会一直盯着终端，也未必记得去问。所以需要一条**推**方向：Pai 事件发生 → StackChan 在桌面上叮咚 + 点头 + 闪灯提醒过去看一眼。

几个关键取舍，解释了这个接口为什么长这样：

1. **为什么不走小智云 TTS 播报？** 最初设想是往 xiaozhi 的 websocket 注入一段文字，让云端 TTS 念出来。**已验证此路不通**——云端把这种注入当成误唤醒，文字根本进不了 LLM，不会播报。所以"推"只能落到**设备本地能力**（头像语音气泡 / 提示音 / 舵机 / 灯），不依赖云端开一轮 TTS。

2. **为什么是设备轮询（HTTP 客户端），而不是 bridge 直接推到设备上的 HTTP server？** 让 ESP32 常驻一个 HTTP server 会带来三个麻烦：占内部 RAM（预算很紧）、需要给设备固定 IP 且保证入站可达、受睡眠影响。反过来让**设备主动拉**就全没有这些问题——无常驻 server、无需固定 IP、不受睡眠影响。代价是最坏 ~10s 延迟，对一个"提醒你过去看"的非关键通知完全可接受。

3. **为什么读即清、没有 `/ack`？** 这是个非关键提醒，丢了大不了下次事件再提醒，不值得为它上"两段式确认 + 重投"的可靠性机制。所以简化成**单次破坏性 GET**：返回即清空队列，至多送达一次。bridge 实现因此极简（一个 list + swap）。

4. **为什么只在小智 idle 时轮询？** 通知仪式（点头 + 声音）不能打断正在进行的语音对话。忙时本轮不拉，事件在 bridge 侧堆积，等空闲了一次性拉走。

5. **为什么一批多条是「依次气泡」而不是合并成一条？** 每条 `item` 的 `message` 原样显示在气泡上（是通知正文），所以一批多条会**一条接一条**地显示：先挂第一条，直到用户开口跟小智说话（退出 idle）它才消失，然后等下一次 idle 再出下一条——一次对话周期推进一条。这样每条正文都能被读到，而不是被挤成一行计数。展示期间（以及本地还没放完的队列非空时）**暂停轮询 bridge**（因为是破坏性读，避免把还没显示的内容清掉），新事件留在 bridge 队列，等本地队列放空且下一次 idle 时再拉。

一句话：这个接口是在"云端 TTS 注入不可行"的硬约束下，用**最低成本、对设备资源零负担**的方式，把 Pai 的主动事件送到用户眼前的方案。

---

## Request（设备 → bridge）

```http
GET /pending HTTP/1.1
Host: 192.168.3.210:8787
X-Device-Token: <token>        # 可选：仅当固件 CONFIG_STACKCHAN_PAI_BRIDGE_TOKEN 非空才发送（当前为空 → 不带此头）
Accept: */*
```

| 项 | 值 |
|---|---|
| Method | `GET` |
| Path | `/pending` |
| Query | 无 |
| Body | 无 |
| Header `X-Device-Token` | 可选，见上 |
| 频率 | 每 ~10s 一次，**仅在小智 ready 且 idle 时**才发（对话中不发，事件在 bridge 侧堆积） |
| 连接 | 每轮全新 TCP 连接，无长连接、无 cookie、无 keep-alive 依赖 |
| 设备侧超时 | 5000ms（`CONFIG_STACKCHAN_PAI_HTTP_TIMEOUT_MS`）——bridge 必须在此内返回 |

---

## Response（bridge → 设备）

**成功必须返回**：HTTP `200` + `Content-Type: application/json` + **合法 JSON body**。

有通知：
```json
{
  "items": [
    { "type": "result", "message": "Pai 完成了任务 X" },
    { "type": "result", "message": "Pai 完成了任务 Y" },
    { "type": "decide", "message": "Pai 需要确认" }
  ]
}
```

> 上例固件会**依次**显示三条气泡：先「Pai 完成了任务 X」（`result`→开心脸），用户开口后下一条「Pai 完成了任务 Y」，再下一条「Pai 需要确认」（`decide`→疑惑脸）。`message` 原样上气泡，`type` 只决定表情、不上屏。

无通知：
```json
{ "items": [] }
```

### 字段定义

| 字段 | 类型 | 必填 | 固件用途 |
|---|---|---|---|
| `items` | array | 是 | 缺失 / `null` / 非数组 → 固件当 **0 条**处理（成功、无动作，不崩） |
| `items[].type` | string | **建议必填** | **按此字段映射头像表情**：`result`→Happy（开心），`decide` / `permission` / `clarify`→Doubt（疑惑），其它值→Neutral（中性）。`type` 本身**不上屏、不分组计数**。**缺失或空字符串的条目会被直接忽略**（不显示） |
| `items[].message` | string | **建议必填** | **通知正文，原样显示在气泡上**。换行 / 制表符等连续空白会被固件折叠成单个空格（气泡是单行循环滚动组件，内嵌换行会撑破它）。缺失或空 → 气泡基本没有文字（只剩表情 + 灯 + 叮咚），所以务必带上、且尽量简洁单行 |

### 语义

- **读即清（destructive GET）**：返回 `items` 的同时，bridge **立即清空队列**。
- **至多送达一次**：无 `/ack`、无重投。设备可能因忙跳过若干轮，事件在 bridge 堆积，下次空闲一次性拉走。
- **一批多条依次显示**：多条 `items` 固件**一条接一条**显示，每条一张气泡（`message` 原文 + `type` 对应表情），每条各播一次叮咚 + 点头。当前这条**挂到用户下次开口才消失**，再 idle 时出下一条。
- **展示期间暂停轮询**：气泡在屏上时（以及本地队列还没放空时）固件**不再发 `GET /pending`**（避免破坏性读把还没显示的内容清掉）。新事件留在 bridge 队列，等本地队列放空且下一次 idle 时再拉。所以 bridge 侧队列在展示期间可能持续增长，属正常。
- **没有超时、没有确认按钮**：通知一直挂着，唯一的结束方式是用户开始跟小智说话（退出 idle）。届时气泡 / 表情 / 灯都交还给小智。

---

## 固件对响应的处理规则（决定 bridge 的边界行为）

| bridge 返回 | 设备行为 |
|---|---|
| `200` + `{"items":[...非空...]}` | 依次气泡显示每条 `message` 原文 + `type` 对应表情 + 琥珀灯 + 叮咚 + 点头；日志每条一行 `notify [type] (N more queued): message`。无 `type` 的条目被忽略 |
| `200` + `{"items":[]}` | 成功、无动作（视为可达） |
| `200` + `items` 缺失 / null / 非数组 | 当作 0 条，成功、无动作 |
| **非 200**（401 / 404 / 500 …） | 视为失败 → 打一次 `bridge unreachable`，本轮跳过 |
| body 非法 JSON / 空 body / HTML 错误页 | `deserializeJson` 失败 → 同样视为不可达 |
| 连接超时 / 拒绝 | 失败 → `bridge unreachable`（仅在通↔断**翻转**时打一次，不刷屏） |

> ⚠️ **不要返回空 body 或 HTML 错误页**——固件只认合法 JSON。即使 bridge 内部出错，也要么给 `200 {"items":[]}`，要么给明确的非 200 状态码。

---

## 最小交互示例

```
# 有事件
→ GET /pending
← 200 {"items":[{"type":"result","message":"build done"},{"type":"decide","message":"need confirm"}]}
   设备: 气泡显示 "build done"（开心脸）+ 琥珀灯 + 叮咚 + 点头
         日志 "notify [result] (1 more queued): build done"
         气泡与灯一直挂着（无超时、无确认按钮），直到用户开口跟小智说话才消失；
         期间暂停轮询。用户说完、再次 idle 后，气泡显示下一条 "need confirm"（疑惑脸）

# 无事件
→ GET /pending
← 200 {"items":[]}
   设备: 无动作
```

---

## bridge 实现建议

1. **队列 + 读即清**：一个内存 `list`（或 `collections.deque`）。`GET /pending` 时把整个 list `swap` 出来并清空，序列化成 `{"items":[...]}` 返回。
2. **入队来源**：Pai 事件（任务完成 / 需要确认 / 报错等）→ push 进队列 → 等设备来拉。可复用现有异步模式里"结果写队列"的那套。
   - **务必给每条带上 `type` 和 `message`**：`type` 决定头像表情（`result`→开心，`decide` / `permission` / `clarify`→疑惑，其它→中性），**没有 `type` 的条目会被直接忽略**（不显示）；`message` 是**气泡正文**，原样上屏（换行会被折叠成空格），所以尽量简洁、单行。`type` 字符串由你定义，固件只按上面几个值映射表情、其余一律中性。
3. **永远返回合法 JSON**（见上）。
4. **鉴权（可选）**：LAN 内可不鉴权（当前 token 为空、设备不带头）。若启用：校验 `X-Device-Token`，不匹配返回 `401`（设备当作 unreachable 记一条日志，不崩）。
   - 注意：改 token 需**重编固件**，且必须先 `rm firmware/sdkconfig` 再 `idf.py reconfigure`，否则 `sdkconfig.defaults.local` overlay 不生效。
5. **单设备单队列**即可。若将来多台 StackChan 轮询同一 bridge，读即清会把 items 分走——届时需按 device 分队列（现在不用管）。
6. **响应要快**：读即清、立即返回，别在 handler 里做阻塞操作（设备侧 5s 超时）。

### 参考实现骨架（Python / FastAPI 风格，仅示意）

```python
from fastapi import FastAPI, Header, Response
import json, collections

app = FastAPI()
_queue = collections.deque()          # 单设备单队列
_TOKEN = ""                            # 空 = 不鉴权

def push_event(type_: str, message: str):
    """Pai 事件产生时调用（其它模块/工具里）。
    type_ 必填：固件据此选择头像表情（result→开心，decide/permission/clarify→疑惑，其余→中性）；
        无 type 的条目会被直接忽略（不显示）。
    message 必填：作为气泡正文原样上屏。固件会把连续空白/换行压成单个空格再显示，
        建议 bridge 侧就给出单行、简洁的文案。"""
    _queue.append({"type": type_, "message": message})

@app.get("/pending")
async def pending(x_device_token: str | None = Header(default=None)):
    if _TOKEN and x_device_token != _TOKEN:
        return Response(status_code=401)
    # 读即清：一次性取走全部并清空
    items = list(_queue)
    _queue.clear()
    return {"items": items}           # 无事件时自然是 {"items": []}
```

> 本 bridge 现有代码是 `bridge/server.py` + `bridge/mcp_bridge.py`（WSS MCP，拉方向）。`/pending`（推方向）可作为一个独立的轻量 HTTP server 挂进同一进程，或单独起在 `:8787`。
