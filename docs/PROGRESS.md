# BotHeart 项目进度与归档

最后更新：2026-08-16

## 当前状态

- **测试**：96 个全绿（`pytest tests/`，覆盖记忆/编排器/插件/适配器/前端工具/并发/安全/配置）
- **部署**：Docker Compose 三服务运行中（botheart / napcat / qdrant）
- **QQ 接入**：已连通并稳定（NapCat WS 3001，token 认证通过）
- **LLM**：OpenCode Go 订阅（`https://opencode.ai/zen/go/v1`，模型 `deepseek-v4-flash`）
- **人设**：「心」人格宪法（完整注入 system prompt 顶部，最高优先级）

## 已完成功能

| 模块 | 说明 |
|---|---|
| Agent 编排器 | 流式回复（成句即推）、工具循环（轮数可配 `agent_tool_rounds`，默认 3）、人话化拆条、三类触发（@/引用/戳一戳） |
| 大上下文 | 历史超 60 条异步压缩为「摘要+关键原话」，多级压缩，不卡聊天 |
| 记忆系统 | 结构化记忆（主题/状态/版本链/置信度）+ 用户画像卡（LLM 聚合）+ Qdrant 向量（本地嵌入可用）+ 定期固化（间隔可配）+ 压缩归档保留原文 + 压缩摘要落记忆 + 来源证据链接；召回/清理/截断参数全部可配置 |
| 审批安全 | 敏感工具需审批（沙箱默认），DB 留痕，Web 面板 + QQ 私聊 `/允许` `/拒绝`，admin_token 自动生成 |
| 插件系统 | 声明式插件 + 9 内置（roll/time/note/记住/calc/help/审批/whoami/dream），热加载 |
| 人设系统 | YAML 人设卡 + 情感引擎 + 人格宪法全文注入 + 主动对话调度 |
| Web 面板 | 10 页：状态(含数据导出)/设置(LLM+NapCat+对话行为+记忆系统+沙箱+主动对话，29 个可编辑键)/人设/记忆(主题+状态筛选)/人物(画像卡)/插件/审批/QQ 接入/测试对话(支持插件命令)/日志 |
| 日志系统 | botheart.log 按天轮转（保留 14 天）、独立 chat.log 聊天记录（收发+戳一戳）、面板可查看 |
| 部署 | compose 三件套、.env 共享挂载持久化、国内镜像源说明、admin_token 自动生成 |
| 部署体验 | NapCat 预置 onebot11.json 开箱即用 + 登录态卷持久化免重复扫码、start.bat/ps1 一键部署、uninstall.bat/ps1 一键卸载 |
| 桌面应用 | desktop/desktop_app.py：pywebview 外壳自动拉起后端 + token 注入免登录；build.ps1 打包 BotHeart.exe |

## 架构要点（记忆锚点）

- 分层：`适配器(OneBot11/Console) → 事件总线 → 编排器(AgentOrchestrator) → LLM/工具`
- 编排器集成：identity(person) + persona(宪法) + emotion + memory(recall/consolidate) + plugins + sandbox + approval
- 消息流：`handle_message → 身份解析 → 插件快速通道(命令不走LLM) → 群聊@判定 → _generate_reply(流式+工具) → 拆条发送 → 历史落库 → 异步压缩`
- 上下文注入顺序：宪法 → 人设字段 → 历史摘要 → 完整历史 → 当前消息
- 关键文件：`botheart/agent/orchestrator.py`（大脑）、`core/approval.py`、`core/llm.py`、`config.py`

## 已知问题

1. ~~QQ 消息"有的能回有的不能"~~（已解决：三类触发已实现——群聊被 @ / 回复引用机器人消息 / 戳一戳；其余群消息不回复为设计行为）
2. ~~Go 订阅无嵌入模型~~（已解决：`BOTHEART_EMBED_ENGINE=local` 启用 fastembed 本地 bge 中文向量，离线可用）
3. **面板保存 NapCat 配置热重连**：代码已加 `reconnect()`，需下次 `docker compose up -d --build` 后生效
4. ~~embed 404 曾刷日志~~（已修复：vector init 降级日志去 traceback）
5. ~~新增记忆不进向量库~~（已修复 2026-08-16：`MemoryStore.add()` 漏调 `_embed_and_upsert`，向量召回实际退化为纯 SQLite；补向量路径测试）
6. ~~mock 模式固化游标不推进~~（已修复 2026-08-16：`run_consolidation` 把启发式摄取也挡在 `not llm.mock` 之外，切回真实模式会重复处理积压；现仅跳过 LLM 总结，游标照常推进）
7. ~~压缩历史蒸发出记忆系统~~（已修复 2026-08-16：压缩归档消息后固化查询 `archived=0` 跳过它们，既无启发式摄取也无 LLM 总结，只剩 kv 摘要；现压缩摘要落为 SEMANTIC 记忆 `source_type=compaction`，私聊按绑定归属 person、群聊不落防跨人泄露，可被向量检索/画像聚合）
8. ~~压缩按 ts 归档误伤同秒消息~~（已修复 2026-08-16：`ts IN` 会把未进摘要的同 ts 消息一并归档，改为按 id 精确匹配）
9. ~~单字人设名群聊误触发~~（已修复 2026-08-16：「心」等单字名子串匹配会让「开心」「中心」等群消息全触发，现长度 <2 的名字只靠 @/引用触发）
10. ~~.env.example 缺字段~~（已修复 2026-08-16：补 `BOTHEART_OWNER_BINDING`、`BOTHEART_MEMORY_CORE_MAX`，删除 config.py 重复的 `memory_recall_k`；已脚本校验 config 字段与示例全对齐）
11. ~~/记住 /note 记忆与召回脱节~~（已修复 2026-08-16：插件用 `msg.sender_id`（平台 id）写 CORE 记忆，而固化/召回/画像用内部 `person.id`，手动记忆对召回、画像卡、固化全部不可见；现 PluginContext 注入 `person_id_of` 解析回调，插件记忆统一归属内部 person_id）
12. ~~桌面应用免登录 token 注入失效~~（已修复 2026-08-16：`webview.start(inject_token, window, token)` 的第三个参数会被 pywebview 当作 localization，token 传不进函数；改闭包传参）
13. ~~prompts.py 死代码~~（已清理：`CONSOLIDATION_PROMPT` 无人引用，固化实际用 consolidate.py 的 `_CONSOLIDATION_PROMPT`）
14. ~~嵌入模型配置不生效~~（已修复 2026-08-16：`LLMClient.embed()` 硬编码 `text-embedding-3-small`，`llm_embed_model` 配置与面板设置从未生效；现 embed 接受 model 参数，main 注入配置）
15. ~~测试台回复不进历史~~（已修复 2026-08-16：`handle_text` 不传 on_part 导致 parts 为空，assistant 回复不落库、emotion 不观察，多轮测试对话 LLM 看不到自己上轮回复；现与 `_reply_inner` 一致落库）
16. ~~昵称缓存无界增长~~（已修复 2026-08-16：`OneBot11Adapter._name_cache` 只查过期从不清理，长期运行累积所有戳过 bot 的用户条目；超 500 条时清理过期项）
17. ~~探测 LLM 阻塞事件循环~~（已修复 2026-08-16：`_probe_llm` 用同步 `urllib.request` 在 async 端点内最多阻塞 8 秒，测试连接期间整个 bot 卡住；改 `asyncio.to_thread`）
18. ~~超长消息原样进记忆库~~（已修复 2026-08-16：EPISODIC/CORE 记忆直接存整条用户消息（最长 3000 字符），污染向量与召回；截断到 300 字符）
19. ~~主动问候不进历史~~（已修复 2026-08-16：`proactive_message` 发送后不落库，用户回复时上下文缺失 bot 自己刚发的问候；现落库为 assistant 历史）
20. ~~db.py ALTER 列表重复~~（已清理：`messages ADD COLUMN archived` 出现两次）
21. ~~测试台 last_texts 无界增长~~（已修复 2026-08-16：`ConsoleAdapter.last_texts` 每次插件回复 append 永不清理，只保留最近 200 条）
22. ~~限流历史队列 key 累积~~（已修复 2026-08-16：`_reply_history` 按通道存 deque 永不移除 key，通道数超 500 时清理空队列）
23. ~~插件事件总线构造时序脆弱~~（已修复 2026-08-16：main 先以 `ctx_builder=None` 构造 PluginLoader 后赋值，`__init__` 里 `_fetch_bus()` 必失败导致 `_bus` 恒为 None、插件生命周期事件全被丢弃；`_emit` 改惰性重取）
24. ~~编排器 start 非幂等~~（已修复 2026-08-16：重复调用会重复订阅事件，每条消息触发多次回复；加 `_started` 保护）
25. ~~前端 app.js 语法错误~~（已修复 2026-08-16：`loadStatus` 状态概览三元表达式 `+` 后直接接 `:`，整个 app.js 解析失败、Web 面板 JS 全挂；node --check 校验通过，Python 测试不覆盖 JS 属盲区）
26. ~~状态页容器缺失、section 未闭合~~（已修复 2026-08-16：`index.html` 状态页缺 `statusGrid`/`statusExtra` 两个容器导致 `loadStatus` 抛 null 错误、状态页全挂；且状态 section 缺 `</section>` 导致 DOM 结构错乱。无头浏览器逐 tab 实测发现）
27. ~~切到测试对话页报 TypeError~~（已修复 2026-08-16：`TAB_LOADERS.chat = () => {}` 返回 undefined，`switchTab` 对其调 `.catch` 抛错；改 `async () => {}`）
28. ~~人设文件损坏致 bot 全线静默~~（已修复 2026-08-16：热编辑 persona.yaml 写坏（YAML 语法错/字段类型错）时 `PersonaManager.get()` 抛 ValidationError，所有消息处理失败且 bot 不回复；现回退默认人设并告警）
29. ~~主动对话群聊遍历浪费~~（已修复 2026-08-16：`_run_round` 遍历群聊通道时 `_find_person` 永远查不到（channel_id 是群号非用户），静默跳过；显式过滤 GROUP 通道并注释设计意图）
30. ~~.env / persona.yaml 非原子写入~~（已修复 2026-08-16：面板保存设置/人设直接覆盖文件，进程崩溃会留下半写文件；改临时文件 + 原子替换）
31. ~~固化并发重复摄取~~（已修复 2026-08-16：定时循环与 `/梦境` 手动触发并发跑 `run_consolidation`，同时读游标导致同一批消息被两次摄取（重复记忆 + 重复 LLM 扣费）；加 asyncio.Lock 防重入）
32. ~~llm_temperature 配置从未生效~~（已修复 2026-08-16：面板可编辑并写入 .env，但所有 LLM 调用都不传 temperature，`LLMClient.stream_chat` 硬编码 0.8 与配置 0.85 也不一致；现编排器/固化/压缩/主动对话全部传 `settings.llm_temperature`，`stream_chat_with_tools` 补 temperature 参数）
33. ~~web_host / web_port 配置形同虚设~~（已修复 2026-08-16：全仓仅 Dockerfile 硬编码 8080，两个配置字段无任何消费者，用户改 `BOTHEART_WEB_PORT` 无效；main.py 加 `python -m botheart.main` 入口按配置监听，README 同步更新）
34. ~~reconnect 后 self_id 不刷新~~（已修复 2026-08-16：热重连后不重新拉取登录账号，换号/首次未登录时 `_self_id` 保持旧值/空，@ 剥离、is_self、戳一戳判定全部失效；reconnect 后补 get_profile 刷新）
35. ~~/calc 幂运算 DoS~~（已修复 2026-08-16：`9**9**9` 产生天文数字，Python 大整数运算耗尽 CPU/内存；指数上限 100、结果上限 10^12，超限拒绝）
36. ~~测试台消息不截断~~（已修复 2026-08-16：`handle_text` 未按 `max_message_chars` 截断，超长输入打爆 LLM 上下文；与 OneBot 适配器行为对齐）
37. ~~语音段发送类型错误~~（已修复 2026-08-16：`_to_onebot` 对 VOICE 段发 `{"type": "voice"}`，OneBot v11 无此段类型会被 NapCat 忽略，语音消息发不出去；统一映射为 `record`）
38. ~~本地嵌入首次下载被探针超时误杀~~（已修复 2026-08-16：`VectorStore.init` 探针超时 10s，本地 fastembed 首次使用需下载 55MB 模型（慢网数分钟），超时导致 `available=False` 且 `_init_done` 已置位、本次运行全程降级 SQLite；探针超时改可配置，本地引擎放宽到 10 分钟）
39. ~~身份解析每条消息都 UPDATE bindings~~（已修复 2026-08-16：`resolve` 的 SELECT 不含 name 列，`row.get("_name")` 恒空导致 `name != ""` 恒真，每条消息都写一次 bindings.name（即使未变）；SELECT 补 name 列，仅实际变化才更新）
40. ~~embed_local_model 字段缺失致 local 嵌入启动崩溃~~（已修复 2026-08-16：`main.py` 引用 `settings.embed_local_model` 但 config.py 从未定义，`BOTHEART_EMBED_ENGINE=local` 时启动即 AttributeError，此前从未跑通；补字段并加回归测试）
41. ~~工具/记忆/沙箱参数硬编码不可调~~（已配置化 2026-08-16：`agent_tool_rounds`（思考轮数）、`sandbox_retry_attempts`（沙箱失败重试）、`rate_window_s`、`memory_recency_halflife_days`、`memory_delete_importance/age_days`、`memory_content_max_chars`、`initiator_channel_cooldown_s` 全部开放；面板新增「对话行为/记忆系统/代码沙箱」三组设置项，快照动态覆盖全部可编辑键）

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
| 同通道串行处理 | 群聊连发消息按序处理，防止并发回复乱序与历史竞态 |
| 会话策略 | 群白/黑名单、私聊策略（all/owner/none）、撤回消息归档不引用 |
| 测试台走命令通道 | 面板测试对话支持 /whoami、/梦境 等插件命令 |
| 数据导出备份 | /api/export 一键导出全部数据为 JSON |
| 安全加固 | 记忆按说话人隔离（私聊绝不写 global）、入站消息截断、回复限流、数据目录权限收紧、面板默认 127.0.0.1 |
| 遗留治理 | 引用缓存用完即删、CORE 记忆容量上限归档、测试对话不参与固化、戳一戳豁免限流、启发式摄取接入固化流程、状态页数据体积显示 |
| 参数配置化 | 工具轮数/沙箱重试/记忆衰减等影响 Bot 效果的数字全部开放为 BOTHEART_* 配置并上面板（带中文说明），用户可调而无需改代码 |

## 待办

- [x] ~~确认 QQ 消息不回复的具体场景~~（已按三类触发实现并测试）
- [ ] `docker compose up -d --build` 应用全部改动（唯一未实际部署的环节）
- [ ] 实测「心」回复质感与画像卡效果，按反馈调注入层
- [ ] 桌面应用 BotHeart.exe 本机打包验证（headless 环境无法开窗）
