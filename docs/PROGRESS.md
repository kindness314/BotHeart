# BotHeart 项目进度与归档

最后更新：2026-12-10

## 当前状态

- **测试**：168 个全绿（`pytest tests/`，覆盖记忆/编排器/插件/适配器/前端/情绪/并发/安全/配置/任务板/GitHub 提醒）
- **部署**：单容器 all-in-one（`docker/Dockerfile` 基于 `mlikiowa/napcat-docker`）：QQ NT + NapCat + Qdrant v1.19.1 + BotHeart 同容器， NapCat/QQ 进程由 BotHeart 面板统一托管（容器模式）；管理面板仅本机回环绑定（127.0.0.1:8080），3001/6333/6099 不对外
- **QQ 接入**：群聊 @/引用/戳一戳触发；回复首条带引用、emoji 表情贴标、多句合并降频；首次登录面板扫码（登录态持久化 `data/qq/`，之后快速登录免扫码）
- **LLM**：真实 deepseek-v4-flash（OpenCode Go 无嵌入接口，嵌入用 fastembed 本地 bge-small-zh，512 维）
- **情绪**：多维基本情绪（喜悦/悲伤/愤怒/焦虑/惊喜）+ 跨会话持久化，驱动表情贴标与回复风格
- **人设**：「心」人格宪法（完整注入 system prompt 顶部，最高优先级）
- **安全**：admin_token 空时仅回环放行（非回环 401）、NapCat WS/WebUI 强随机 token、Docker 端口回环绑定（详见「已知问题」#56-60）

## 已完成功能

| 模块 | 说明 |
|---|---|
| Agent 编排器 | 流式回复（成句即推）、工具循环（轮数可配 `agent_tool_rounds`，默认 6）、人话化拆条、三类触发（@/引用/戳一戳） |
| 大上下文 | 历史超 60 条异步压缩为「摘要+关键原话」，多级压缩，不卡聊天 |
| 记忆系统 | 结构化记忆（主题/状态/版本链/置信度）+ 用户画像卡（LLM 聚合）+ Qdrant 向量（本地嵌入可用）+ 定期固化（间隔可配）+ 压缩归档保留原文 + 压缩摘要落记忆 + 来源证据链接；召回/清理/截断参数全部可配置 |
| 审批安全 | 敏感工具需审批（沙箱默认），DB 留痕，Web 面板 + QQ 私聊 `/允许` `/拒绝`，admin_token 自动生成 |
| 插件系统 | 声明式插件 + 11 内置（roll/time/note/记住/calc/help/审批/whoami/dream/reminder/web_search），热加载 |
| 人设系统 | YAML 人设卡 + 情感引擎 + 人格宪法全文注入 + 主动对话调度 |
| Web 面板 | 10 页：状态(含数据导出)/设置(LLM+NapCat+对话行为+记忆系统+沙箱+主动对话+搜索，41 个可编辑键)/人设/记忆(主题+状态筛选)/人物(画像卡)/插件/审批/QQ 接入/测试对话(支持插件命令)/日志 |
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

0. **2026-10-03 架构变更：三容器 → 单容器 all-in-one**。`docker/Dockerfile` 重写为基于 `mlikiowa/napcat-docker`（含 QQ NT/NapCat/Xvfb），追加 uv 装 Python 3.12 + BotHeart + Qdrant 静态二进制；`entrypoint.sh` 编排 Xvfb/Qdrant（等就绪）/BotHeart；NapCatManager 新增容器模式（检测 `/opt/QQ/qq`）：管理 QQ 进程生命周期、写 onebot11.json、读二维码。首次登录强制扫码（新环境密码登录必触发风控验证码），登录成功写标记后启用 `-q` 快速登录。镜像 VOLUME `/app/napcat/config` 与 `/app/.config/QQ` 已显式挂到 `data/`。旧 napcat_qq/qdrant_data 卷数据已迁移，卷可手动删（docker volume rm napcat_qq qdrant_data fastembed_cache）。**QQ 登录态已过期，需在面板重新扫码一次。**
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

### 2026-08-18 部署验证（docker compose 首次真实部署）

42. ~~面板状态页人设名恒空~~（已修复：`ServiceStatus.to_dict()` 硬编码 `persona_name: ""`，watcher 赋值的实例属性从不被读取，api.py 取到的正确值又被 status_fn 的 `""` 覆盖；改读 `self.persona_name`）
43. ~~pyproject 缺 fastembed 依赖~~（已修复：`BOTHEART_EMBED_ENGINE=local` 在容器部署时静默降级——local_embed.py 延迟导入，fastembed 从未进 pyproject，容器镜像必然没有；补 `fastembed>=0.3` 后本地嵌入可用，首次下载模型 55MB）
44. ~~向量集合维度不匹配写入失败~~（已修复：mock 伪向量 64 维创建集合后切 local 512 维，upsert 每次 400 拒绝且只记 warning 无感知；`VectorStore.init` 现检测集合维度与当前嵌入不一致时删除重建并告警）
45. ~~向量召回部署环境恒坏~~（已修复：qdrant-client 1.12+ 移除 `client.search`，部署环境 1.19.0 下 `search` 每次 AttributeError → 向量召回静默降级 SQLite，宿主测试因旧版/未覆盖而全绿；改 `query_points` 并 hasattr 兼容旧版）
46. ~~mock 测试对话污染真实历史~~（已修复 2026-08-18，见 #48：mock 模式的 assistant 回复不再落库）
47. **Docker 运维整理（2026-08-18）**：① 删除 Nekro-Agent 遗留（08-13 并行尝试的另一 QQ bot 框架：4 容器 + 2 卷 + 网络 + kromiose 镜像）；② open-design 项目改名 `omp-open-design`（数据卷迁移保留 7.5MB，omp 的 MCP 走 OD_DAEMON_URL 端口 7456 不受影响）；③ BotHeart compose 项目名 `docker` → `botheart`（顶层 `name:` + 三服务 `container_name:` + 卷固定名，NapCat 登录态与 qdrant 数据卷迁移保留，端口不变）
48. ~~mock 测试对话污染真实上下文~~（已修复：`_save_history` 对 mock 模式的 assistant 模板回复跳过落库（用户消息照常、固化不受影响）；新增回归测试 `test_mock_reply_not_saved_to_history`，全量 97 绿）
49. ~~SQLite 默认 journal 模式并发写锁库~~（已修复：`db.init` 加 `PRAGMA journal_mode=WAL` + `busy_timeout=5000` + `synchronous=NORMAL`，聊天写入并发不互锁）
50. ~~面板保存配置在 Docker 部署下 500~~（已修复：`_env_write` 的 `os.replace` 原子替换在 bind mount 上报 Device busy，面板保存**任何**设置都 500 且不持久化（仅内存生效、LLM 不热更新）；改为 `os.replace` 失败时回退直接覆盖写；napcat_qq 的 docker/.env 分支同理）
51. ~~群聊不生效（send_msg/get_login_info 全部 action 超时）~~（已修复：`OneBot11Client._run` 的 `await on_event(data)` 阻塞 WS recv 循环——消息处理要跑 LLM 数秒，期间 NapCat 回的 action 响应（发消息/查登录态）读不到全部 10s 超时，群聊/私聊回复发不出去，但事件接收正常（NapCat 侧验证 0.2s 即响应，问题在客户端）。改事件入 `asyncio.Queue` 由独立 `_event_worker` 处理，recv 循环只快速分发；修复后 action 超时归零）
52. ~~群聊 @ 触发失效（群聊不回复）~~（已修复：`OneBot11Adapter` 为文本去噪剥离对机器人的 @ 段，但编排器 `_should_respond` 的 @ 触发判定依赖 `segments` 里的 AT——剥离后永远判定不到，单字人设名又不做子串匹配（见 #9），导致群聊 @ 不回复（引用触发正常）。`ChatMessage` 加 `mentioned` 字段，adapter 剥离 @ 时打标记，编排器据此触发；补测试 `test_group_at_other_not_mentioned`）
53. **群聊回话优化（2026-08-18）**：① 首条回复带引用（`REPLY` 引用被回复群消息，后续拆条/合并条不带；`_reply_inner.flush_send` 用 `is_first` 只给整条回复第一条加引用）；② 短句攒到 80 字或 2 段合并发一条降频，超长按 `reply_split_len` 切分；③ 语义切分重构——`feed` 不再把**单换行**当切分符（原来动作行「（微微一愣，…）」被单独切出刷屏），只按句末标点/空行切，且**括号未闭合时不切**，动作描述与主句结为同一语义单元
54. ~~情感引擎从两维升级为多维~~（已增强 2026-08-18：`EmotionState` 加 **joy/sadness/anger/fear/surprise** 五个基本情绪维度（保留 valence/arousal），`EmotionEngine` 关键词分别驱动各维，`dominant()` 推当前主打情绪注入 prompt；情绪状态**持久化到 kv 表跨会话/重启保持**（`EmotionEngine(db=...)`，observe 自动 load/save）；补多维与跨会话恢复测试）
55. ~~表情贴标改按回复内容动态选~~（已改 2026-08-18：从「收到时按情绪状态三档」改为**回复生成后按回复文本基调**选（`_emoji_for_text` 扫描回复关键词→QQ 表情 id），触发仍限群聊 @/引用）

### 2026-08-19 安全扫描与加固（全量 pytest 105 绿）

56. ~~Docker 端口全映射 0.0.0.0，局域网直连~~（已修复：`docker-compose.yml` 把 **Web 面板 8080** 与 **napcat 3001/6099** 全部改为 `127.0.0.1:` 回环绑定；容器间仍走内部 bridge 网络（`napcat:3001`）互通，不依赖宿主映射，杜绝 LAN/公网直连。napcat **3000（HTTP API 调试口）不映射宿主**——本机 vercel dev 进程占用 127.0.0.1:3000，且 botheart 走 3001 WS 足够；如需 HTTP 调试可自行映射其它宿主端口）
57. ~~admin_token 为空时不鉴权~~（已修复：`web/api.py` `_make_require_auth` 未配置 admin_token 时**仅放行回环客户端**（127.0.0.1/::1/localhost），非回环一律 401——即使 bind 0.0.0.0 也会拒局域网/公网请求，不再无鉴权暴露；补 2 个 auth 契约测试 `test_auth_no_token_loopback_allowed_nonloopback_denied` / `test_auth_with_token_validates_bearer`）
58. ~~NapCat WS/WebUI 弱/空 token~~（已加固：运行时 `onebot11_<QQ号>.json` 的 WS token 对齐 `BOTHEART_NAPCAT_TOKEN` 保持兼容，`webui.json` token 换 24 位随机；**模板 `onebot11.json`（被 git 追踪）还原为空 token**，避免把真实 token 打进 git；仅改 gitignored 运行时文件）
59. **安全扫描结论（无高严重硬编码）**：源码零硬编码密钥（`grep sk-/ghp_/AKIA/password=` 无命中）；`.env`/`docker/.env`/`data/`（含 admin_token.txt/botheart.db）全 gitignore 且 git 历史无 sk- 泄漏；SQL 全参数化；`/calc` 用 AST 白名单非 eval；yaml 全 safe_load；sandbox `--network none` 隔离
60. **重建部署验证（2026-08-19）**：`docker compose up -d --build` 三服务启动；botheart 成功连上 NapCat `ws://napcat:3001`（证明新旧 token 对齐、WS 鉴权生效）；`netstat` 确认 8080/3001/6099 全部仅回环绑定，无 `0.0.0.0`/`[::]` 局域网暴露

### 2026-08-29 桌面应用真机打包验证

61. ~~build.ps1 在 Windows PowerShell 5.1 下解析失败~~（已修复：脚本是 UTF-8 无 BOM，`powershell -File` 按 GBK 解码中文导致 `Write-Host "[错误]…"` 报 "Array index expression is missing" 解析错误，无法打包；补 UTF-8 BOM 后 `powershell -File desktop\build.ps1` 三步骤全绿）
62. **BotHeart.exe 本机打包验证通过（2026-08-29）**：PyInstaller 6.22.2 + Python 3.14.5 产物 18MB onefile；真机（有桌面会话）启动后弹出主窗口「BotHeart — 有心的 AI 家人」1280×840，WebView2 渲染树完整（Chrome_WidgetWin + RenderWidgetHost + D3D）；后端日志完整还原免登录链路——首次 `/api/status` 401 → localStorage 注入 token + reload → `/api/status` 200 → 面板自动拉取 settings/persona/approvals 全部 200，登录态生效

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
| Docker 端口回环绑定（127.0.0.1） | 管理面板/NapCat 默认仅本机访问，杜绝 LAN/公网直连；容器间内部 bridge 网络互访不依赖宿主端口映射，功能不受影响 |
| admin_token 空时非回环拒绝 | 未配置 token 也不在 0.0.0.0/LAN 下无鉴权暴露（仅回环本机放行），Admin 面板最坏情况不裸奔 |
| NapCat WS token 对齐 BOTHEART_NAPCAT_TOKEN | BotHeart↔NapCat 带 token 鉴权连接；模板 onebot11.json 保持空 token 不入库，运行时配置才硬化 |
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
| 固化排除 console 通道 | 固化摄取 `WHERE channel_key NOT LIKE 'console:%'`（consolidate.py:195）：console/测试台对话参与固化会污染真实记忆与画像卡，与「测试对话不参与固化」同源设计 |
| 沙箱容器加固 | 沙箱跑 LLM 生成的不可信代码：nobody 运行 + 只读根 + 唯一可写 /tmp(tmpfs 256MB) + cap_drop ALL + no-new-privileges + 无网络 + 512MB 内存/1 核/256 pids 上限；socket 只挂在主容器（起沙箱用），沙箱容器内无 socket——主容器被 RCE 才等于宿主 root，沙箱代码逃逸需先打穿容器边界 |

## 待办

### 优化方向（2026-10-03 记录）

1. ~~**NapCat 等一系列状态问题**~~（2026-10-04 完成）：`/api/napcat/status` 聚合为唯一状态源，新增 `phase` 状态机（stopped/starting/connected/online/error），docker 独立容器模式从适配器推导；前端 QQ 页所有状态从单端点渲染（`renderNapcatState`）
2. ~~**QQ Bot 开放范围控制**~~（2026-10-04 完成）：后端逻辑本已有（`group_allow`/`group_block`/`private_policy`/`owner_binding`），补了面板 UI——设置页新增「开放范围」卡，`_EDITABLE_KEYS` 注册三键，保存即热更新（`setattr(deps.settings)` 与 orchestrator 同一单例）
3. ~~**模型列表自动更新**~~（2026-10-04 完成）：新增 `/api/settings/llm_models` 代理端点（GET `{base_url}/models`）；前端 datalist 合并实时拉取+预设去重，「刷新模型列表」按钮 + 选供应商/加载设置页自动静默拉取；修复 urllib 被 Cloudflare 按 UA 403（`_HTTP_UA` 浏览器头，`_probe_llm` 同修）；embed 输入框补 datalist
4. ~~**UI 优化：合并重复显示**~~（2026-10-04 完成）：QQ 页「NapCat 进程」+「登录状态」两卡合并为「NapCat 状态」卡；已登录自动隐藏扫码卡；docker 模式只隐藏控制按钮行（保留登录信息展示）
5. **记忆系统优化**（准备进行）：待细化方案
6. **沙盒工具系统优化与改进**（准备进行）：待细化方案

### 2026-10-04 代码库全面优化（10 项）

**bug/稳定性修复**：
- 群聊历史带发送者名：`AgentTurn.sender_name` + 组装上下文时群聊 user 消息加「【名字】」前缀（历史+当前消息），LLM 不再分不清谁说的；私聊不加省 token
- 工具循环末轮文本丢失：for-else 兜底推送 `last_round_content`（轮数耗尽仍在调工具时最后一轮文本不再静默丢弃）
- LLM 显式超时：三处 create + embed 加 `timeout=settings.llm_timeout_s`（新配置，默认 120s；原 SDK 默认 600s 会把通道锁占死）
- llm.py 硬编码默认模型（gpt-4o-mini 等）全部回退 settings 对应字段
- onebot client `close()` 补取消 `_event_task`（原只取消连接任务，事件 worker 泄漏）；`_teardown` 对取消任务补 `gather` 收尾
- DB 索引：messages(channel_key,ts)、memories(person_id,status,created_at)、approvals(status,created_at)、bindings(person_id)，旧库启动自动补
- config 启动校验：30 个数值字段加 Field 范围约束，private_policy/embed_engine 加枚举 validator（非法值启动即报错）

**功能增量**：
- token 用量统计：`stream_options.include_usage`（不支持时自动降级重试）+ 非流式 resp.usage，按模型分桶累计，`/api/status` 暴露，设置页 LLM 卡展示（↑prompt ↓completion 次数）
- 会话记录页：新 tab「会话」，/api/channels（通道+消息数）+ /api/messages（时间倒序分页），左通道列表右消息流，「加载更早」保持视口不跳
- 语音 ASR：`botheart/core/asr.py`，get_record（NapCat 侧转 mp3，免 ffmpeg 解 silk）→ OpenAI 兼容 /audio/transcriptions；语音段转写后替换为文本段进上下文，失败降级 [语音] 占位不阻断；配置 asr_enabled/asr_base_url/asr_api_key/asr_model（空复用 LLM），设置页可编辑

### 2026-10-04 用量持久化 + opencode session 修复

- **token 用量持久化**：`LLMClient.load_usage()` 启动恢复 + main.py `_usage_persist_loop` 每 60s 写 kv 表(key=`llm_usage`,JSON) + `_teardown` 关停前最后落盘;崩溃最多丢一分钟用量
- **opencode Go `x-opencode-session`**(2026-09-03 起强制,缺失直接 400 MissingSessionID):`LLMClient` 内聚 `_session_headers()`——base_url 含 opencode.ai 才附加,全局稳定 ID 存 `data/llm_session.txt`(首次生成复用),对话路径按 channel key 作 per-request session ID 覆盖(`extra_headers`);orchestrator 三处调用(工具循环/直通/压缩摘要)传 channel;非 opencode 供应商自动 no-op
- **⚠️ 发现**:当前 opencode key 订阅失效(403 `An active OpenCode Go subscription is required`),真实 LLM 调用全部失败;header 修复已验证生效(错误从 400 变 403),续订或换供应商后即恢复,用量统计随即可见

- **用量采集修复**(2026-10-04):DeepSeek 的 usage 挂在 `finish_reason` chunk(choices 非空),原逻辑只在空 choices chunk 采集导致漏记;改为任意 chunk usage 非空即记(每请求一次去重)。已切换 DeepSeek 官方 API(`deepseek-chat` 后端实为 `deepseek-flash`),热切换+真实对话+用量计数实测通过

- **人格表现优化**(2026-10-04):① system prompt 模板去「主人」框架(与宪法"不刻意拉近"关系观冲突),对话示例格式改「对方/你」;② 宪法非空时省略喜好/习惯/相处/底线基础段(宪法已涵盖,双重表述稀释注意力),新增 `BASICS_TEMPLATE` 仅在无宪法人设时注入;③ 情感注入数值→行为化(`describe()` 输出"此刻心情偏向喜悦;状态偏安静,回复慢一点也自然…"+ 不外述情绪的指导),数值 LLM 无法转成语气;④ persona.yaml 补 4 条对话示例(问候/倾诉/被质疑/不知承认)——抽象原则执行力弱,示例才是语气锚点。实测:回复从"话多主动找话题"变为"动作极简、理解式提问、不急着安慰"

- **人格第二轮迭代**(2026-10-04,用户反馈驱动):① 宪法身份段去「情绪陪伴与心理支持相关工作」职业暗示——该描述让模型调用"心理咨询师"图式(复述情绪+邀约提问的机械人际感);② 表达段加反咨询话术约束(不复述情绪确认/不"想说说吗"式邀约)及**口语约束**(一句话说一件事/用词具体/禁"因此然而于是"书面连接词/禁文艺表达/语气词不滥用);③ 行为段收紧动作:多数回复无动作,出现时必须可观察细微(视线/手指/呼吸),"安静了一下""笑了笑"属表演禁用;④ 对话示例重写为结构互异 4 条(无动作 3 条+轻动作 1 条,提问全部朋友式),防模型套单一句式模板。实测两轮:书面腔/文艺腔消除,动作从每条必有降为偶尔点缀

- **人格第三轮迭代**(2026-10-04,三无角色参考):宪法表达段扩充克制原则("我在"式安慰/碎句/细节代替抒情/不懂直接问);行为段封禁"（X了一会儿）"句式+括号开场。实测:口语与记忆引用(拿铁细节)生效;括号开场是 flash 模型 RP 先验,prompt 负约束打不动,接受现状

- **人格第四轮迭代**(2026-10-04):宪法表达段加「多气泡」(想到一句发一句,双换行拆分——利用 feed/on_part 语义切分能力)+「单次单问不出选择题」。实测:多气泡生效,内容质量最佳(记忆运用+具体建议);选择题/括号开场未压住,且暴露阅读理解失误(原文"把医生挠了"被误读)。结论:prompt 层收益已尽,残留三项(括号开场/选择题/理解力)均为 flash 模型能力边界,停止堆约束

- **宪章结构重构**(2026-10-04):表达段从 900 字补丁堆拆为四层小节(原则/语言质地/交流方式/分寸/消息形态),负约束归位;行为段三个禁例提炼为可泛化原则(「描述心理状态的词不是动作」)。动机:补丁式增长导致主题混杂、负约束占比 11:4、同义重复稀释注意力。实测无退化,括号开场/选择题残留确认为模型边界

- **表情现代语义**(2026-10-05):新增 `botheart/schemas/face_map.py`——QQ face id→语义文本映射,名称取自 NapCat 官方 `face_config.json`(329 条全量),现代网络语境注释叠加层(14=微笑标注"死亡微笑/呵呵/阴阳"、277=狗头保命、272=呵呵哒、264=捂脸、98=抠鼻不屑等);`extract_text` 的 face 段从 `[表情]` 占位(丢失 id)改为语义文本,未知 id 降级 `[表情#id]`。入站表情语义进上下文与历史落库

- **工具调用与看图**(2026-10-05):
  - `calculate` LLM 工具(calc.py 复用 ast 安全求值,与 /calc 命令共用 `_safe_eval`)——此前插件系统**零 LLM 工具**,工具循环空转
  - 工具循环重构:工具常驻后改为**聊天模型 + 增量推流**(原来攒轮缓冲 + think_model 会让每条闲聊都走 deepseek-reasoner,首泡延迟 10s+;前置语如「我算算」直接发出更像真人);后定版**始终聊天模型**(沙箱代码出错靠工具轮自纠正,think 模型延迟不值)
  - 看图:`core/vision.py` 视觉模型描述(新配置 `vision_model`/`vision_base_url`/`vision_api_key`,留空复用主 LLM 接口)→ 未配置时 NapCat `ocr_image` 兜底(只识别图中文字);描述**写回 raw_text 随历史落库**(QQ 图链会过期,后续轮次可追问"刚才那张图");取代旧 `image_vision` 内联多模态路径(deepseek 不支持视觉且图链过期)
  - 面板暴露视觉三字段,`vision_api_key` 打码;NapCat ocr_image 端点实测可用
  - **已启用 DeepSeek 视觉**(2026-10-05 下午):`.env` 配 `BOTHEART_VISION_MODEL=deepseek-flash`(DeepSeek 官方视觉模型,2026-08 上线,与主 LLM 同 key/接口;注意 `deepseek-chat`/`deepseek-reasoner` 本身不支持图片)。**坑:deepseek-flash 是推理模型,thinking 会烧光 max_tokens 致输出为空**(finish_reason=length)——vision.py 对 deepseek 系模型自动带 `extra_body={"thinking": {"type": "disabled"}}`。实测:描述准确,~2s


- **定时提醒 + 联网搜索 + 沙箱完整化**(2026-10-05 晚):
  - **定时提醒**:`core/scheduler.py`——`scheduled_tasks` 表(一次性/每天,通道绑定) + 后台循环到期经编排器送回原会话;插件 `reminder` 提供三工具:`schedule_reminder`(LLM 归一化时间:delay_minutes/run_at HH:MM/完整日期/daily HH:MM)、`list_reminders`、`cancel_reminder`(同通道才能删);`PluginContext` 新增 `scheduler`,`invoke_tool` 可传当前消息携带通道。实测:登记/查询/取消/跨通道拒删/过去时间拒绝 + 容器内到点真实送达
  - **联网搜索**:插件 `web_search`——`search_provider`:`bing`(免 key 抓 HTML,`b_algo` 块正则解析;块内另有 `<link>` 等标签,不能用 h2 紧邻正则) 兜底 + `bocha`/`tavily`(需 key,`search_api_key` 打码进面板)。bing 实网实测出结果
  - **沙箱完整化**:镜像升级 numpy/pandas/matplotlib + fonts-noto-cjk(中文标注);`runner.py` 收集 `SANDBOX_OUT` 目录产出文件(base64 回传,单文件 4MB/总量 8MB/5 个上限);`SandboxResult.files` + `run_with_files()`;orchestrator 直调与**审批回放**两条路径都把 image/* 产出以 base64 图片段发回会话(NapCat 收 `file: base64://...`),非图片类型仅列名;沙箱描述补能力说明;compose 挂载 `/var/run/docker.sock`(容器内控制宿主 Docker 起沙箱,此前 FileNotFoundError 停用)
  - `agent_tool_rounds` 默认 3→6(多步链:搜索→沙箱画图→发图);全量 115 测试通过;`test_settings_snapshot_covers_all_editable_keys` 删除两处默认值钉死断言(快照覆盖才是该测试的本职)


- **小优化 + 沙箱安全边界**(2026-10-05 深夜):
  - **bing 链接还原**:`web_search` 结果链接是 `bing.com/ck/a?...&u=a1<base64url>` 跳转壳(且 href 里 `&amp;` 转义,需先 unescape),解码 `u=` 还原真实 URL,失败回退原样。实网验证全部真实链接
  - **沙箱非图片文件发送**:`Adapter.send_file()` 基类默认 False,onebot11 用 NapCat `upload_group_file`/`upload_private_file`(base64 免落盘),console 记 `[文件] name`;编排器 `_send_sandbox_files` 改收 channel 统一服务直调与审批回放两路径;图片仍走图片段。实测 hello.txt 经审批回放送达
  - **重复提醒拦截**:`schedule_reminder` 同会话同内容(去首尾空格)已有活跃提醒时返回提示而非再登记
  - **沙箱容器加固**:nobody(65534)运行 + 只读根文件系统 + `/tmp` tmpfs(256MB,mode=1777) + `HOME=/tmp`(matplotlib 字体缓存落 tmpfs) + cap_drop ALL + no-new-privileges + mem 512MB/nano_cpus 1 核/pids 256。实测:matplotlib 出图正常、uid=65534、写根被拒、联网被拒;docker inspect 复核参数生效


### 2026-10-05 安全审计（四片并行 security-reviewer,全部修复经实测)

**确认可利用并已修复**：
- **审批页/QQ 列表页存储型 XSS**(高危):loadApprovals 的 requester_name/tool_name/args/channel_key 与好友/群列表的 nickname/group_name 未转义直拼 innerHTML,QQ 群成员改昵称埋载荷→管理员开面板即执行,可窃取 localStorage 的 admin_token 接管面板。全部改 esc();审批 args 同时改为 details 展开全文(治盲批)
- **沙箱结果管道注入**(高危):沙箱子进程经 /proc/ppid/fd/1 可先于 runner 向 exec 管道写伪造结果行/伪造文件清单,且 exec_start 无界缓冲可打爆宿主内存。修复组合:runner 改 Popen+start_new_session+收尾 killpg(孙进程无法存活到结果写出后,顺带修掉池化容器后台进程残留);exec 管道经 `head -c 16MB` 截断;manager 取**最后一条 id 匹配**的结果行(伪造只能在前);files 宿主侧重新校验(4MB/5个/8MB/basename)
- **审批盲批**(高危):/审批 列表无 args、面板 args 截断 40 字符、EVENT_APPROVAL_REQUESTED 无订阅者却谎称已通知。修复:订阅事件→owner_binding 私聊推送完整参数(截 1500 字);/审批 列表带参数摘要(300 字);面板 args 全文展开
- **.env 换行键注入**(中危):_env_quote 不拦 \n,面板字符串字段可注入新配置行(如关掉沙箱审批)。值含控制字符直接 400

**理论风险已修复**:审批 decide 竞态双执行(改原子 UPDATE WHERE status='pending'+rowcount 判定,DB 新增 execute_mod)、reminder 无配额(每通道 20 条+内容截 200)、沙箱无 nofile 上限(4096)、collect_files 跟随符号链接(islink 跳过)、token 非时序安全比较(hmac.compare_digest)、回环判定(XFF 伪造:uvicorn proxy_headers=False + ipaddress.is_loopback)、LLM 无 max_tokens(llm_max_tokens 默认 4096)、ASR 下载无上限(流式截断 25MB)、热更新绕过 Field 约束(config validate_assignment=True)、面板无安全头(CSP/nosniff/DENY 中间件)、NapCat 弱 token 1234567890(轮换 32 位随机)、EVENT_PERSONA_CHANGED 未导入致广播静默失败(顺手修)

**记录为后续(有行为/部署影响,需决策)**：
- **私聊记忆在群聊被召回**(中):Alice 私聊沉淀的记忆/画像在她群里@bot时注入上下文,回复全群可见。建议群聊过滤 source_channel=私聊的记忆+群聊不注入画像——行为变更,待确认
- **主容器 root + docker.sock**(中):entrypoint 以 root 跑 botheart;RCE 即宿主 root。缓解方向:主进程 gosu 降权/docker-socket-proxy
- **供应链未固定**(低):基础镜像 :latest、uv/qdrant 无校验和、pip 包不固定版本
- **QQ 密码 MD5 经 environment 注入**(低):docker inspect 可读,建议文档标注口令等价物
- **图片 URL 未经校验传给视觉端点/OCR**(低-理论):SSRF 发生在 DeepSeek/NapCat 侧,泄露面有限
- **自我记忆投毒**(信息):/记住 任何人可写自己 CORE 记忆,审批闸门不可被 prompt 注入绕过,影响有限

**审计修复验证**:攻击代码实测——沙箱内进程经 /proc/ppid/fd/1 偷 task_id 并抢写伪造结果行(含伪造文件),manager 正确采信真实结果、丢弃伪造行与伪造文件;116 测试全绿(含新增并发 decide 原子性回归)

**本次事故与教训**(2026-10-05):
- **lifespan 赋值被误删**:加安全头中间件时 PUT 双行替换把 `app.router.lifespan_context = lifespan` 一并吃掉——uvicorn 正常启动但 _build 不跑,症状是「数据库未初始化」+ admin_token 空 + mock:true 的假正常状态。教训:PUT N.=M 替换两行以上时必须核对被替换区每一行都被新内容覆盖;FastAPI 0.142 起 include_router 会合并 lifespan_context,赋值必须在 include 之后
- **Docker Desktop 异常**:部署中途 daemon 消失(实际安装路径 D:\Docker\Docker Desktop.exe,非默认 C 盘),容器随 unless-stopped 自动恢复;无锁依赖导致的 fastapi 0.141→0.142 升级放大了排查面(见供应链项)
- **NapCat token 轮换**:BOTHEART_NAPCAT_TOKEN 从弱口令 1234567890 换为 32 位随机;注意 NapCat 会用账号配置(onebot11_<QQ>.json)回写 onebot11.json,账号文件的 token 需手动同步(已做);运行中 WS server 用的是 botheart 启动时写入的新 token,连接无鉴权失败

### 2026-10-05 沙箱集成进 all-in-one 容器(DinD)

**架构变更**:沙箱不再依赖宿主机 Docker daemon——主镜像内置 dockerd 静态二进制(27.5.1)+ 沙箱 rootfs tar,entrypoint 启动内嵌 daemon 并首启 `docker import` 为 `botheart-sandbox:latest`(447MB);compose 删 docker.sock 挂载,改 `privileged: true` + 命名卷 `dockerd-data:/var/lib/docker`。管理器代码零改动(容器内 docker.from_env 直连内层 socket)。

**关键坑(全实测)**:
- **FROM 引用的 ARG 必须在首个 FROM 之前声明**(全局作用域),否则 `base name should not be blank`
- **Docker Desktop NAT 下 apt 管道化假死**:容器内 apt-get update 零输出卡死,必须 `-o Acquire::http::Pipeline-Depth=0`(urllib/curl 均正常,只有 apt 中招)
- **aliyun debian 镜像未收 trixie**(Debian 13):InRelease 200 但 Packages 404,沙箱 rootfs 用默认 deb.debian.org(实测 46s 装完 fonts-noto-cjk)
- **DinD 下 cgroup 域控制器不可用**(根因定位):mem_limit/nano_cpus/pids_limit 让内层 runc 必败("with domain controllers -- invalid state / threaded mode"),且外层委派状态会翻转,CLI 裸跑能成只是没走控制器路径。**解法:弃用 cgroup 限额,改 rlimit 等价物**(data 1G 堆顶 + cpu 90s + nproc 256 + nofile 4096);注意 NPROC 按 uid 计,同池容器共享 nobody 预算。SandboxManager 另加 `_warmup` 后台退避补起,容忍启动窗口期失败
- **OpenBLAS 在 RLIMIT_DATA 下分配失败**:容器可见全部宿主核,按核数配线程缓冲;解法 `OPENBLAS_NUM_THREADS=4`/`OMP_NUM_THREADS=4` 注入容器环境(沙箱不需要 BLAS 并行)
- **docker import 丢元数据**:WORKDIR 用 `--change` 补;rootfs tar 须排除 proc/sys/dev/run/tmp 内容但保留空目录(/tmp 是 runner 的 HOME)

**验证**:内层 daemon 27.5.1 overlay2 就绪、沙箱镜像自动导入、宿主机零沙箱容器残留

### 历史待办

- [x] ~~确认 QQ 消息不回复的具体场景~~（已按三类触发实现并测试）
- [x] `docker compose up -d --build` 应用全部改动（2026-08-18 已完成并验证：最新代码/真实 LLM/local 512 维嵌入/向量写入与召回/前端 10 tab 全部通过；NapCat 待扫码后验证热重连与 QQ 全链路）
- [x] ~~实测「心」回复质感与画像卡效果~~（2026-08-19 真实 LLM `deepseek-v4-flash`：多轮情绪场景稳定符合人设——动作中文全角括号、克制不表演、共情多于分析、能把话题引回对方、跨轮连贯；画像卡经临时库模拟 `qq:private:` 会话固化验证，LLM 把三条独立事实准确聚合成一张画像卡并可注入上下文）
- [ ] 按真实用户反馈调注入层（回复质感 / 画像卡内容可依据实际相处迭代）
- [x] ~~桌面应用 BotHeart.exe 本机打包验证~~（2026-08-29 真机验证通过，见 #62）

### 2026-10-01 NapCat 原生托管（去 Docker 化）

- **新增 `botheart/napcat/` 模块**：`NapCatManager` 进程管理器，支持 native 模式（BotHeart 直接启动 NapCat Shell 进程）和 docker 模式（仅管理配置）
- **核心能力**：
  - 自动下载 NapCat Shell（GitHub Releases，缓存到 `data/napcat_runtime/`）
  - 配置管理（生成 `onebot11.json`，WS/HTTP/WebUI 端口可配）
  - 进程生命周期（启动/停止/状态/健康检查）
  - WebUI 集成（扫码登录 API 调用，二维码前端展示）
  - 好友/群列表查询（通过 WebSocket 调 OneBot API）
- **Web 面板**：QQ 接入页改为自研 UI（不再嵌 NapCat WebUI iframe），加扫码登录卡片（二维码展示+自动轮询登录状态）、好友/群列表加载
- **API**：`/api/napcat/status` `/api/napcat/start` `/api/napcat/stop` `/api/napcat/qrcode` `/api/napcat/login_status` `/api/napcat/friends` `/api/napcat/groups`
- **配置**：新增 `BOTHEART_NAPCAT_WEBUI_URL`、`BOTHEART_NAPCAT_WEBUI_TOKEN` 环境变量
- **依赖**：新增 `aiohttp>=3.9`（调 NapCat WebUI API）
- **测试**：115 全绿

## 2026-10-23 消息链路修复与掉线恢复
- 入站消息全部落库（含群聊未触发、被限流跳过的），`_save_history` 按 `platform_msg_id`（无则内部 id）去重，离线重推/恢复不重复入库
- 掉线恢复：适配器重连（断开 ≥ `recovery_min_gap_s`）后 `fetch_history` 补拉漏收消息；补回筛选——只回本次掉线窗口内、对方收尾的通道，群聊仍需触发，私聊尊重 private_policy，回复走正常限流；参数 `recovery_enabled/recovery_min_gap_s/recovery_settle_s`
- 面板 `/api/messages` 返回归一化 segments，前端气泡渲染图片缩略图与非文本占位；会话页通道点击补错误处理
- 测试 139 passed（新增掉线恢复行为测试）

## 2026-10-23 任务板与 GitHub 提醒
- 新增 `botheart/tasks/`：规范化任务模型（编号 / 标题 / 描述 / 状态 / 优先级 / 认领人 / 来源 / 截止 / 标签 / 完成时间）、SQLite 存储、认领条件更新防抢单、状态机与权限、Markdown 固定格式导入/渲染
- 新增 `tasks` 插件：`/任务` 系列命令、`/认领` `/完成` `/放弃` `/任务板`，以及 `task_create/task_list/task_claim/task_update_status/task_detail` LLM 工具
- 新增 `github_watch` 插件：轮询 GitHub issue/PR，ETag + `repo+number` 去重，首次基线不补发，QQ 通知；`/github` 查看状态、`/github check` 主人立即检查
- Web 面板新增「任务」页：筛选、快速新建、编辑标题/描述/优先级/认领人/截止/标签/链接、改状态、删除、下载任务板/模板、导入 Markdown；`/api/tasks` 全部走 Bearer 鉴权
- 面板轨道按 `TAB_ORDER` 启动时统一排序，修复 HTML 屏序与索引漂移
- 任务板写入 `<data_dir>/tasks/BOARD.md`（临时文件 + `os.replace` 原子替换）
- GitHub 提醒改为发送成功后才写入 `github_seen`；未配置通道或发送失败时下轮重试，避免“标记已提醒但实际没发出去”
- 测试：新增 `tests/test_tasks.py`（存储、权限、导入导出、插件命令、Web API）与 `tests/test_github_watch.py`（基线、去重、304、通知失败重试、错误降级），全量 167 passed

## 2026-10-25 情感化 UI 全站验收（Task 6）
- `scripts/panel_ui_check.py` 新增全站套件 `site`（54 条断言）：178 个 `$("#…")` 选择器与 `index.html` 的 id 同源、13 个 `section.panel` 与 `PAGE_KEYS` 集合一致、`TAB_ORDER` 13 项有序且与加载器同源、13 屏逐页「已就绪 / 无占位符残留 / 无横向溢出 / 焦点在面板视口内 / 无未捕获异常」、7 类旧机制符号 0 残留（`#track`/`springV`/`arrive-r`/`__pulse`/`__storyP`/`STOPS`/`MIDS`）
- 静态与运行时断言都做了负控：注入旧符号、可见 `加载中…`、2000px 宽块、越界焦点后对应断言确实变红
- 全矩阵 8 个单元全绿：1280×840 / 1800×1125 / 960×640 / 900×640 窄屏，浏览器缩放 80%/100%/125%，以及 1280×840、960×640 两个减少动态单元（138 PASS / 0 FAIL / 2 SKIP，SKIP 为按规范不测转场时长）
- 真实桌面壳走查：`desktop/desktop_app.py` 以 pywebview + WebView2（运行时 155.0.4283.62）启动，CDP 附着真实窗口（视口 1266×803 CSS px、DPR 1.5 → OS 缩放 150%、浏览器缩放 100%），13 屏逐页 0 占位符残留 / 0 横向溢出 / 0 页面异常，测试对话收到真实回复气泡，会话页点击通道后读到 1 条真实消息；证据 `.tmp/ui-check/desktop/`
- 验收中修掉两个问题：窄屏（≤900px）堆叠布局把会话空态顶出首屏 → `style.css` 改为收窄双列（150~190px 侧栏），空态回到首屏；「拖拽未过阈值回弹」偶发 → 原测法 70px/72ms 本身已达 0.97px/ms 的甩动阈值，改为 45ms/步的慢速手势并更名「慢速小幅拖拽回弹」
- `node --check` 通过 `navigation.js` / `story.js` / `app.js`；`docs/BOTHEART_UI.md` 回写 v0.2（实测环境、证据分级、未覆盖项、完成判定）
- 未覆盖：OS 缩放 100%/125%、桌面壳内 960×640 与 1800×1125 窗口、屏幕阅读器、真实触屏手势（见 `BOTHEART_UI.md` §6.2）
- 测试：168 passed（面板 UI 检查器与样式改动不涉及后端用例；较基线 167 多的 1 条来自任务板/GitHub 提醒相关用例）

## 2026-10-25 UI 可用性复核：页序、空页滚轮与子栏目
- 修复 12 个章节标题仍使用重排前编号的问题；新增静态契约，13 屏编号必须与 `TAB_ORDER` 的实际顺序一致。
- 空对话/空会话原来在内容完整可见时仍有 29px（900×640 下 66px）隐形滚动区，第一次滚轮只滚这段高度；改为面板内 flex 高度并保留 600px 上界后，外层面板不再滚动，一次滚轮直接到下一页，消息区仍独立滚动。
- 宽屏（≥1100px）默认展开当前组的小栏目名称，窄屏默认折叠；保留齿条命中区、点击、Enter/Space 和 Escape。默认态检查使用新文档，避免受前序测试开合状态污染。
- 修复前回归证据：1266×803 下空页滚轮/编号共 6 FAIL，子栏目默认可见 1 FAIL；修复后 900×640 全套件 146 PASS / 0 FAIL，1800×1125 叙事套件 53 PASS / 0 FAIL，1266×803 可访问性 11 PASS / 0 FAIL。
- 全量后端输出 168 passed（随后仍因既有后台线程未退出被外层 timeout 终止）；`app.js` / `navigation.js` / `story.js` 语法检查通过。

## 2026-10-25 UI 可用性复核：回退位置与侧栏空间
- 向后翻回已有页面时，目标页 `scrollTop` 重置为 0，焦点落在首屏；前进重访仍保留原阅读位置。`UI_CHARTER.md` 回写 v0.8，替代“任何返回都恢复 scrollTop”的旧契约。
- 宽屏展开侧栏改为在面板 `padding-left` 中预留 128px，不再覆盖正文；折叠后归还空间，窄屏仍使用覆盖式折叠抽屉。
- 修复前实测：设置页 `scrollTop=755` 向上翻回后仍为 755；1266×803 下侧栏与正文间距 -74px（重叠）。修复后回退为 0，侧栏与正文间距达标。
- 验证：1266×803 全套件 147 PASS / 0 FAIL；900×640 导航 17 PASS、可访问性 11 PASS / 1 SKIP（宽屏遮挡项按设计跳过）；后端输出 168 passed。

## 2026-10-25 六层世界：真实生长与直白表达
- 新增 `GET /api/story`：只聚合有效记忆、会话、人物、用户活跃日期、画像偏好和有效修正，不计算亲密度；活跃日期只统计 `role=user` 的未归档消息。
- `story.js` 按真实事实形成机器/人/成长/陪伴/爱/心六层：人物与地平线、年轮、日期刻度、双向数据流、稳定核心和天空色温逐层叠加；四个功能组只调整观察重点，不推进层级。
- 顶部状态条固定显示“层级 + 事实原因”，不靠隐喻猜；`UI_CHARTER.md` 回写 v0.9。说明条最初遮住底部卡片，已移出内容视口并加入结构断言。
- 回归：六层说明和相邻画面差异修复前失败，修复后全部通过；1266×803 全套件 149 PASS，叙事 55 PASS，说明条位置修复后 site 56 PASS；`tests/test_story_api.py` 验证空库与真实聚合边界，后端全量输出 169 passed。
- 六层实际截图已逐层目视检查；人物局部仍被内容列遮挡，真实长期使用的自然演变保留为后续观察项。

## 2026-10-25 六层可见性复核：完整人物与导览
- 用户实测仍看不出六层且人物只有脚；定位为 `426×1106.8` 竖图按 cover 绘制：实测 `Y=-847.9`、源高 `1341.9`、画布高 `494`，同时人物被内容卡片覆盖。
- 改为 contain 完整轮廓，宽屏四个核心页面给人物预留独立空间；新增行为探针，人物 `dx/dy/dw/dh` 必须全部落在画布内。
- 顶部新增六层导览（机器/人/成长/陪伴/爱/心）与当前层高亮，不再只显示一个层名让用户反推过程。
- 验证：叙事 56 PASS / 0 FAIL；1266×803 全套件 151 PASS / 0 FAIL；实际截图确认人物从头到脚完整可见。

## 2026-10-25 六层场景重构：私设预留位
- 用户确认先预留人物位置、以后放私设；删除复用的 `human-figure.svg` 及全部加载/裁切/绘制代码，不再显示现成人物。
- 新增 `#characterSlot`：人层出现后，宽屏四个核心页面右侧保留完整空白私设位，未放置任何图片或 SVG；窄屏不占空间。
- 六层改为独立背景构图：人层入口、成长斜向轨迹、陪伴横向日层、爱冷暖双向区域、心金色稳定框架；差异验收阈值从 2% 提高到 8%。
- 验证：叙事 56 PASS、site 57 PASS、1266×803 全套件 152 PASS / 0 FAIL；逐层截图确认场景差异和空白私设位。

## 2026-10-25 日志滚动与四个栏目场景
- 日志页实测外层多 70px 空白滚动；改为面板内 flex 高度，外层不滚动，长日志只在内部阅读区滚动。
- 滚轮新增嵌套滚动边界：内部未到底时先读日志，内部到底后才切下一页；短日志一次滚轮直接翻页。
- 四个大栏目新增独立构图与交叉淡化：状态遥测网格、会话双空间回应路径、记忆年轮沉积、配置参数框架；同一层级下四组六对画面差异均 ≥8%。
- 验证：导航 21 PASS、叙事 57 PASS、1266×803 全套件 157 PASS / 0 FAIL；四栏目实际画面已逐项目视检查。

## 2026-10-25 侧栏开合顺滑修复
- 卡顿主要来自开合时正文在 32px/160px padding 间跳变，叠加 420ms 回弹动画；不是长任务掉帧。
- 宽屏改为始终预留侧栏空间，正文开合期间不重排；动画改为 200ms 无越界 easing，并避免重复写入开合状态。
- 修复前实测正文宽度 824↔952、侧栏最大越界 5.14px；修复后位置/宽度稳定、无越界。可访问性 14 PASS，1266×803 全套件 159 PASS / 0 FAIL。

## 2026-10-25 侧栏手势契约：点击关闭、右滑打开
- 移除 hover 展开和指针点击双向切换：打开时点击关闭，关闭时点击不打开，向右拖 32px 以上才打开。
- 用 pointer capture 跟踪把手滑动并抑制滑动后的合成 click，避免打开后立刻关回；Enter/Space 保留键盘等价路径，Escape 关闭并归还焦点。
- 验证：闭合点击与右滑修复前均失败，修复后可访问性 16 PASS，1266×803 全套件 161 PASS / 0 FAIL。

## 2026-10-25 侧栏手势修正：悬停展开、仅点击关闭
- 用户确认目标为鼠标移入自动展开，关闭只由点击（或 Escape）触发；撤销右滑打开路径。
- 点击关闭后抑制悬停直到指针进入其他区域，避免指针仍停在把手上时立刻重新展开；离开后再次移入可正常展开。
- 验证：可访问性 16 PASS / 0 FAIL，1266×803 全套件 161 PASS / 0 FAIL。

## 2026-10-25 跨组电影镜头衔接
- 用户确认转场走电影镜头感；跨大栏目从 700ms 宽度互补升级为 850ms 镜头交接：新旧前景层错位滑行、背景画布缩放/横移/微旋、四栏目构图交叉淡化，并短暂出现遮幅与斜向光缝。
- 同组子页维持 240ms 轻揭示，不播放镜头层；减少动态直接交换且镜头帧为 0。
- 新增几何契约：跨组必须存在镜头进度与前景错位、结束必须清理；同组不得出现镜头层。宽度守恒误差仍 ≤2px，内层宽度波动 ≤1px。
- 验证：1266×803 全套件 163 PASS / 0 FAIL；减少动态 geometry 9 PASS / 4 SKIP / 0 FAIL；900×640 与 1800×1125 geometry 均 12 PASS / 0 FAIL；中帧目视确认新旧页错位、斜向光缝与背景变化明显。

## 2026-10-25 连续世界轴背景
- 用户确认采用连续世界轴：状态、会话、记忆、配置各占一格，跨组时摄影机沿轴移动，而不是只用局部视差或持续漂移。
- 背景拆成三层：远景长线（0.25 倍速）、中景连续轨迹与站点（0.58 倍速）、近景栏目构图（1.0 倍速）；`BHStory.getState().camera` 公开摄影机位置、进度与三层位移。
- 修复初次实现中动画循环未启动导致摄影机瞬移的问题；现在状态→配置会单调经过中间位置，终点稳定。
- 验证：叙事 59 PASS / 0 FAIL（含世界轴与多层视差契约），1266×803 全套件 165 PASS / 0 FAIL。

## 2026-10-26 四段世界长卷与猫娘背景
- 背景从“四个抽象栏目构图”改为一条四段世界长卷：状态＝机器、会话＝电脑/服务器里的数据诞生、记忆＝陪伴成长、配置＝成为人；跨组时摄影机沿世界轴横移（远/中/近景 0.25/0.58/1.0 倍速），同组子页不移动摄影机。
- 唯一的完整人物改为现代猫娘（薄荷短发、黑连帽衫、猫耳、尾巴），参考 Kanna-Nakajima《[Original] Techno Cat Girl》（CC BY 4.0），运行时用 Canvas 2D 即时路径描摹，不加载图片或模型；署名见 `docs/ASSETS.md`。旧的第二个中性全身人与 `#characterSlot` 私设预留位已删除。
- “我”只剩从画面右缘伸进来的一只手，掌心与四指停在她右袖之外；只在 03/04 的陪伴事实（人事实 + 至少 2 个本地日期）成立后出现。空库既不画猫娘也不画手，02 只剩尚未成形的数据点云；核心只在 04 且 level=6 时落入她胸中。
- 服务器移到右侧视觉带：01 全尺寸展示，02 缩到 0.68 并降暗让到猫娘左侧，03/04 机身仍在、只是更暗（0.45 / 0.3）并退为一条连到她脚下的来源细线。≥1100px 时 13 屏统一让出 240px 视觉带；<1100px 时省略猫娘、手与边缘动作（历史条目：人物已于 2026-10-26 全部撤下，窄屏现改为顶部缩略轨道），正文不压缩。
- 跨组转场从 850ms 改为 1200ms，并换成时间沉淀四阶段：`accelerate` 0–15%、`elapse` 15–75%、`settle` 75–100%、结束 `idle`。刻痕只有长短、不写年份/日期/计数；扩张弧只画地面椭圆弧（同心圆年轮仍归真实记忆）；光尘落点固定；沉积横纹只在 settle 期存在。idle 一笔不画，终态干净、同一进度重复绘制同画面，画布近景不做叠影、人物没有残影。删除的是旧“两个自己短暂共存并完成交接”的语义；镜头层本身仍在——前景 ±96px 错位与透明度交接（`--shot-x`/`--shot-o`）、`.shot-veil` 遮幅与斜向光缝、`bh:shot` 驱动的 1.085→1 缩放与 44px 横移都保留。
- 新增 13 页边缘短动作：每页 800ms 一次，只由页键切换触发，落在视觉带右上留白（1px 线、alpha ≤0.24、运动光点 ≤3），结束停在各自终态形状并允许常驻；不改变同组主体与 `world.x`，窄屏或头顶留白不足时整体省略。形状有程序化断言：13 页终态两两形状差异 ≥0.30、起始帧≈0、重复绘制一致、「13 页真实切页边缘落墨可区分」、「边缘带与人物头顶净距 ≥8px」、「窄屏省略边缘动作」。
- 减少动态直接落到终帧：摄影机就位、边缘动作取终态、时间层不播放、画布停止逐帧重绘。
- 画布宽、高都比视口大 48px（左右/上下各外扩 24px），右缘净距换算回视口判定：猫娘自身 ≥16px、手掌离画布右缘 ≥24px、手与她右袖的断言门限 ≥12px；名义 `HAND_GAP` 18px，1266×803 / 1440×900 / 1800×1125 实测均为 15px。
- 已知限制：手按屏幕像素定尺寸、她按画布高度缩放，净距策略只在视口高 ≤≈1134 CSS px 时成立；上述三个采样视口都低于这条边界（1800×1125 已贴近），更高视口下掌心会压向袖口或头发，不宣称全尺寸完美。
- 文档回写：`docs/BOTHEART_UI.md` 新增 §3.4 实现契约并清理 850ms/私设预留位/第二全身人等旧描述，§5.3/§6.1 改到 2026-10-26 口径（镜头层保留、只删“两个自己”的语义），§6.2 换成“视口高 >≈1134 CSS px 的净距未覆盖”与“边缘动作缺的是美术评价”；`docs/UI_CHARTER.md` 补跨组时长区间的项目例外、§7.1 转场临时层/终态标记分档预算、§7.2 减少动态与终态、§8/§10 的视口与已知限制条目。
- 最终验收：1266×803 全站 189 PASS / 0 FAIL / 1 SKIP；减少动态 narrative 83 PASS / 0 FAIL / 1 SKIP、geometry 9 PASS / 0 FAIL / 4 SKIP；900×640 与 1800×1125 geometry 均 12 PASS。整体代码审查与最终修复复审通过。
- 真实效果：1266/1800 四段与跨组中帧、900 无人物局部均已截图检查；`BotHeart.exe` 已启动并用 `PrintWindow` 验证真实桌面页面。机器未就绪活动数据已停止，胸中核心外环保持固定，不再随时间脉动。

## 2026-10-26 撤下全部人物：抽象世界叙事（最终方案）
- 用户最终决定不要任何人物：不再描图、不再贴图。删除 `botheart/web/static/kaltsit-paths.js`、`scripts/trace_kaltsit.py`、`tests/test_trace_kaltsit.py`、`docs/ASSETS.md`；`index.html` 移除该脚本；`story-art.js` 不再保留 `BHKaltsitPaths`/`Path2D` 人物/手/连接人物绘制与旧常量（`catX`/`catH`/`chest`/`figure`）。
- 02“人/回应出现”改为非人形：alpha 0.14 的柔和数据空间 + 两圈 300° 回应弧（0.075H/0.105H、相位差 1.15、alpha 0.52/0.4）+ 中心点；无人事实时只剩 9 个未成形点云。
- 03 陪伴改为两个抽象节点 + 一条上拱弧（视觉带中心 ±0.11H、y=0.60H、控制点抬高 0.10H），不锚在任何身体上，只在 `activeDays≥2` 后出现，04 不画。
- 04 的心改为视觉带中央的稳定核心（`y=0.52H`，halo 0.05H / 环 0.03H / 点 0.011H），不再需要“胸中”定位，只在 level=6 出现；服务器剪影、四段世界与 13 页边缘动作全部保留。
- 新增 `tests/test_world_art.py` 静态契约：人物文件不存在、静态源无人物符号、脚本顺序 navigation → story-art → story → app、`METRICS` 只含 `band/response/link/core/server` 等。`panel_ui_check.py` narrative 增加“运行时无人物资源与路径”“02/03/04 非人形抽象构图可区分”，边缘带净距改用 `METRICS.response.y0`，ghost 负控随人物方案一并删除。
- 文档：`docs/BOTHEART_UI.md` 升到 v0.5 并改写人物段落（无人物、回应/连接/核心；当时的窄屏省略口径已被 2026-10-26「红蓝轨道适配大小界面」的缩略轨道取代）；`docs/ASSETS.md` 已删除，不再有任何人物资产。

## 2026-10-26 红蓝光点轨道：陪伴与心
- 画面仍然没有任何人物；02/03/04 的人物替代符号升级为红蓝光点轨道：蓝光＝她/机器/数据，红暖光＝用户/真实回应。颜色就是角色，形状只剩光点、细线与金核。
- 02 建立轨道：机器缩到 0.45 让出视觉带；人事实成立后出现一圈 alpha 0.34 的淡蓝弧、主蓝点（`r=0.012H`、alpha 0.9）与弱暖点（`r≈0.0074H`、alpha 0.55），蓝点的半径 ≥1.3×、墨量 ≥+0.15 于暖点；空库仍只剩 9 个未成形点云。
- 03 慢速环绕：红蓝两点共用视觉带中心的椭圆（半轴 0.075H / 0.042H），相位相差 π，周期 `ORBIT_PERIOD=15000ms`，位置只由 `frame.now` 决定、`dt≤0` 冻结在相位 0；陪伴事实成立后才画一条 1.2px 蓝→暖渐变细线，整圈轨道只是一条 alpha 0.12 的极淡椭圆。光晕只有点的约 2.8 倍，克制、不像 loading。
- 04 收束：红蓝汇成视觉带中央 `y=0.52H` 的一枚金核（`rgb(255,215,135)`，halo 0.05H / 环 0.03H / 点 0.011H），固定 alpha、不脉动、不旋转；04 不画轨道。（2026-10-27 修订：金核改为**叠加**标记——13 屏红蓝两点在 level 6 仍继续绘制、继续运动，04 也不例外；见下文 `## 2026-10-27 所有背景始终保留红蓝光点`。）
- 契约未动：服务器、四段世界长卷、1200ms 时间沉淀层、13 页边缘短动作与宽屏 1100px 断点全部保留；窄屏当时仍整层省略回应/连接/核心（历史旧方案，已由 2026-10-26「红蓝轨道适配大小界面」的顶部缩略轨道取代，见下文）。
- `tests/test_world_art.py` 先 RED 后 GREEN：用 node 画布替身运行生产 `drawWorld`，断言 02 蓝主暖弱、03 两点真实移动且 12–18s 周期回到原点、连接线只在陪伴事实后出现、04 不同时刻核心逐笔一致且为单枚金核、减少动态静帧一致；静态图片扫描扩展到全部位图后缀并按小写比较。
- 文档：`docs/BOTHEART_UI.md` 的层级表与 02/03/04 契约改到红蓝轨道口径。

## 2026-10-26 红蓝轨道适配大小界面
- 轨道不再只按画布高度缩放：`viewScaleOf(rt)` 以 1266×803 设计稿为 1，宽、高各占一半权重，clamp 到 0.62–1.55；视口 ≥1400 再乘 1.12。半轴 `clamp(60×s, 34, 118)`、光点 `clamp(9.6×s, 3.2, 15)`、光晕为点的 2.8 倍、连接线宽 `clamp(1.2×s, 1.2, 2)`，所以 900 / 1266 / 1800 的轨道半径、光点、光晕和线宽都逐级变大，且任何视口都不会画出画布。
- 02 的回应弧与主蓝/弱暖点、04 的金核（halo/环/点）乘同一档 `boost=clamp(0.55+0.45×s, 0.9, 1.3×)`，大界面里同样明显变大；金核仍固定 alpha、不旋转不脉动。
- 窄屏（<1100px）不再整层省略：改为顶部右侧留白的同构缩略轨道（半轴 24–34.5px＝`30px × clamp(W/900, 0.8, 1.15)`、双点 3.2/3.36px、光晕 7px、1px 细线），中线 y=148 画布像素，落在新闻条底（y=130）与首屏正文顶（y=166）之间，右缘对齐世界虚线框，不覆盖 news/正文/pager，也没有横向溢出。窄屏仍不画数据空间、汇聚弧、地面线与地面暖光。
- 周期 `ORBIT_PERIOD=15000ms`、阶段与真实事实语义不变；`dt=0`（减少动态）在缩略轨道上同样冻结在相位 0。
- `tests/test_world_art.py` 先 RED 后 GREEN：harness 的 METRICS 增加 `mini` 与 link 的 `ax/ay/width`、response 的 `dot/halo`、core 的 `glow`；新增 900/1266/1800 三档半径与光点尺寸递增、900 缩略轨道可见且在动、边界不压新闻条/正文、极窄与超宽视口上下限、缩略 02/04 构图、文档口径共 6 条测试。
- `panel_ui_check.py` 的窄屏 narrative 检查由「窄屏不绘制抽象构图」改为「窄屏保留缩略轨道」：断言缩略盒落在顶部右侧安全留白、有事实时有墨迹且蓝暖双点都在（新增 `cool` 像素桶）、无事实时不落墨、左侧条带干净；断点边界检查改为断言 1076 视口仍走缩略构图。
- 文档：`docs/BOTHEART_UI.md` 的视觉带/缩略轨道与 02/03/04 契约改到响应式口径，删除「<1100px 全部省略」表述；`docs/PROGRESS.md` 追加本条。
- 指标盒同步：`responseGeom` 的 `x0/y0/x1/y1` 不再用与 boost 无关的 `RESP_BOX`，而是由真实落笔几何求包络——boost 后的外弧半径、主蓝点/弱暖点各自的偏移与光晕（暖点光晕 ×0.72）；窄屏缩略回应也把两点坐标与光晕收进 geom。1800 时外弧半径 113.1px，旧盒半宽只有 111.4px（漏采 1.7px），现在盒贴着墨迹。探针、断点断言与 `panel_ui_check.py` 仍只读这一处单一来源。

## 2026-10-27 全屏红蓝光点差异化运动
- 红蓝两点从“03 才互绕”升级为**全部 13 屏的背景主体**：`drawWorld` 在槽位之后、时间层之前画一层 `drawPagePoints`，按 `state.page` 选 `PAGE_MOTION[key]`；13 屏就是 status / chat / history / tasks / logs / memories / persons / persona / settings / qq / qqadmin / plugins / approvals。旧 `orbitGeom` / `drawCompanionLink` 被 `pageGeom` / `drawPagePoints` 取代，02 槽位自己那对点与 04 金核不动。
- 13 条运动各自独立（`kind` 名互不相同、按 24 相位的落点集合判重，换相位冒充不了）：`pulse`（status 对扫）、`pingpong`（chat 交换位置）、`dock`（history 行进后停靠）、`waypoints`（tasks 四个离散航点）、`flow`（logs 纵向短流折回）、`orbit`（memories 互绕）、`approach`（persons 靠近-保持-退开-再靠近）、`lock`（persona 三段步进后锁定）、`detent`（settings 五个档位、两点各占相邻一档）、`handshake`（qq 斜向靠近再退回）、`sync`（qqadmin 双通道同相平移）、`plug`（plugins 暖点接入插槽后释放、插槽让开再复位）、`gate`（approvals 门形上下对称开合，不表示真实审批状态）。大栏目四种动作类型：遥测脉冲 / 双向交流 / 关系运动 / 配置定位。
- 事实门禁：`machineReady` 未就绪、或无人事实且会话数为 0 → 一个点都不画；只有人事实 → 两点各自站着；`activeDays≥2`（陪伴）→ 才补 alpha 0.12 的椭圆与蓝→暖渐变细线；level≥6 → 04 那一槽在视觉带中央额外叠一枚金核，页面层照旧绘制、照旧运动（金核是叠加，不是替代；900 缩略盒里也是如此）。没有事实就没有笔画。
- 几何包络沿用旧轨道（宽屏锚点 `(cx, 0.60H)`、半轴 `clamp(60×s,34,118)` 与其 0.56 倍、光点 `clamp(9.6×s,3.2,15)`、光晕 2.8×、线宽 `clamp(1.2×s,1.2,2)`），三档尺寸与夹取断言原样成立；归一点落在 `[-1,1]²`，不会画出画布。
- 900×640 每页都保留缩略运动：窄屏页面层落在顶部右侧缩略盒（半轴 24–34.5px、双点 3.2px、光晕 7px），02 缩略回应只留外弧、不再另画一对点，所以 900 下永远只有一对红蓝点、且按页键各有不同路径；不覆盖 news/正文/pager。
- 减少动态：页面层停在该页自己的固定构型（`still` 相位），同页逐笔一致、页与页的静帧也两两不同（13 份静态构图），04 金核照旧稳定不旋转。
- `tests/test_world_art.py` 先 RED 后 GREEN：harness 透传 `page` 并暴露 `metrics.page` / `pageKind` / `pageKey` / `pages`；新增 13 屏双点齐全、13 条路径两两不同（相位无关的 Hausdorff 判重）、kind 唯一且分组互斥、事实门禁、减少动态每页静帧互异、三档视口每页真实位移、每组动作类型、13 类结构不变量、文档口径共 11 条测试；旧的 03 轨道 6 条改到页面层口径（连线只随陪伴事实出现）。
- 文档：`docs/BOTHEART_UI.md` 新增「13 屏页面光点层」小节（13 条运动 + 四组动作类型 + 事实门禁 + 缩略口径），旧「03 才画轨道」表述与层级表同步改写。
- 修正（同日）：`drawPagePoints` 原先在 `rt.heart` 时整层 `return`，导致 level 6 每屏只剩金核；现改为**金核额外叠加、红蓝两点始终绘制**（`machineReady` / `human` 两条真实门禁不变）。`tests/test_world_art.py` 先 RED 后 GREEN 补 3 条：level 6 下 13 屏双点齐全且各自沿原路径运动、900 缩略盒里双向点运动且金核仍在 04 中心、金核只属于 04；金核稳定判据从整块核心矩形收窄到核心中心（页面层现在就在同一带里动，矩形会误含它们的墨迹）。

## 2026-10-27 切页光点连续交接
- 根因：`state.page` 在切页时立即替换，`pageGeom` 下一帧直接采用新路径绝对坐标；1200ms 只驱动世界摄影机，光点自身没有过渡状态，所以页面前景渐进、光点却瞬时跳变。
- 修复：`story.js` 新增 800ms `pageTransition`，记录旧页、目标页与进度；同组切页也会启动动画循环。`story-art.js` 在旧页当前路径和目标页当前路径之间做 smoothstep 插值，0% 仍在旧坐标、100% 才接轨新路径；13 条页面路径、事实门禁与金核叠加规则不变。减少动态直接显示目标页静帧。
- 先 RED：固定相位单元测试要求 0% 旧坐标、50% 新旧中点、100% 新坐标，旧实现首帧直接等于新坐标；真实浏览器验收旧实现首帧离旧位置 24.19px（阈值 15.73px）。修复后 `tests/test_world_art.py` 36 passed，1266×803 narrative 84 PASS / 0 FAIL / 1 SKIP，1800×1125 geometry 12 PASS。
- 真实页面冒烟：1266 首帧偏差 0.12px、260ms 已平滑移动 21.22px；900 首帧偏差 0.44px、260ms 移动 6.07px；快速连续切页抽查二次偏差 0.94px。切页中间帧已截图目视，光点不遮挡正文。
- 全量 `pytest -q` 输出 205 passed（34.18s），外层 `timeout 100` 仍因进程未退出以 124 结束。900 narrative 两轮均为 68 PASS / 1 FAIL / 9 SKIP；唯一失败是既有时间层 accelerate 整幅像素旁证 0.0286/0.0282 < 0.03。该探针不改页键，`pageTransition` 不激活，与本次交接代码无关；未改其阈值，保留失败证据。

## 2026-10-27 顶部只保留整体好坏状态
- 按用户要求撤下顶部日志轮播、六层导览和事实计数，只保留居中的 `状态：好 / 状态：不好`；初次读取使用短暂的 `状态：读取中`。运行状态页仍保留每个服务的详细异常与读取失败原因。
- 状态复用 `loadStatus` 的四张服务卡汇总：全部正常才显示“好”，任一异常或 `/api/status` 读取失败显示“不好”。`refreshNews`、字符扰动、6s 轮播、`/api/logs` 顶部请求及 `storyNote/storyStage/storyPath/storyReason` DOM、样式和更新逻辑全部删除；六层仍由真实事实驱动背景，不再占用顶部文字区。
- 新验收先在旧实现失败，再验证初始读取中、全好为好、读取失败为不好、条内只有 1 个节点、六层节点为 0、顶部日志请求为 0。真实页面分别显示 `状态：不好`（1/4 服务正常）与 `状态：好`（全部正常），截图已目视检查。
- 验证：1266×803 narrative 84 PASS / 0 FAIL / 1 SKIP；1266×803 与 900×640 site 均 57 PASS / 0 FAIL；`tests/test_world_art.py` 36 passed；全量 pytest 输出 205 passed（38.69s，外层 timeout 100 仍因进程未退出以 124 结束）。旧的“story.js 必须有六层可见理由文案”测试按新需求删除，构图审计命名检查保留。

## 2026-10-27 顶部七项真实运行指标
- 用户进一步明确：顶部不是单一“好/不好”，而是基本功能正常/错误、插件开启数、Token 用量、最近报错、模型成功率、沙盒成功率、沙盒调用次数；余额改显本地 Token 用量，成功率同时保留模型和沙盒两种口径。
- 基本功能复用运行页四项服务汇总；插件只计 `enabled=true`；最近报错只计最近 200 行日志中的 ERROR；Token 为所有模型累计 prompt+completion，不冒充账户余额。无调用记录时两种成功率都显示 —。
- `LLMClient` 为每个模型累计 `calls`（成功）与 `errors`（失败），旧 `llm_usage` 恢复时 errors 默认为 0；`SandboxManager` 记录每次执行尝试的 `calls/errors`（重试各算一次），统计随 `sandbox_usage` 持久化恢复。`/api/status` 通过注入的 sandbox 返回真实统计。
- 模型成功率 = calls/(calls+errors)；沙盒成功率 = (calls-errors)/calls。浏览器验收曾把 8 次/2 失败误算为 80%，修正后为 75%。辅助指标独立刷新，单项读取失败显示 —；插件切换后同步刷新开启数。
- 验证：后端定向统计 4 passed；固定夹具验证 2 插件、Token 1.5k、2 报错、模型 90%、沙盒 75%、沙盒 8 次；1266×803 narrative 84 PASS / 0 FAIL / 1 SKIP；1266×803 与 900×640 site 均 57 PASS / 0 FAIL；全量 pytest 输出 209 passed（30.30s，外层 timeout 100 仍以 124 结束）。真实预览显示 13 插件、Token 0、最近报错 3、无调用时成功率 —，截图已目视检查。

## 2026-10-27 通用 UI 设计总纲 v1.0
- `docs/UI_CHARTER.md` 从 v0.9 升至 v1.0：核心维度由功能/秩序/连续/关系扩为功能/秩序/连续/关系/证据，基本原则由 8 条扩为 9 条，新增“迁移必须包含退役与回写”。
- 新增真实统计语义：指标必须声明口径、分母、时间窗口、单位和零样本行为；成功数/失败数/总尝试数不得混用，本地统计不得冒充远程账户数据，未知不得显示为 0 或 100%。
- 修订信息精简与隐喻条款：精简不等于吞掉诊断粒度；承担信息任务的隐喻必须有可理解说明，纯背景隐喻不得抢占运行状态区，不要求所有位置常驻解释文字。
- 补强连续状态、共享元素、快速连续操作、稳定终态、嵌套滚动、回退/重访、悬停关闭、正文重排和减少动态规则；明确稳定、安静、不打扰也是情感设计。
- 验收升级为行为/几何/数据/视觉四类证据，要求生产状态与生产几何、负控、反向路径和失败路径；禁止用任意像素阈值替代用户可见行为，要求旧测试与冲突条款随新证据退役。
- 同步清理总纲中的 BotHeart 专属时长、光尘和示例，项目实现继续只留在 `BOTHEART_UI.md`；统一向后翻回顶部、前进重访保留位置的滚动契约。已检查无 BotHeart/13 屏/六层/红蓝光点等项目专属残留，`git diff --check` 通过。

## 2026-10-29 人格面板查看与纠正成长
- 成长管理接口接入既有 Bearer 鉴权：`GET /api/growth`（status/person_id/cursor/limit，默认20、上限100，`(created_at,id)` 稳定游标，只给证据条数）、`GET /api/growth/{id}`（状态/scope/revision/条件/退役理由/证据原文与变更事件）、`POST /api/growth/{id}/correct`（expected_revision/reason/replacement；409 冲突、404 不存在、422 空理由）。列表与详情只读，不推进 revision 或追加事件；证据原文只在已鉴权详情出现，不进对话/提示词。
- WebDeps 新增 `growth`，main 装配 `ctx.growth`；服务层新增 `list_items`/`detail`/`evidence_counts`，沿用 select/correct 的既有语义（纠正立即退役，替代认识只落为无证据候选）。
- 人设页新增“成长记录”卡片：根基（只读）/初始气质/经历形成的认识三层；条目标注候选/生效/已退役，显示来源时间、适用范围、条件、退役理由、revision、支持与反例条数；展开证据与变更事件；非退役条目可填理由纠正（409/404 自动刷新并提示）。历史群级条目（person_id 空）标“历史群级 · 不生效”，不显示纠正按钮；页面无任何改根基入口。
- 新增 tests/test_growth_api.py 8 项（未认证读写 401 且不泄露证据、游标分页无遗漏重复、过滤/上限/非法参数、列表不含证据原文、详情含证据与事件、纠正后立即不再注入、旧 revision 409 不覆盖、失效证据保留审计），pytest 8 passed in 1.94s 正常退出；回归 test_growth/test_experience/test_persona/test_pipeline 133 passed in 29.56s。
- node --check app.js 通过；panel_ui_check `--suite all --viewport 1266x803 --fresh-data` 211 PASS / 0 FAIL / 1 SKIP（该 skip 非本任务新增）。真实临时数据服务实机验证：候选/生效/退役与历史群级标注、展开证据、填写理由纠正生效条目（revision 4→5、出现“用户纠正：”与替代候选）、刷新后状态保持、纠正后 `select_context` 返回空串；420×860 减少动态窄屏无横向溢出。截图存 `.tmp/growth-ui/`。

## 2026-12-10 抖音续火花恢复、AnyRouter 自动签到与隐私安全加固
- **抖音登录恢复与多目标受控续火花**：新增 `douyin_recovery*`、`douyin_streak.py` 与内置插件 `douyin_watch.py`。支持回环 CDP 直连及 `omp-browser-relay` 目标附加，严格校验本人身份（`owner_sec_uid` / `c2c_meta.userId` / 多会话 UID 交集），以服务端 `a:consecutive_chat_data` 区间作为唯一续火花真相源（`state=1` 已续、`state=2` 待续、`state=3` 已断不跨日补发）；支持白名单多目标、最早生效日期门禁（`not_before_date`）、`elementFromPoint` 遮挡检测、空草稿校验及发送前跨进程 `fcntl.flock` + 原子写盘（`mkstemp` + `fsync` + `os.replace`）防重。
- **AnyRouter 自动签到与远程重登**：新增 `anyrouter_checkin.py`、`anyrouter_relay.py` 与内置插件 `anyrouter_checkin.py`。支持持久化 Chrome CDP / Firefox BiDi / HTTP Cookie 续期三种模式，通过 `/api/user/auth/refresh`、`/api/user/self` 与 `/api/user/checkin` 完成当日签到，状态持久化单调防覆盖（同日失败/异常不覆盖已签到状态）；登录失效时支持通过手机 Companion 直传账号密码远程重登，内置防爆破冷却（连续 3 次失败冷却 60 秒）与已登录防覆盖；遇人机/WAF 校验一律显式返回 `challenge_required` 并通过 QQ 私聊提醒人工处理，绝不绕过。
- **隐私隐藏桌面与最小权限模板**：新增 `deploy/fedora/` 整套 systemd 模板，包含零 TCP 端口的隐藏虚拟桌面（`Xvnc :99 -nolisten tcp -rfbport -1`，`0600` Unix socket）、双独立持久化 Chrome Profile 与 `ProtectSystem=strict` / `ProtectHome=tmpfs` / `PrivateTmp=yes` / `NoNewPrivileges=yes` / `UMask=0077` 沙箱加固。
- **Android Companion 接入**：新增 `CompanionDouyinRecovery.kt`、`CompanionAnyRouterRecovery.kt` 及 `/companion/v1/douyin/recovery*`、`/companion/v1/anyrouter/recovery*` 接口（强制拥有者设备鉴权、响应 `no-store`、防截屏 `SecureOn` 弹窗）。
- **验证与脱敏**：`pytest` 相关 94 项全部通过，`node --test` 9 项通过，Android 客户端 `compileDebugKotlin` + `compileDebugJavaWithJavac` 编译通过；全仓敏感信息复核通过，清理历史 mockup 与文档中残留的真实内网 IP 与 QQ 示例号。
