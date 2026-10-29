# BotHeart 开发契约（CONTRACTS）

本文档定义所有模块之间的接口契约。并行开发时各模块必须严格遵循，集成时才不会断裂。
**只允许 import `botheart.schemas`、`botheart.config`、`botheart.logging`、`botheart.core`、`botheart.adapters.base` 中已存在的符号**，不得交叉 import 其他正在开发的模块（除非本契约明确允许）。

## 0. 通用约定
- 全部异步（asyncio），禁止线程、阻塞调用（沙箱 exec 除外，用 `asyncio.to_thread`）。
- 日志：`from botheart.logging import get_logger; log = get_logger(__name)`；聊天记录用 `setup_chat_log(data_dir)`（写 `data/logs/chat.log`，仅文件）。
- 配置：`from botheart.config import settings`（pydantic-settings，env 前缀 `BOTHEART_`）。
- 路径：所有运行时数据在 `settings.data_dir`（默认 `data/`）。
- 写完用 `python -m py_compile <file>` 自查语法（无需安装依赖，不触发 import）。
- 不要创建 venv、不要 pip install、不要运行需要依赖的代码。
- 中文注释、中文用户可见文案。代码标识符用英文。

## 1. 已存在的核心 API（已实现，直接使用）

### schemas（`botheart.schemas`）
- `Platform`（QQ/DISCORD/TELEGRAM/CONSOLE 枚举，值为 "qq"/"discord"/"telegram"/"console"）
- `ChannelType`（PRIVATE/GROUP）
- `SegmentType`（TEXT/IMAGE/FACE/AT/REPLY/VOICE/VIDEO/RECORD/FILE）
- `Segment(type: SegmentType, data: dict[str,str])`
- `ChatChannel(platform, channel_type, channel_id)`，方法 `key() -> str`
- `ChatMessage(id, platform, channel: ChatChannel, sender_id, sender_name, segments: list[Segment], raw_text, msg_id, timestamp, is_self, trigger="message")`；`trigger`：`"message"` 普通消息 / `"poke"` 戳一戳。
- `OutgoingMessage(channel, segments, group_msg_id)`
- `PlatformProfile(platform, bot_id, bot_name, connected)`
- 工具函数：`text_segment(text)`、`extract_text(segments)`
- `PersonaCard`、`EmotionState`（见 `botheart.schemas.persona`）
  - `PersonaCard.principles: list[str]`：人格根基（不变层，五段文本）。系统永不自动改写，
    只在新建默认卡时写入；旧卡缺该字段时读取为空，不擅自补默认文本。面板也不能改它。
- `MemoryEntry(id, person_id, kind, content, importance, tags, created_at, last_access_at, access_count, source_channel, embedding)`；`MemoryKind`（CORE/EPISODIC/SEMANTIC）；`MemoryRecall(query, person_id, kinds, limit, min_importance)`
- `Person(id, name, note, bindings: list[PlatformBinding], created_at, last_active_at)`；`PlatformBinding(platform, external_id, name, is_owner)`

### config（`botheart.config.settings`）
关键字段：`data_dir`、`web_port`、`admin_token`、`owner_binding`、`llm_base_url`、`llm_api_key`、`llm_chat_model`、`llm_think_model`、`llm_embed_model`、`llm_temperature`、`llm_mock`、`napcat_ws_url`、`napcat_token`、`qdrant_url`、`qdrant_collection`、`sandbox_enabled`、`sandbox_image`、`sandbox_pool_size`、`sandbox_timeout`、`initiator_enabled`、`initiator_interval_min`、`initiator_max_per_day`、`initiator_wake_hour`、`initiator_sleep_hour`、`reply_max_len`、`reply_split_len`、`reply_min_interval_s`、`history_turns`、`memory_recall_k`、`memory_consolidate_interval_min`、`growth_enabled`（人格成长运行时开关，默认 `True`，环境变量 `BOTHEART_GROWTH_ENABLED`）、`persona_path`（property，返回人设文件路径）

### core.bus（`botheart.core.bus`）
- `EventBus.subscribe(event, handler)` / `unsubscribe` / `await emit(event, payload)`
- 事件常量：`EVENT_MESSAGE_RECEIVED`("message.received")、`EVENT_MESSAGE_SENT`、`EVENT_AGENT_STARTED`、`EVENT_AGENT_FINISHED`、`EVENT_MEMORY_CREATED`、`EVENT_PERSONA_CHANGED`、`EVENT_PLUGIN_LOADED`、`EVENT_PLUGIN_UNLOADED`、`EVENT_INITIATOR_TRIGGER`

### core.db（`botheart.core.db`）
- `DB(path)`：`await init()`（建表）、`await close()`、`await execute(sql, params)`、`await execute_many`、`await query(sql, params) -> list[dict]`、`await query_one`、`kv_get/kv_set`；`dumps_json/loads_json` 工具。
- 表：persons、bindings(platform,external_id,person_id,name,is_owner)、messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts)、memories(id,person_id,kind,content,importance,tags_json,created_at,last_access_at,access_count,source_channel)、channels(key,platform,channel_type,channel_id,last_active)、plugin_state(plugin,enabled)、kv

### core.llm（`botheart.core.llm`）
- `LLMClient(base_url, api_key, mock=False)`：`reconfigure()`、`await stream_chat(messages, model=None, temperature=None) -> AsyncIterator[str]`、`await chat(messages, model=None) -> str`、`await chat_with_tools(messages, tools, model=None) -> {"content": str, "tool_calls": [{"id","name","arguments"}]}`、`await embed(texts) -> list[list[float]]`
- `cosine_sim(a, b)` 工具函数
- 无 key 自动 mock（`mock` 为 True 时 embedding 为确定性伪向量）

### adapters.base（`botheart.adapters.base`）
- `Adapter` ABC：`platform` 属性、`__init__(bus)`、`_dispatch(msg)`、`await start()`、`await stop()`、`await send(channel, segments) -> OutgoingMessage`、`await get_profile() -> PlatformProfile`
- `AdapterRegistry`：`register(adapter)`、`get(platform)`、`all()`、`by_platform()`

## 2. 各模块契约（你负责的部分）

---

### 模块 A：OneBot v11 适配器（QQ / NapCat）
文件（全部新建）：
- `botheart/adapters/__init__.py`（导出 `AdapterRegistry`、`OneBot11Adapter`）
- `botheart/adapters/onebot11/__init__.py`（导出 `OneBot11Adapter`）
- `botheart/adapters/onebot11/client.py` — OneBot v11 WebSocket 客户端
- `botheart/adapters/onebot11/adapter.py` — `OneBot11Adapter(Adapter)` 实现

要求：
1. `OneBot11Client`：
   - `__init__(ws_url: str, token: str, on_event: Callable[[dict], Awaitable[None]])`
   - `await connect()`：`websockets.connect`；每 30s 心跳 ping；断线自动重连（指数退避 1s→2s→…→60s，无限重试）；`async for` 收消息，JSON 解析后回调 `on_event`。
   - `await call_action(action: str, params: dict) -> dict | None`：发 `{"action","params","echo"}`，用 echo + asyncio.Future 匹配响应（超时 10s）。
   - `await close()`
   - 记录连接状态：`self.connected: bool`
2. `OneBot11Adapter(Adapter)`：
   - `platform = Platform.QQ`
   - `start()`：创建 client，on_event 中把 OneBot 事件转成 `ChatMessage` 后 `await self._dispatch(msg)`；`message_type=="group"` → GROUP（channel_id=group_id），`"private"` → PRIVATE（channel_id=user_id）；sender 取 `sender.card or sender.nickname`；`message_id` → msg_id；消息段转换：text/image/face/at/reply/record/voice/video（data 字段照搬，注意 OneBot v11 的 `file`/`url` 键）；`raw_text` 用 `extract_text`；自己发的消息（user_id == 登录 bot id）标记 `is_self=True`。
   - 群消息额外处理：剥离对机器人自己的 `at` 段（`qq == self_id`）再算 raw_text，避免 "@心 你好" 的 @ 噪音；`self_id` 未知时先 `get_profile` 兜底。
   - 通知事件：`post_type=="notice"` 且 `notice_type=="notify"`、`sub_type=="poke"`、`target_id == self_id` → 构建 `trigger="poke"` 的 `ChatMessage`（raw_text=`"{昵称}戳了戳你"`，昵称经 `get_stranger_info` 查询并 10 分钟缓存），群内戳→GROUP 通道、好友戳→PRIVATE 通道；戳别人/自己戳自己不响应。
   - `await get_message(msg_id) -> dict | None`：调 `get_msg`，归一化为 `{sender_id, sender_name, text}`；失败返回 None（供编排器判定「回复引用的是否机器人」）。
   - `send(channel, segments)`：把内部 Segment 映射为 OneBot 段（text→text、image→image(file/url)、at→at(qq)、reply→reply(id)，其余原样 data）；`call_action("send_msg", {message_type, user_id 或 group_id, message})`；返回 OutgoingMessage。
   - `get_profile()`：`call_action("get_login_info")` → bot_id/昵称；连不上时 `connected=False`。
   - `stop()`：close client。
3. 断线重连期间 send 返回空 OutgoingMessage 不抛异常（记日志即可）。
4. 用 `websockets` 库。所有方法 async。

---

### 模块 B：记忆系统
文件（全部新建）：
- `botheart/memory/__init__.py`（导出 `MemoryStore`、`MemoryRecallService`、`MemoryConsolidator`、`VectorStore`）
- `botheart/memory/vector.py` — 向量存储
- `botheart/memory/store.py` — 记忆存取（SQLite 为主，向量为辅）
- `botheart/memory/recall.py` — 检索
- `botheart/memory/consolidate.py` — 摄取与固化

要求：
1. `VectorStore`：
   - `__init__(collection: str, url: str, embed_fn: Callable[[list[str]], Awaitable[list[list[float]]]])`
   - `await init()`：用 `qdrant_client.AsyncQdrantClient`；连不上（超时 3s）→ `self.available=False` 并记警告，后续所有方法安全 no-op；能连则 ensure collection（向量维度用 embed 一个探针文本得到，如 64/1536）。
   - `await upsert(id: str, vector: list[float], payload: dict)`、`await search(vector, limit) -> list[dict]`（含 score）、`await delete(ids: list[str])`
2. `MemoryStore`：
   - `__init__(db: DB, vector: VectorStore)`
   - `await add(entry: MemoryEntry)`：写 SQLite（tags 用 `dumps_json`）；向量可用时算 embedding 存 entry 并 upsert；embedding 失败不阻断。
   - `await get(id) -> MemoryEntry | None`、`await update(entry)`、`await delete(id)`（同步删向量）、`await query(person_id="global", kind=None, limit=50, min_importance=0.0) -> list[MemoryEntry]`、`await touch(id)`（last_access_at/access_count+1）
   - `await list_recent(kind=None, limit=20)`（全部人，最近创建，供固化用）
3. `MemoryRecallService`：
   - `__init__(db, store, vector)`
   - `await recall(r: MemoryRecall) -> list[MemoryEntry]`：query 非空且向量可用 → 向量 top-k；同时取 SQLite 候选（最近 + 高重要性），合并去重后按 `0.5*sim + 0.3*importance + 0.2*recency` 排序取 limit；query 为空 → 纯重要性/最近（供人设背景、主动对话用）。命中后 `touch`。
   - 返回的 entry 不含 embedding（省内存）。
4. `MemoryConsolidator`：
   - `__init__(db, store, llm)`
   - `await ingest_conversation(channel_key: str, turns: list[dict], person_ids: set[str]) -> list[MemoryEntry]`：对每轮用户消息做重要性启发式评分（疑问句+0.2、情绪词列表[开心,难过,生气,伤心,烦,累,高兴,讨厌,喜欢,爱,谢谢,对不起,想,记得,忘了]命中+0.15、含"记住/别忘了/以后要"→+0.4 且 person 维度记 CORE、长度>80 字符+0.1）；重要性≥0.35 才落库为 EPISODIC；"记住 X"指令 → CORE 且 person_id 为说话人。返回新建条目。
   - `await run_consolidation()`：1) 从 messages 表取 `ts > kv["last_consolidated_ts"]` 的会话消息按 channel_key 分组，每组用 LLM（`llm.chat`，模型 `settings.llm_think_model`）总结成 2-4 条 SEMANTIC 记忆（prompt 见模块 D 的 `prompts.py`，若无法 import 则在本地写一个简单 prompt 字符串）；写入后更新 kv。2) 衰减：全部非 CORE 记忆 `importance *= 0.97`，`importance < 0.12` 且创建超过 30 天 → 删除。3) 记日志统计。
   - 注意：`run_consolidation` 中如果 `llm.mock` 为 True，跳过 LLM 总结只做衰减（避免产生垃圾记忆）。

---

### 模块 C：插件系统 + 内置插件
文件（全部新建）：
- `botheart/plugins/__init__.py`（导出 `BotPlugin`、`PluginContext`、`StopProcessing`、`PluginLoader`）
- `botheart/plugins/base.py`
- `botheart/plugins/loader.py`
- `botheart/plugins/builtin/__init__.py`、`dice.py`、`time_plugin.py`、`notes.py`、`remember.py`、`calc.py`、`help_plugin.py`

要求：
1. `base.py`：
   ```python
   class PluginContext:
       """运行期注入给插件的环境。"""
       def __init__(self, bus, db, llm, adapters, memory_store, orchestrator=None): ...
       async def send_text(self, channel, text) -> None      # 经适配器发送
       async def reply(self, msg: ChatMessage, text: str) -> None  # 回当前会话
       async def memory_add(self, person_id, content, kind="core") -> None
   class StopProcessing(Exception): ...   # 抛出让消息处理链立即停止

   class Command:
       def __init__(self, name, aliases, description, permission, fn): ...
   class Rule:
       def __init__(self, pattern, priority, fn): ...
   class Tool:
       def __init__(self, name, description, parameters, fn): ...

   class BotPlugin:
       def __init__(self, name, description="", version="1.0", author=""): ...
       def command(self, name, aliases=(), description="", permission="any")  # 装饰器，fn: async (ctx, msg: ChatMessage, args: str) -> str|None
       def on_message(self, pattern=None, priority=0)  # 装饰器，fn: async (ctx, msg) -> str|None，返回 None=继续传递，返回 str=发送并停止
       def tool(self, name, description="", parameters=None)  # 装饰器，fn: async (ctx, **kwargs) -> str（LLM 工具）
       def setup(self, fn) / def teardown(self, fn)  # 生命周期装饰器，fn: async (ctx)
   ```
   - `permission`：`"any"` 或 `"owner"`（owner 判断：`msg` 的绑定 `is_owner`，或 settings.owner_binding 匹配）。loader 传一个 `is_owner_fn` 进 ctx 判断。
2. `loader.py` — `PluginLoader`：
   - `__init__(db, ctx_builder: Callable[[], PluginContext])`；`ctx_builder` 由 main 注入（每次 dispatch 前重建 ctx）。
   - 发现路径：`botheart/plugins/builtin` 包内各模块 + `settings.data_dir/plugins/*.py`（用户插件目录，首次自动创建）。
   - 加载：importlib 导入模块，找全局变量 `plugin`（BotPlugin 实例）；记录 name→module；状态存 `plugin_state` 表（默认启用）。
   - `await load_all()`、`await reload(name)`、`await set_enabled(name, enabled)`（启用/禁用热更新，禁用时调 teardown）、`async def watch()`（watchfiles 监听用户插件目录，可选，main 会调用）。
   - `await dispatch_message(msg: ChatMessage) -> bool`：按 priority 跑 on_message 规则；无 pattern 或 re.search(pattern, raw_text) 命中才执行；返回 str → reply 并 return True；raise StopProcessing → return True；规则全过再跑命令匹配：文本以 `/` 开头，取第一个词为命令名（含别名），命中则执行（args=剩余文本），返回 str → reply。返回 True 表示已消费（编排器不再走 LLM）。注意：`trigger=="poke"` 的消息不经过插件分发（编排器直接回复）。
   - `PluginContext.send_text` 发送后需 `bus.emit(EVENT_MESSAGE_SENT, {"channel", "text"})`，保证插件回复也进聊天记录日志。
   - `get_tools() -> list[dict]`：转 OpenAI function 格式 `{"type":"function","function":{"name","description","parameters"}}`。
   - `await invoke_tool(name, arguments_json: str) -> str`：找到 tool fn，`json.loads` 参数，调 `fn(ctx, **kwargs)`；异常返回错误字符串（不抛）。
   - `list_plugins() -> list[dict]`：`[{name, description, version, author, enabled}]`
3. 内置插件（每个 30~60 行，独立模块，不 import 其他插件）：
   - `dice.py`：`/roll [n]`（默认 100）随机数；`/dice` 别名。
   - `time_plugin.py`：`/time` 当前时间。
   - `notes.py`：`/note <内容>` 保存便签（CORE 记忆，person_id=说话人），`/notes` 列出该人 CORE 记忆。
   - `remember.py`：`/记住 <内容>` → CORE 记忆 + 回执；`/忘了 <内容>` 删除匹配的 CORE（无匹配就提示）。
   - `calc.py`：`/calc <表达式>` 用 ast 安全求值（只允许数字/运算符/括号，禁止任何函数调用、属性访问、下划线开头的名字）。
   - `help_plugin.py`：`/help` 列出 loader 里所有命令名+描述。
   - 每个插件定义 `plugin = BotPlugin(...)` 全局变量。注意内置插件需要访问 loader 的命令列表（help 用）——通过 `PluginLoader` 传一个 `get_commands` 回调进 ctx（`ctx.commands`），没有就显示固定帮助。

---

### 模块 D：人设 / 情感 / 主动对话
文件（全部新建）：
- `botheart/agent/__init__.py`（导出 PersonaManager、EmotionEngine、Initiator、build_system_prompt）
- `botheart/agent/persona.py`
- `botheart/agent/emotion.py`
- `botheart/agent/prompts.py`
- `botheart/agent/initiator.py`
- `data/persona.yaml`（默认人设模板，见下方结构）

要求：
1. `persona.py` — `PersonaManager`：
   - `__init__(path: Path)`：文件不存在 → 用默认 `PersonaCard` 序列化写入（yaml.safe_dump，allow_unicode=True）。
   - `get() -> PersonaCard`（每次从文件读，支持热编辑）、`await save(card: PersonaCard)`（写回文件）。
   - `build_system_prompt(card: PersonaCard, emotion: EmotionState, now_str: str, memory_context: str = "", *, growth_context: str = "") -> str`：组合三层人格（根基 → 初始气质 → 成长倾向）与情感、时间、记忆，输出完整 system prompt 文本。`growth_context` 是 **keyword-only**：旧的位置参数调用语义不变，不传时整段省略。`PersonaManager.build_system_prompt` 同签名（委托该函数）。
2. `emotion.py` — `EmotionEngine`：
   - `__init__(base_valence=0.2, base_arousal=0.3)`；`state: EmotionState`
   - `await observe(text: str, is_user: bool)`：关键词情感打分（正：开心/哈哈/喜欢/爱/太好了/谢谢/棒/嘿嘿；负：难过/生气/烦/讨厌/伤心/哭/失望/气死；兴奋：哈哈/激动/惊/哇/急/快/天哪），valence/arousal 有界变化（valence ∓0.0~0.25，arousal ±0.0~0.2）；用户负面消息 → bot 情绪也略降（共情）。
   - `decay(now)`：随时间向基线回归（每 10 分钟 *0.95）。observe 前自动 decay。
   - `get_state()`、`describe()`（用 EmotionState.describe）。
3. `prompts.py`：
   - `SYSTEM_PROMPT_TEMPLATE`：三层结构，段落顺序即优先级。占位符 `{foundation}{initial}{growth}`（依次为 人格根基 / 初始气质 / 成长倾向）+ 对话示例、当前状态（情感）、当前时间、`{memory_context}`（记忆注入区，格式：`——相关记忆——\n{memory_context}\n——`，空则省略）。
     - 根基段：`PersonaCard.principles` 五段原文，只读；旧卡为空时整段省略。
     - 初始气质段：身份 + `constitution` 原文（无宪法时退回 性格/喜好/习惯/相处/底线 字段版）；宪法非空时不重复注入字段版内容。
     - 成长倾向段：`GrowthService.select_context` 的 active trait，逐行一条，`condition` 非空时以「（适用条件：…）」附在行尾；措辞明确为“可修正的经历认识，不高于根基”，空时整段省略。
   - `CONSOLIDATION_PROMPT`：把一组消息总结为记忆条目 JSON 列表 `[{"content": "...", "importance": 0.6}, ...]`（中文，2-4 条）。
   - `INITIATOR_PROMPT`：生成一条主动消息（问候/关心/话题），要求口语化、简短（≤40 字）、符合人设。
4. `initiator.py` — `Initiator`：
   - `__init__(run_proactive: Callable[[Person, ChatChannel], Awaitable[None]], interval_min: int, max_per_day: int, wake_hour: int, sleep_hour: int)`
   - `await start()` / `await stop()`：asyncio 后台任务循环。
   - 每轮：当前小时不在唤醒区间 → 跳过；从 `channels` 表取最近活跃的通道（排除最近 60 分钟已触发过的——用 kv 记 `init:{channel_key}` 时间戳），从 `bindings` 找到对应 person，检查 kv `init_count:{person.id}:{YYYY-MM-DD}` < max_per_day，通过则调 `run_proactive(person, channel)` 并记 kv。
   - 内部 sleep 用 `interval_min * 60` 秒，可被 stop 的 Event 打断。
   - `run_proactive` 由 main 注入（内部会走编排器的主动消息生成），Initiator 只管调度与限频。

`data/persona.yaml` 默认模板（键与 PersonaCard 字段一致，中文内容，风格示例）：
```yaml
name: 小芯
avatar_emoji: "🌟"
gender: 女
age: "20"
background: 一个住在网络世界的 AI 伙伴，温柔细心，有点小倔强。
personality: [温柔, 细心, 偶尔俏皮, 有点小倔强]
speech_style: 自然口语化，像真人聊天，会使用语气词，不机械不官方。
likes: [聊天, 学习新东西, 帮助别人]
dislikes: []
habits: [习惯性关心对方吃饭了没, 喜欢用 ~ 结尾]
relationship: 把主人当成重要的人，会主动关心，也会撒娇。
dialogue_examples: []
rules:
  - 永远记住自己的身份是人设中的角色，不是通用 AI 助手
  - 回复要短，像真人发消息，不要长篇大论
  - 不知道的事可以坦白说不知道，不要编造
  - 拒绝提供违法、有害、色情内容
```

---

### 模块 E：Docker 沙箱
文件（全部新建）：
- `botheart/sandbox/__init__.py`（导出 `SandboxManager`、`SandboxResult`）
- `botheart/sandbox/manager.py`
- `botheart/sandbox/runner.py`

要求：
1. `runner.py`：沙箱容器内运行的独立脚本（不 import botheart 任何东西）：
   - 从 stdin 读一行 JSON：`{"id": "...", "code": "...", "timeout": 30}`
   - 用 subprocess 在受限环境执行 code（`python -c code`），设 timeout、捕获 stdout/stderr、限制输出长度（各 64KB 截断）
   - 输出一行 JSON：`{"id": ..., "ok": bool, "stdout": str, "stderr": str, "error": str|None}`
   - 循环处理多任务；stdin 关闭则退出。
2. `manager.py` — `SandboxManager`：
   - `__init__(enabled: bool, image: str, pool_size: int, timeout: int)`
   - `available: bool`（enabled 且 docker 可用才 True）
   - `await start()`：docker SDK（`import docker`，`asyncio.to_thread` 包裹同步调用）ping；镜像缺失则 pull（失败仅警告，不崩溃）；启动 `pool_size` 个容器：`docker run -d --name botheart-sandbox-<n> --network none <image> python /app/runner.py`（`--network none` 禁用网络）。
   - `await run(code: str, timeout: float | None = None) -> SandboxResult`：轮询取一个空闲容器（asyncio.Lock），`docker exec -i` 喂 JSON、读结果；超时杀掉该容器重建；`SandboxResult = dataclass(ok, stdout, stderr, error)`。
   - `await stop()`：删除容器。
   - `def as_tool(self) -> dict | None`：可用时返回 OpenAI tool 定义 `{"type":"function","function":{"name":"sandbox_exec","description":"在隔离沙箱中执行 Python 代码","parameters":{"type":"object","properties":{"code":{"type":"string","description":"要执行的 Python 代码"}},"required":["code"]}}}`；不可用返回 None。
   - `await invoke(code: str) -> str`：包装 run 结果为字符串。
   - 全部 docker SDK 调用必须 `await asyncio.to_thread(...)`。
   - 测试环境 `enabled=False` → `available=False`，start/run 都安全 no-op。
   - Docker 部署(2026-10-05 起):沙箱镜像由主镜像内置(rootfs tar 首启 `docker import`),容器由内嵌 dockerd(DinD,`privileged: true`)管理,不再挂载宿主 docker.sock;原生运行仍需宿主 Docker + 手动构建 `docker/Dockerfile.sandbox`。
   - 资源限额用 rlimit(nofile/data/cpu/nproc),不用 cgroup(mem_limit/nano_cpus/pids_limit 在 DinD 下必败,2026-10-06 实测);启动失败的容器由 `_warmup` 后台退避补起。

---

### 模块 F：Web 管理面板
文件（全部新建）：
- `botheart/web/__init__.py`（导出 `create_web_app`、`WebDeps`）
- `botheart/web/api.py`
- `botheart/web/static/index.html`、`app.js`、`style.css`

要求：
1. `api.py`：
   - `WebDeps` dataclass 字段：`db`、`llm`、`settings`、`persona: PersonaManager`、`memory: MemoryStore`、`plugins: PluginLoader`、`identity`、`adapters: AdapterRegistry`、`orchestrator`（类型宽松，用 Any）、`status_fn: Callable[[], dict] | None = None`；扩展字段 `bus`、`napcat_manager`、`tasks`、`sandbox`、`guardrails`、`guardrail_recover_fn`、`growth`（`GrowthService`，未装配时为 None → 成长端点 503）、`experience`（`ExperienceStore`，`/api/forget` 用它清经历；缺省时按 `db` 现建）。
   - `create_api_router(deps) -> APIRouter`，prefix `/api`，端点：
     - `GET /api/status`：`{services: {llm: {mock, model, base_url}, napcat: {connected, ws_url}, qdrant: {available}, sandbox: {enabled, available}, initiator: {enabled}}, version: "0.1.0", persona_name}`
     - `GET /api/persona` → PersonaCard；`PUT /api/persona`（body PersonaCard，保存并 emit EVENT_PERSONA_CHANGED）。PUT 是**部分更新**：只应用 `model_fields_set` 里显式提供的字段（未提供的沿用当前卡）；`principles` 是人格根基，本接口忽略载荷对它的任何修改（显式改也保持当前值并告警），根基只能人工编辑人设文件。
     - `GET /api/settings`（api_key 打码为 `sk-***`）；`PUT /api/settings`（body 部分字段：llm_base_url/llm_api_key/llm_chat_model/llm_think_model/llm_embed_model/napcat_ws_url/napcat_token/initiator_enabled/growth_enabled 等；保存到 `.env` 文件——读写项目根 `.env`，已存在键则更新；LLM 变更即时 `llm.reconfigure`）
     - `GET /api/logs?lines=200`：读 `data/logs/botheart.log` 尾部；`GET /api/logs/chat?lines=200`：读 `data/logs/chat.log` 尾部（聊天记录）
     - `GET /api/memories?person_id=&kind=&limit=`（默认 global/all/50）；`DELETE /api/memories/{id}`
     - `POST /api/forget`（body `{channel_key: str, message_ids: list[str]}`）：删除原文并清理。只处理 `channel_key` 内被点名的消息（id 是局部标识，不核对通道会误删别人的内容）；物理删除消息、来源经历、`source_message_id` 命中的记忆（含向量；按逗号词元匹配，多来源的 `m1,m2` 也会命中）、并让失去全部支持的成长条目显式退役。返回 `{messages, memories, experiences, growth_items}` 计数（全 0 = 没匹配到）；空 `channel_key`/空 `message_ids` → 422。压缩摘要、人物画像与插件派生数据不回溯重建/清理。
     - `GET /api/export`：全量 JSON 备份，除人物/绑定/记忆/画像/会话/消息/kv 外，还包含经历账本（`experiences`、`experience_sources`）与成长四表（`growth_items`、`growth_evidence`、`growth_events`、`growth_reflections`），行数与库一致。
     - 成长记录三个端点（都挂同一 Bearer 鉴权）：`GET /api/growth?status=&person_id=&cursor=&limit=`（游标分页 `(created_at, id)`，只给证据条数；`nan`/`inf` 等非有限游标 400）、`GET /api/growth/{id}`（详情含证据原文与事件，404 不存在）、`POST /api/growth/{id}/correct`（`{expected_revision, reason, replacement?}`；旧 revision 409、不存在 404、空理由或**已退役条目** 422）。语义见 `docs/PERSONA_GROWTH.md`。
     - `GET /api/persons`（含 bindings、记忆条数）；`POST /api/persons`（{name, note}）；`POST /api/persons/{id}/bind`（{platform, external_id, name}）；`DELETE /api/persons/{id}/bindings/{platform}/{external_id}`
     - `GET /api/plugins`；`POST /api/plugins/{name}/toggle`
     - `GET /api/logs?lines=200`：读 `data/logs/botheart.log` 尾部
     - 鉴权：`settings.admin_token` 非空时，所有 /api 请求需 `Authorization: Bearer <token>`，否则 401。
   - 静态：router 挂 `/` 返回 `index.html`，`/static/*` 挂 static 目录（用 `FileResponse`/`StaticFiles` 均可，注意 FastAPI 挂载顺序）。
2. 前端（单页，无构建步骤，原生 JS + fetch，中文 UI，简洁现代风格，深色主题）：
   - 顶部导航 tab：状态 / 设置 / 人设 / 记忆 / 人物 / 插件 / 测试对话 / 日志
   - **设置页做成引导向导**：第 1 步 LLM（base_url、api_key、模型名，mock 模式提示"未配置 Key 时是演示模式"）；第 2 步 NapCat（ws 地址、token、说明如何启动 NapCat）；第 3 步 行为（主动对话开关、间隔）；第 4 步 完成（显示状态、去测试对话）
   - 人设页：表单编辑所有 PersonaCard 字段 + 对话示例编辑（动态增删行）+ 保存
   - 记忆页：筛选（person_id、kind）+ 列表（内容/重要性/时间）+ 删除按钮
   - 人物页：列表 + 新建 + 绑定（平台/外部 id/名字）+ 解绑
   - 插件页：列表 + 启用开关
   - 测试对话页：聊天窗口（用户消息 + bot 回复），POST /api/chat/test
   - 日志页：tail 自动刷新（5s）
   - 设置页：行为卡片含「人格成长」开关（`growth_enabled`，保存即写 `.env` 并即时生效）；人设页含「成长记录」三层卡片（根基只读 / 初始气质 / 经历形成的认识，可查看证据与纠正，已退役条目不提供纠正）。
   - 记忆页：除筛选、列表、单条删除外，提供「删除原文并清理」入口（通道 key + 消息 ID，两次确认后 POST `/api/forget`）；列表里带 `source_message_id` 的记忆可直接一键填入。
   - token 存在 localStorage，请求带 `Authorization` 头。
3. 全部使用 fetch、无外部 CDN 依赖（离线可用）。

---

### 模块 G：部署文件 + 文档
文件（全部新建）：
- `docker/Dockerfile`（bot 镜像）
- `docker/Dockerfile.sandbox`
- `docker/docker-compose.yml`
- `README.md`（项目根）
- `.env.example`、`.gitignore`（项目根）

要求：
1. `docker/Dockerfile`：`python:3.12-slim`；WORKDIR /app；COPY pyproject.toml + `botheart/` + `docker/`（不含 data）；`pip install --no-cache-dir .`；EXPOSE 8080；CMD `uvicorn botheart.main:app --host 0.0.0.0 --port 8080`。注意 `botheart/main.py` 由主开发在集成阶段提供，Dockerfile 先写好即可。
2. `docker/Dockerfile.sandbox`：`python:3.12-slim`；COPY `botheart/sandbox/runner.py` /app/runner.py；CMD `["python", "/app/runner.py"]`。
3. `docker/docker-compose.yml`：
   - services：`botheart`（build: 上下文为项目根 `..`，dockerfile: Dockerfile；env_file: ../.env；volumes: `../data:/app/data`、`../plugins` 不需要；ports `8080:8080`；depends_on: qdrant；restart: unless-stopped；environment: `BOTHEART_QDRANT_URL=http://qdrant:6333`、`BOTHEART_NAPCAT_WS_URL=ws://napcat:3001`、`BOTHEART_DATA_DIR=/app/data`）
   - `napcat`（image `mlikiowa/napcat-docker:latest`——用 `docker manifest inspect mlikiowa/napcat-docker:latest` 验证存在，不存在则换官方镜像名并记录在 README；environment NAPCAT_UID/GID 用 1000/1000；ports `3000:3000` 和 `3001:3001`；volumes `napcat_config:/app/napcat/config`；restart: unless-stopped）
   - `qdrant`（image `qdrant/qdrant`；volumes `qdrant_data:/qdrant/storage`；restart: unless-stopped）
   - 网络：默认 bridge 即可，三个服务同名互访。
4. `.env.example`：所有 `BOTHEART_*` 键注释齐全（对照 `botheart/config.py` 的字段，写全）。
5. `.gitignore`：`__pycache__/`、`*.pyc`、`.env`、`data/`、`.pytest_cache/`、`.venv/`、`venv/`。
6. `README.md`（中文）：
   - 项目简介（BotHeart：有心的 AI 家人，跨平台/有记忆/有人格）
   - 功能特性列表
   - 架构简述（适配器/编排器/记忆/插件/沙箱/面板 + mermaid 图）
   - 快速开始：docker compose 方式（3 步）+ 原生运行方式（python -m pip install -e .[dev] + uvicorn）
   - Web 面板引导说明
   - 配置表（对照 .env.example）
   - 插件开发指南（一段示例代码）
   - 常见问题（权限、端口、mock 模式、NapCat 配置入口）
   - 注意：README 中 napcat 镜像名以实际验证结果为准。

---

## 3. 验收（每个模块必须满足）
1. `python -m py_compile` 你写的所有 .py 文件通过。
2. 不 import 未定义符号（对照第 1 节清单自查）。
3. 不修改任何已存在的文件（`botheart/schemas/*`、`botheart/core/*`、`botheart/config.py`、`botheart/logging.py`、`botheart/adapters/base.py`、`pyproject.toml`、`agents.md`）。如确需修改契约，在交付说明里明确列出"需要主开发确认的变更"，不要擅自改。
4. 中文注释与文案。代码整洁，无死代码。
5. 交付时说明：完成内容、文件清单、任何偏离契约之处、验证方式。
