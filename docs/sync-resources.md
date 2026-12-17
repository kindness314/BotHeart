# BotHeart 多端状态同步资源契约（v2.1 · `resource.changed`）

> 所有通过 Web 面板或伴侣端完成的写操作，在服务端提交成功（HTTP 2xx）后，通过 `sync_bus.bump(resource, actor=...)` 发布轻量失效事件，前端通过 `GET /api/sync/events`（SSE）接收并增量刷新。

## 资源键与触发路由对照表

| 资源键 | 触发写操作 | Web 影响页面 |
|---|---|---|
| `reading:queue` | `POST /api/reading/{plan,propose,propose_tensions}`、`POST /api/reading/works/*/ingest*`、`POST /api/reading/candidates/*/{adopt,reject,retire}` | `reading` |
| `reading:reflections` | `POST /api/reading/reflections*`、`POST /api/reading/self-summaries*` | `reading` |
| `persona:profile` | `PUT /api/persona`、`POST /api/growth/*/correct`、`POST /api/evolution/milestones` | `persona`, `status` |
| `persona:revisions` | `POST /api/persona/revisions*` | `persona` |
| `settings:core` | `PUT /api/settings`、`POST/PUT /api/plugins/*`、`POST /api/approvals/*/decide`、`PUT /api/channels/permission` | `settings`, `sandbox`, `plugins`, `approvals` |
| `settings:llm_profiles` | `PUT/DELETE/POST /api/llm_profiles/*` | `settings` |
| `memory:items` | `DELETE/POST /api/memories/*` | `memories`, `status` |
| `memory:trash` | `POST /api/message-trash*`、`POST /api/forget` | `history`, `memories` |
| `tasks:list` | `POST/PATCH/DELETE /api/tasks*` | `tasks` |
| `guardrails:rules` | `PUT/POST /api/guardrails/{cost,provider-cost,prices,resume}` | `guardrails`, `status` |
| `persons:list` | `POST/DELETE /api/persons*` | `persons` |
| `extension:<id>:state` | `POST /api/extensions/<id>/actions/*`、`ANY /api/ext/<id>/*`（写）、`NodeHub` 状态变化 | `features`, `status` |
| `extension:<id>:settings` | `POST /api/extensions/<id>/settings` | `features` |

## 冲突与回声规则
1. **写失败不发布**：仅在业务写操作提交成功（HTTP 2xx）后递增 `revision`；4xx/409/5xx 绝不误广播。
2. **本端回声过滤**：每个 Web 页签生成随机 `X-BH-Client-Id`（如 `web:<id>`），收到自身 `actor` 事件时不重复刷屏。
3. **编辑保护（语义 UI 红线）**：若目标页签正处于未保存编辑态（`dirtyPages`），绝不静默覆盖表单，改为就地弹出「其他终端已更新本页数据 · 刷新」提示条。
4. **防抖与后台懒刷新**：可见页签按 300ms 合并刷新；不可见页签仅标记为脏，下次切入该页签时再刷新。
