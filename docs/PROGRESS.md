# BotHeart 项目进度与归档

最后更新：2026-08-14

## 当前状态

- **版本**：0.1.0（工作区含一批未提交改动：触发机制 + 日志系统）
- **测试**：54 个全绿（`pytest tests/`）
- **部署**：Docker Compose 三服务运行中（botheart / napcat / qdrant）
- **QQ 接入**：已连通并稳定（NapCat WS 3001，token 认证通过）
- **LLM**：OpenCode Go 订阅（`https://opencode.ai/zen/go/v1`，模型 `deepseek-v4-flash`）
- **人设**：「心」人格宪法（完整注入 system prompt 顶部，最高优先级）

## 已完成功能

| 模块 | 说明 |
|---|---|
| Agent 编排器 | 流式回复（成句即推）、工具循环（≤3 轮）、人话化拆条、三类触发（@/引用/戳一戳） |
| 大上下文 | 历史超 60 条异步压缩为「摘要+关键原话」，多级压缩，不卡聊天 |
| 记忆系统 | 结构化记忆（主题/状态/版本链/置信度）+ 用户画像卡（LLM 聚合）+ Qdrant 向量（本地嵌入可用）+ 定期固化（10 分钟）+ 压缩归档保留原文 + 来源证据链接 |
| 审批安全 | 敏感工具需审批（沙箱默认），DB 留痕，Web 面板 + QQ 私聊 `/允许` `/拒绝`，admin_token 自动生成 |
| 插件系统 | 声明式插件 + 9 内置（roll/time/note/记住/calc/help/审批/whoami/dream），热加载 |
| 人设系统 | YAML 人设卡 + 情感引擎 + 人格宪法全文注入 + 主动对话调度 |
| Web 面板 | 10 页：状态/设置向导(14 家供应商预设)/人设/记忆/人物/插件/审批/QQ 接入(内嵌 NapCat)/测试对话/日志（运行+聊天记录切换） |
| 日志系统 | botheart.log 按天轮转（保留 14 天）、独立 chat.log 聊天记录（收发+戳一戳）、面板可查看 |
| 部署 | compose 三件套、.env 共享挂载持久化、国内镜像源说明、admin_token 自动生成 |

## 架构要点（记忆锚点）

- 分层：`适配器(OneBot11/Console) → 事件总线 → 编排器(AgentOrchestrator) → LLM/工具`
- 编排器集成：identity(person) + persona(宪法) + emotion + memory(recall/consolidate) + plugins + sandbox + approval
- 消息流：`handle_message → 身份解析 → 插件快速通道(命令不走LLM) → 群聊@判定 → _generate_reply(流式+工具) → 拆条发送 → 历史落库 → 异步压缩`
- 上下文注入顺序：宪法 → 人设字段 → 历史摘要 → 完整历史 → 当前消息
- 关键文件：`botheart/agent/orchestrator.py`（大脑）、`core/approval.py`、`core/llm.py`、`config.py`

## 已知问题

1. ~~QQ 消息"有的能回有的不能"~~（已解决：三类触发已实现——群聊被 @ / 回复引用机器人消息 / 戳一戳；其余群消息不回复为设计行为）
2. **Go 订阅无嵌入模型**：向量记忆降级 SQLite（已优雅处理，日志已优化）；如需向量检索需另配嵌入模型（Ollama/硅基流动等）
3. **面板保存 NapCat 配置热重连**：代码已加 `reconnect()`，需下次 `docker compose up -d --build` 后生效
4. **embed 404 曾刷日志**：已修复（vector init 降级日志去 traceback）

## 关键决策记录

| 决策 | 理由 |
|---|---|
| 用 OpenCode Go 端点 `zen/go/v1` 而非 `zen/v1` | 订阅通道 vs 按量通道，走错报 Insufficient balance |
| 人设宪法全文注入（不压缩） | 用户手写宪法，压缩会损失扮演质感 |
| NapCat WS host 改 0.0.0.0 | 容器间互连需要监听所有接口（原 127.0.0.1 只服务本机） |
| .env 挂载共享卷 | 面板保存的配置持久化，容器重启不丢 |
| 群聊默认仅 @/提名字回复 | 避免打扰群友（可配置扩展） |
| 三类触发：@ / 回复引用机器人消息 / 戳一戳 | 对齐常见 IM 机器人交互习惯；引用触发用 get_msg 确认发送者是 bot 再响应，避免误触发 |
| admin_token 文件存在则复用 | 避免每次重启更换 token 导致"每次都要重新登录" |
| 压缩归档而非删除 | 借鉴 max 的不可变账本：原文不可变保留，摘要可回溯，坏摘要不丢数据 |
| 本地嵌入引擎（fastembed） | 借鉴 Lilara 的本地向量化：解决供应商无嵌入模型时的向量记忆降级问题 |
| 记忆结构化与版本链 | 同主题新记忆取代旧记忆（superseded 标记，可审计回溯），召回只取当前有效版本，保证记忆不错乱 |
| 用户画像卡 | LLM 把人物记忆聚合为结构化画像（喜好/关系/重要事实/近况），注入上下文并展示在人物页 |

## 待办

- [x] ~~确认 QQ 消息不回复的具体场景~~（已按三类触发实现并测试）
- [ ] `docker compose up -d --build` 应用最新代码（热重连、日志优化）
- [ ] 实测「心」回复质感，按反馈调注入层
- [ ] （远期）opencode serve 作为深度工具接入（非 LLM 供应商）
