# BotHeart Node Protocol v1 规范（Python Hub ↔ Go `botheart-node` 跨语言唯一契约）

> 本规范为 `BotHeart`（Python 中心）与 `botheart-node`（Go 分支节点）的共享唯一真相源，配合 `fixtures/valid_and_invalid.json` 黄金语料在双端同步回归。

## 1. 设计红线
1. **传输与业务解耦**：Node 只做受限基础设施代理（隧道、受限 HTTP 服务映射、本地授权、健康上报），不承载业务逻辑与 AI 编排。
2. **禁止任意 URL 代理**：Hub 只能提交 `service + method + relative_path + query`，目标 `upstream` origin 与上游凭据由节点本地配置独占持有。
3. **四方权限交集**：`实际允许 = 中心策略 ∩ 节点本地配置 ∩ 节点声明能力 ∩ 调用主体权限`。
4. **幂等性由节点裁定**：每条路由的 `semantics`（`read_only | idempotent | non_idempotent`）由节点本地配置定义，调用方不可升级幂等等级。
5. **未知结果语义**：非幂等请求派发后若连接断开或超时，必须返回 `OUTCOME_UNKNOWN`，**严禁**自动重试或跨链路重放。
6. **首版显式裁剪**：不纳入 WS-over-WS、任意 TCP/UDP 转发、大文件断点续传与远程脚本执行（`exec`/`run_script`）。

---

## 2. 路径与请求目标规范化规则（跨语言强一致）
两端在路由授权与转发前必须执行完全一致的拒绝规则（有歧义直接拒绝，不依赖语言默认规范化）：
- `path` 必须以 `/` 开头，长度 `1..1024`。
- 禁止包含 `://`、`\`、控制字符（`< 0x20` 或 `0x7f`）、`#`（fragment）、`?`（query 必须分离传参）。
- 禁止包含 `..` 或 `.` 路径段（包含编码后的 `%2e`、`%2f`、`%5c`、`%00`，大小写不敏感）。
- 禁止包含重复斜杠 `//`。
- 路由匹配默认**精确匹配**；显式声明前缀匹配（如 `/api/v1/*`）时必须按完整路径段边界匹配，禁止简单字符串 `startswith`。
- 节点转发上游时**默认禁止跟随 3xx 重定向**，剥离 Hop-by-hop 头、`Cookie`、中心 `Authorization`，并由节点本地注入上游凭据。

---

## 3. 传输连接与会话生命周期
- 节点主动连接中心 `WS /api/nodes/ws`（生产环境必须 `wss://` 且强制 TLS 证书与主机名校验）。
- 认证仅通过 HTTP 请求头 `Authorization: Bearer <node_token>` 传递，严禁放进 URL Query。
- 每次新连接由中心签发唯一 `session_id` 并单调递增 `generation`；新会话完成 `hello -> welcome` 后立即驱逐旧会话（防 Windows 休眠唤醒双会话串台），旧会话迟到响应一律丢弃。
- 三个独立状态分离：
  - `transport_status`: `connected | disconnected`
  - `node_status`: `ready | degraded | offline`
  - `service_statuses`: `{ "<service_id>": "healthy | unavailable | unknown" }`
- 三种保活机制职责分离：
  - **WS Ping/Pong**：中心每 `20s` 主动 Ping，确认底层 TCP 可达；
  - **Application Heartbeat**：节点每 `20s` 上报本地各服务健康状态（60s 无心跳判失联）；
  - **Request Deadline**：请求携带相对超时 `timeout_ms`（节点用本地单调时钟计时，不受跨机时钟偏差影响）。

---

## 4. 帧与资源预算（首版上限）
| 参数 | 首版上限 | 说明 |
|---|---:|---|
| 单节点最大并发请求 | 8 | 超限立即返回 `OVERLOADED` |
| 单控制消息大小 | 64 KiB | 超限断开并报错 |
| 普通 JSON 响应上限 | 1 MiB | 节点与中心双端强制 |
| 二进制响应上限 | 8 MiB | 节点与中心双端强制（Base64 仅用于小 JSON 包装或原生 Binary 帧） |
| 默认/最大单次超时 | 5,000 ms / 30,000 ms | 含排队时间 |

---

## 5. 控制消息结构（UTF-8 JSON）
所有消息统一携带 `"v": 1` 与 `"type"`：
- **`hello`**（Node → Hub）：`{"v":1,"type":"hello","node_id":"win-pc","instance_id":"inst-1","agent_version":"1.0.0","services":[{"id":"agentmeter","type":"http_service","routes":[{"id":"status","method":"GET","path":"/api/status","semantics":"read_only"}]}]}`
- **`welcome`**（Hub → Node）：`{"v":1,"type":"welcome","session_id":"sess-...","generation":3,"limits":{"max_concurrency":8,"max_control_bytes":65536,"max_response_bytes":8388608,"heartbeat_interval_ms":20000}}`
- **`heartbeat`**（Node → Hub）：`{"v":1,"type":"heartbeat","session_id":"sess-...","uptime_s":120,"service_statuses":{"agentmeter":"healthy"}}`
- **`http_request`**（Hub → Node）：`{"v":1,"type":"http_request","request_id":"req-...","service":"agentmeter","route_id":"status","method":"GET","path":"/api/status","query":{},"headers":{},"body_b64":"","timeout_ms":5000}`
- **`http_response`**（Node → Hub）：`{"v":1,"type":"http_response","request_id":"req-...","status":200,"headers":{"content-type":"application/json"},"body_b64":"...","truncated":false}`
- **`cancel`**（Hub → Node）：`{"v":1,"type":"cancel","request_id":"req-...","reason":"client_cancelled"}`
- **`error`**（双向）：`{"v":1,"type":"error","request_id":"req-...","code":"FORBIDDEN_ROUTE|INVALID_PATH|OVERLOADED|UPSTREAM_TIMEOUT|UPSTREAM_ERROR|OUTCOME_UNKNOWN|BAD_PROTOCOL","message":"..."}`
