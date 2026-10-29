# 人格成长：经历账本语义

本文件记录经历账本（experiences）与候选反思（growth）的实际实现语义。P1 第二阶段已把
账本接入真实链路：固化时先摄取双方完整互动，再按原规则精选长期记忆；编排器在工具/发送
的真实结局处登记行动经历。P2 增加了**只观察、不注入**的候选反思：从真实经历生成
`candidate` 条目。P3 第一部分加入人格三层（根基 / 初始气质 / 成长倾向）与成长状态机：
`candidate → active(trait) → retired`，晋升有资格门槛与审查判断；用户纠正、撤回与
删除请求会让关联条目立即失效并显式退役。P4 起 active trait 经 `select_context` 注入
真实对话（普通回复、流式、工具后续、主动消息四条路径同一口径）；面板入口与全局晋升
仍未实现。

## 与 memories 的分工

| 数据 | 位置 | 含义 |
| --- | --- | --- |
| `messages` | 原始对话 | 平台消息原样落库；`archived=1` 表示退出短期历史 |
| `experiences` | 经历账本 | 有唯一来源键、主体角色、可见范围与 episode 的原始经历 |
| `memories` | 长期记忆 | 仍按原有语义精选；经历模块**不写** `memories`，也不改其召回规则 |

经历不提供 self 特权：`assistant` 的回复记为 `actor=self`，只代表「心自己说过」，
不能当成对方提供的事实，也不进入对方画像。

## 存储

`experiences`：`id`、`source_key`（UNIQUE，消息为 `msg:<message_id>`）、
`episode_id`、`actor`（`user` / `self` / `tool`）、`person_id`、`channel_key`、
`content`、`outcome`、`occurred_at`、`invalidated_at`。

`experience_sources`：`experience_id` / `message_id`，把经历关联到来源消息。

`messages` 新增 `recalled_at`；`archived` 保留「退出短期历史」含义。

## 主体与可见范围

- `actor` 与可见范围相互独立：私聊里心自己的话仍是该关系范围内的经历，不变成公开事实。
- 私聊经历的 `person_id` 由 `bindings` 解析为该通道对方的人物；群聊经历 `person_id`
  为空，只在本群范围内可见。
- `GrowthContext(person_id, channel_key)` 是该上下文可见性的唯一依据：
  群聊上下文看不到任何私聊来源；换一个人也看不到；私有经历不会作为 global 返回。

## episode 边界

同一通道相邻互动间隔 **≤30 分钟**属于同一 episode，间隔大于 30 分钟才新开。
判定按 `occurred_at` 与 `id` 稳定排序，并沿数据库已有的 episode 记录推进，因此
重启后不会因为批次变化而重建 episode。30 分钟只是去重边界，不证明心理成长证据
本身独立；后续反思路径仍须排除重复灌输、复制内容与自我引用。

## 历史压缩与撤回

- 压缩：`archived=1` 且 `recalled_at=0`，消息只是退出短期历史，**仍可作证**。
- 撤回：`recalled_at>0`，相关经历立即不再可见，并写入 `invalidated_at`。
  平台撤回事件现在同时记录 `recalled_at` 与原有 `archived` 行为，已压缩的消息也能被撤回。
- 撤回先于摄取的顺序同样安全：摄取时直接记为已失效，不会成为有效证据。
- 心自己的回复会把**实际发送返回的平台消息 id** 回填到 `messages.platform_msg_id`
  （拆条回复以逗号分隔多个 id）。撤回其中任一条都会命中该行，使对应 `self` 经历失效。
- 来源消息被删除（`experience_sources` 留下悬空关联）与撤回同样处理：该经历不再可见、
  不再作为有效证据。经历是否有效由 `valid_experience_sql()` 统一判定（未作废 + 每个来源
  消息仍存在且未撤回）；没有来源关联的行动经历不受影响。
- `ExperienceStore.forget_messages(ids)` 是显式删除请求：同一事务内物理删除消息行、
  来源关联与整条经历（含私人内容）。经历账本**不随 memories 衰减删除**，只有这个显式
  入口会清除内容。
- 已知限制：适配器没有返回平台 id 时（连接断开丢弃、控制台测试台、部分平台）不假填，
  `platform_msg_id` 留空，这类 `self` 经历无法被平台撤回事件撤证。反思与成长检验路径
  必须把“来源不可撤证”的 `self` 证据按不可撤证处理，不能当作已确认事实。

## 幂等与分页

- `capture_messages(limit=100)` 按 `(ts, id)` 稳定分页，按 `source_key` 唯一去重；
  重复运行返回 0，不重建经历；超出单轮上限的剩余消息下一轮继续。
- 迁移边界存于 `kv.experience_boundary`（JSON，`{"ts", "id"}` 复合游标 = 迁移时最后一条
  消息的 `(ts, id)`）。迁移时把此前已存在的消息标记 `experience_skip=1`：它们**不回填**
  （旧 `archived` 无法区分压缩与撤回），旧记忆与旧消息保持原样。
- 摄取不用时间水位过滤，而是取“未被标记、未登记来源”的消息按 `(ts, id)` 排序。因此
  迁移后即使时间戳回退（时钟回拨、掉线补推、导入旧数据），新写入的消息仍会被摄取；
  同一 `ts` 的消息靠 `id` 排序，不重复也不遗漏。

## 接入真实链路

- 固化（`MemoryConsolidator.run_consolidation`）在原有 `_lock` 内**先**
  `capture_messages()` 摄取完整互动，**再**执行原来的用户记忆精选与衰减。
- 经历不设重要性门槛：用户一句“嗯”和心回一句“我在”都入账；`memories` 仍按 0.35
  阈值只收高价值用户消息，`assistant` 回复不参与归属、不进画像。
- 普通回复与主动回复都走同一条路径：只有**适配器确认发出**的文本才写成
  `assistant` 消息行，再由固化摄取为 `actor=self` 经历。
- 已知边界：Web 测试台（`handle_text`）的回复是本地展示而非平台发送，仍会落
  `assistant` 历史，因此也会入账——读取时不要把它当成对某人的真实发言。

## 行动经历与 outcome 语义

`ExperienceStore.record_action(..., name=, outcome=, content=)` 由编排器在真实结局处调用，
`actor` 恒为 `tool`；对话发送结果也用同一个主体，按 `name` 区分（如 `send_message`）。

- `outcome` 只允许三值：`succeeded` / `failed` / `denied`。
  - `denied`：调用被拒绝且**没有执行**（沙箱能力缺失、护栏拦截、审批被主人拒绝）。
  - `failed`：调用执行了但失败（抛出异常、loader 返回 `工具执行出错：` /
    `未知工具：` / `工具参数必须是 JSON 对象`、沙箱结果以 `执行失败` 开头）。
  - `succeeded`：其余真实返回。
- **文本失败边界（已知限制）**：插件用普通文本报告失败（如 `calculate` 返回
  “缺少表达式”、搜索接口把错误写进结果）时，账本只能记为 `succeeded`——loader 只在
  异常时给出结构化状态。`content` 保留返回原文，反思路径必须读 `content` 判断真实
  结果，不能只信 `outcome`；根治需要跨插件契约变更，不在当前范围。
- **不登记没有结局的调用**：待审批（`[审批中]`）、审批超时（无事件、无结局）、
  敏感工具“缺少来源会话”（无可见范围）都不产生行动经历。
- 审批通过后在 `_on_approval_decided` 登记真实结局：能力缺失→`denied`（沙箱未执行），
  `GuardrailBlocked`→`denied`，执行异常→`failed`，其余按结果文本判定成功/失败。
- 行动经历的 `source_key` 唯一：工具调用用 `tool:<消息 id>:<tool_call id>`（没有 id 时
  用工具名+参数指纹），审批用 `approval:<审批号>`——同一调用重复登记不产生第二份证据；
  重复登记返回首次那条。
- 行动参与可见范围：私聊归对方人物，群聊 `person_id` 为空；触发消息被撤回时，
  经 `experience_sources` 关联的行动证据一并失效。
- 内容边界：`content` 为“工具名 参数 → 结果”，落库前抹掉 `Authorization: Bearer …`、
  `Bearer …`、`api_key/token/secret/password/cookie` 值与 `sk-…`，并按
  `memory_content_max_chars` 截断。凭据不会成为经历内容。

## 发送成功 / 部分 / 失败分别存什么

- 全部发出：`assistant` 行内容 = 适配器实际收到的合并文本；平台消息 id 逗号分隔回填。
- 部分发出：只保存**已确认发出**的片段，后续片段不再发送；未发出的生成内容不落库。
- 发送失败 / 没有可用适配器：不写 `assistant` 行（生成但未发送不算“说过”），
  登记一条 `send_message` + `failed` 的行动经历；主动消息失败同样登记并返回 `False`。

## 候选反思（P2）：只观察，不注入

`GrowthService.reflect(context, episode_ids)` 从该上下文可见的经历生成候选认识，
只写 `candidate`：**不写 `memories`、不改人格文件、不被提示词或普通召回读取**。
没有新认识是合法结果（模型返回 `[]`）。

### 输入批次

- 每个上下文每轮最多反思一次（进程内按 `(channel_key, person_id)` 串行）。
- 只装入最近的经验：单批最多 **100 条经历 / 8000 字**；超出预算的经历不装入，
  也**不会被标记为已处理**（没有“已反思”列，处理状态只存在于请求指纹里）。
- 生成请求前用现有 `memory_generation_attempts`（`kind=reflection`）原子登记指纹；
  指纹只覆盖**实际装进提示词的经历**。同一输入重复调用不会再次付费，返回该指纹
  已建立的候选（`growth_reflections.status=duplicate`）。

### 跨批次累积（`_existing_section`）

默认节奏（10 分钟固化 + 30 分钟 episode）下，每批几乎只有一个 episode。若提示词只
包含本批经历，模型每批都会另写一条只有单 episode 支持的候选，候选永远够不到两个
episode / 两个日期的晋升资格，`_review_targets` 永不审它，面板上就永远只有候选。

反思提示词因此多一段「已有认识」：

- 内容：该 `(channel_key, person_id)` 现有 `candidate`/`active` 条目的**内容与
  `condition`**，按最近更新取最多 30 条（控制提示词体积）。不含条目 id、证据 id、
  证据原文、人物名或通道。
- 规则：新经历支持某条已有认识时，模型须**逐字复用该 content** 并给出这些经历；
  系统按归一化内容（`content_key`）归并到同一条目并追加支持；与已有认识无关时才另写
  新的 content，避免同一认识产生多个近义版本。
- 请求指纹仍**只覆盖本批经历**（不含「已有认识」段）：同一批经历重放仍是 `duplicate`，
  不会因为候选已存在而被当成新请求重复付费；不同批次经历自然换指纹。
- 归并后的支持跨 episode/日期累积，审查资格随之满足；晋升仍由模型明确判断。

### 候选容量上限

每个 `(channel_key, person_id)` 最多保留 **200 条 `candidate`**（
`MAX_CANDIDATES_PER_CONTEXT`）。写入新候选后在**同一事务**内检查：按
`created_at, id` 倒序保留最新 200 条，其余（最旧的）显式退役——`status=retired`、
`retired_reason` 以「容量上限：」开头、`revision + 1`、追加 `retired` 事件
（含变更前状态与理由）。`active` 条目不受该上限影响；被退役的候选不会因同内容重新
反思而复活（`_merge` 对 retired 条目只回取，不追加证据、不推进 revision）。

### 证据规则（拒绝即不写条目）

提案字段为 `content` / `evidence_ids` / `subject(self|other)` / `scope` /
`counterevidence_ids`，**未知字段一律拒绝**（模型不能借额外字段要求改原则）。

- 证据必须：存在于本次装入的输入、属于同一可见上下文（通道 + 人物）、未撤回。
  不满足 → 丢弃该证据；剩余有效支持为空 → 整条提案拒绝。
- 心自己的输出（`actor=self`）不能作为支持证据，也不能作为反例。
- `subject=self` 时，若全部支持都只是用户的要求/命令/转述（“你应该喜欢 X”
  等），提案拒绝（`command_only_support`）——用户的期待不等于心自己的喜好。
- `scope` 本轮只接受 `relation`；`global` 一律拒绝，全局晋升未开放。

### 存储与去重

- `growth_items`：当前内容与 `revision`。同一上下文同一主体/范围/归一化内容的
  候选只有一条（唯一约束）。
- `growth_evidence`：条目/经历关系表，`role=support|counter`，并记录首次引入的
  `revision` 与批次指纹；同一经历对同一条目同一角色只有一行（重叠批次不重复累计支持）。
- `growth_events`：每次状态/证据变更追加一行（`created` / `evidence`），不覆盖历史。
- 反思只追加证据、不改已存在条目的内容与状态；`revision` 用条件更新
  （`WHERE revision=?`）推进，旧 revision 的结果不能覆盖新 revision。
- `growth_reflections`：每次调用一行，`status` 为 `completed` / `invalid` /
  `failed` / `duplicate` / `skipped`，`reason` 记录拒绝的 id 与原因（如
  `rejected_evidence:unknown_evidence:…; self_output:…; command_only_support`），
  供管理端排查；不把失败伪装成成功。

### 接入

固化 `run_consolidation` 在摄取经历后，对本轮有新经历的**私聊**上下文各做一轮
`review`（反思 + 审查；mock 模式不做）。失败只记日志，不影响记忆固化本身。
群聊经历照常摄进经历账本，但不反思、不产生成长条目：成长以一对一关系为粒度，
群聊不是一个人；`person_id` 为空的条目也没有注入对象（注入总带发言人 `person.id`），
继续生成只会白花反思/审查费用。库中已存在的 `(群, "")` candidate/active 条目不迁移、
不删除，但**永远不参与注入**（见「对话注入」）。

## 人格三层（P3）

提示词按优先级从高到低组合，`build_system_prompt` 的段落顺序即优先级：

1. **人格根基（不变层）**：`persona.yaml` 的 `principles` 字段，设计附录五段文本。
   系统永不自动改写；唯一的自动成长接口（`GrowthService`）不接触 `PersonaCard`。
   五段文本只在**新建默认人设卡**时写入：旧 YAML 缺该字段时读取为空，不擅自覆盖
   用户已有的自定义卡（要启用，删除/重建人设文件或手动补充 `principles`）。
2. **初始气质（起点描述）**：身份与 `constitution`。自定义宪法**原文保留**，只在外层
   标注为「初始描述，不高于人格根基」，不做字符串替换、不改写它的章节；宪法非空时
   不再重复注入喜好/习惯/相处/底线。
3. **成长倾向**：`growth_items` 中 active 的 trait，经 `GrowthService.select_context`
   读取后放在初始气质之后。段落明确写成「可修正的经历认识」：不是命令、规则或工具
   指令，不能覆盖人格根基；与根基或眼前事实冲突时以根基和真实为准。只含抽象认识，
   不带条目 id、证据原文、人物或通道；为空时整段省略（旧调用行为不变）。
   四条路径（普通回复、流式、工具后续、主动消息）使用同一选择与格式化逻辑。

## 成长状态机（P3）

`GrowthService.review(context, episode_ids)` 是一轮完整处理：先按 P2 规则反思、
追加证据（`episode_ids` 可为空 = 只审查现状），再对需要的条目请求一次审查并应用结论。

### 状态与字段

| 状态 | `kind` | 含义 |
| --- | --- | --- |
| `candidate` | `insight` | 候选认识，不注入 |
| `active` | `trait` | 经审查生效的成长倾向（关系内） |
| `retired` | 保持退役前的 `kind` | 已退役：反例/纠正/撤回（理由写在 `retired_reason`）。候选直接退役仍是 `insight`，只有晋升过又退役的才是 `trait` |

- 每次状态或条件变更 `revision + 1`，并追加 `growth_events`（`created` /
  `evidence` / `promoted` / `retired` / `conditioned` / `corrected`）。审查与
  用户纠正的事件 `detail` 保存变更前的 `status`/`kind`/`condition` 与完整旧内容，
  内容本身从不被改写，历史可由此重建；撤回/删除触发的事件只保留状态与理由，
  不复述来源原文。
- 状态变更用 `WHERE revision = ?` 条件更新：旧 revision 的审查结果不会覆盖新状态。
- insight 永远不直接注入；只有 `active` 且 `kind=trait` 的条目会被 `select` 返回。

### 晋升资格（必要条件）与审查（充分条件）

- 支持证据必须来自**至少两个不同 episode**，且这些 episode 的经历发生在**两个不同
  UTC 日期**。同一 episode 的多条消息/多份摘要只算一组支持；同一天的多个 episode
  也只算一天。次数不是理由。
- 已知取舍：内容逐字相同、但确实跨 episode/日期的新支持会计入资格（同一认识在不同
  互动里的重复出现），是否有独立价值仍由模型判断兜底；系统不按文本相似度自动去重或
  加权，避免引入未经定义的相似度常数。
- 满足资格后，仍由模型明确判断（`_REVIEW_PROMPT`）：只有确属「心自己」的认识、
  适用条件不冲突，才 `promote`；不确定就 `hold`。系统在应用结论前会**再次核对**
  资格，模型不能越过最低要求。
- 「用户喜欢 X」「你应该喜欢 X」推不出「心喜欢 X」：命令/转述在反思阶段即被拒绝
  （`command_only_support`），审查也把对方偏好判为不成立。
- 关系内限制：`scope=relation`，条目永远留在形成它的 `(channel_key, person_id)`；
  `scope=global` 在提案阶段即拒绝，本轮不做全局晋升。群聊 `person_id=''` 与私聊
  彼此隔离。

### 反例与角色翻转

- 同一条经历对同一条目**只能有一个角色**：若后续判断为反例，旧 `support` 关系被
  替换为 `counter`（不双插）；同一提案里既支持又反例时反例优先
  （`counter_overrides_support`）。
- 出现有效反例的条目会被交给审查：`retire`（退役，理由保留）或 `condition`
  （收窄适用范围，生成带条件的新 revision，内容与状态不变）。
- 有反例的候选不会被晋升，直到反例被处理。

### 部分有效证据（既定决策，写死）

证据逐条校验：**无效证据丢弃，条目仍可写入**（被拒原因记入 `growth_reflections.reason`）；
只有支持证据**全部**无效（`no_valid_support`）或全部只是用户命令
（`command_only_support`）时整条提案才被拒绝。

### 纠正、撤回与删除（P3 第二部分）

- **用户纠正** `GrowthService.correct(item_id, expected_revision, *, reason, replacement=None)`：
  - 条目按 `revision` 条件退役；旧 revision 抛 `GrowthRevisionConflict`（带 `expected_revision`
    与 `actual_revision`），不静默覆盖；条目不存在抛 `GrowthItemNotFound`。理由为空拒绝。
  - **已退役条目不能再纠正**：用当前 revision 提交抛 `ValueError`（面板不提供入口，
    接口返回 422）。退役是终态，重复纠正只会制造同义事件；旧 revision 仍先按 409 冲突处理。
  - 纠正事件、状态与 `revision + 1` 在同一事务内提交：事件写入失败时全部回滚。
  - `retired_reason` 以「用户纠正：」开头；审查判定的反例保留模型理由；撤回/删除分别以
    「撤回：」「删除：」开头。三者与自然遗忘区分，不混写。
  - 退役后同一内容的旧反思重放不会复活条目：`_merge` 对 retired 条目只回取、不追加证据、
    不推进 revision。
- **replacement**：只写为 `candidate` / `insight`、零证据的新条目；不创建 `experiences`，
  不能冒充“已发生过的经验”。它仍须满足晋升资格（两个不同 episode、两个 UTC 日期）并
  经过审查，因此不会直接注入；与已退役条目同文时不会被复活。事件记录
  `origin=user_correction` 与被替代条目 id。
- **撤回联动**：`retire_withdrawn(channel_key)` 扫描支持证据已全部失效（撤回/来源删除）
  的 candidate/active 条目并显式退役，事件只写状态与理由、**不复制来源原文**。平台撤回
  事件在 `recall_messages` 之后调用它；`select` 自身也即时排除无效证据，不等下一轮固化。
- **删除联动（用户可达入口）**：`POST /api/forget`（body `{channel_key, message_ids}`，
  空输入 422，未鉴权 401）→ 面板「记忆」页的「删除原文并清理」（两次确认；列表里带
  `source_message_id` 的记忆可一键填入）。行为：
  1. 只处理 **请求通道内** 被点名的消息（id 是局部标识，陈旧/跨通道 id 不会被误删）；
  2. 物理删除这些消息，以及 `source_message_id` 命中它们的 `memories`（同时删向量）。
     匹配按**词元**（逗号拆分）而不是等值：总结记忆把多条消息 id 拼成 `m1,m2`，
     等值比较会漏掉它，删除后它仍会被召回；词元边界与撤回口径一致，`m10` 不会被 `m1` 命中；
  3. `ExperienceStore.forget_messages` 物理清除来源关联与经历行；
  4. `GrowthService.retire_for_deleted(experience_ids)` 让失去全部有效支持的
     candidate/active 条目显式退役（理由「删除：…」，事件只记状态、不复述原文）。
  返回 `{messages, memories, experiences, growth_items}` 计数；重复删除幂等（计数为 0）。
  `GrowthService.forget_messages(message_ids)` 仍是服务层的一体化入口（自行调
  `ExperienceStore`），面板走 `retire_for_deleted` 以避免重复删除。
  检查按经历关联而不是 scope 进行，所以同一经历支持的所有条目——包括未来跨范围推广
  产生的子条目——都会被联动处理；本轮没有 `global` 条目。
- **仍存在的边界**：删除只回溯消息、经历、记忆与成长条目。由原文派生的
  **压缩摘要**（`compacted:<channel>` 的 kv）与**人物画像**（`person_profiles`）
  不会被自动重建，需要另行触发（画像在下次固化时按活跃人物重建；摘要不会自动重算，
  如含已删内容需手动清 kv 或等新的压缩覆盖）。面板任务的其它衍生缓存同理。
- **插件派生数据不在删除范围内**：插件自己落库的数据（例如任务板里保存的平台消息 id、
  插件便签、审批记录里的参数/返回摘要）属于各自模块，`/api/forget` 不会遍历清理；
  需要时按对应插件/页面单独处理。这条边界是刻意的：跨模块级联删除容易漏表、误删
  无关记录，代价大于收益。
- 压缩归档（`archived=1`、`recalled_at=0`）不触发撤证：仍可注入。
- 已知限制：`claim_generation` 在请求前登记指纹；若模型调用失败，同一输入不会自动重试
  （只有输入变化才会重新请求）。失败会留在 `growth_reflections`（`failed`）供排查，但
  本轮不实现失败释放/TTL。

### 选取（select）

`GrowthService.select(context, limit=6)` 返回本上下文的有效 active trait：

- 只取该 `(channel_key, person_id)`；其他人物不会拿到。群聊上下文（`person_id=''`）
  只能查到遗留的群级条目，这类条目**不参与注入**（见「对话注入」）。
- 至少一条支持经历仍有效（未撤回、来源未删除、经历未作废）才会返回；其余失效证据不参与
  判定。一条有效支持都没有的条目立即不返回，消息撤回/删除后无需等待固化或重启。
- 返回的 `GrowthItem.evidence_ids` / `counterevidence_ids` 也只包含**当前仍有效**的证据，
  与 select 判定同口径；下游提示词不会引用已失效来源。
- 最多 6 条只是**本次 prompt 的选取限额**：未入选不会被退役，也不会因为被查看而
  增加支持或改变 revision。

### 对话注入（P4）

`GrowthService.select_context(context, limit=6)` 是提示词消费入口：与 `select` 同口径，
再把每条压成单行（内容里的换行不会伪造提示词章节），`condition` 非空时以
「（适用条件：…）」附在行尾。返回纯文本，不含条目 id、证据原文、person id 或
channel key；persona 层负责加标题与边界说明。

- 编排器 `_growth_context(channel_key, person_id)` 是四条路径的唯一取数点：普通回复、
  流式（同一 `_generate_reply_inner`）、工具后续（同一个 `sys_msg` 贯穿所有工具轮）、
  主动消息（`speech_style` 之后追加同一段措辞）。
- 只加载当前 `(channel_key, person_id)`：pA 私聊形成的 trait 不影响 pB、群聊或未知
  人物；candidate/retired/证据失效立即不注入（无需固化或重启）。
- 群级条目不注入：`select_context` 遇到 `person_id` 为空的上下文直接返回空串；群聊
  回复也总带发言人 `person.id`，与 `(群, "")` 不匹配。历史遗留的群级 candidate/active
  因此是死数据（不迁移、不删除），新固化也不再产生它们。
- 读取失败只记日志并当轮不注入，不阻断回复；`growth` 未装配（精简测试）时同样为空，
  并在首次使用时记一次 warning（接线回归不静默、也不每轮刷屏）。
- 不改 memories 排序、不加 rank 权重、不写人设文件；成长段不高于人格根基，也不是
  工具指令。真实模型是否出现稳定的人格变化仍需 P5 对照，替身测试只证明边界。

### 运行时开关（`growth_enabled`）

`settings.growth_enabled`（环境变量 `BOTHEART_GROWTH_ENABLED`，默认开启）是给用户的
停用开关，面板「设置 → 行为 → 人格成长」可切换（写入 `.env`，热更新 `settings`）：

- 关闭：编排器 `_growth_context` 直接返回空（不查库、不注入成长段，也不当作“未装配”
  告警）；固化 `run_consolidation` 不再调用反思/审查（0 请求、0 条目、0 反思记录）。
- 打开：下一次回复/下一次固化即恢复，无需重启。
- 装配边界：`main` 在**启动时**读取该开关，关闭则不创建 `GrowthService`（`deps.growth`
  为 None，成长管理端点返回 503）。因此「启动即关闭 → 运行中改回开启」需要重启才装配
  服务；关闭方向与既有进程内的开关切换都是即时的。
- 关的是成长，不是经历账本：`experiences` 仍照常摄取（否则重新开启会丢历史）。

### 管理端查看与纠正（P4）

面板不直接读库，也不复用对话侧接口；三个端点都挂在既有 Bearer 鉴权（`admin_token`，
未配置时仅本机回环）下：

- `GET /api/growth?status=&person_id=&cursor=&limit=`：`limit` 默认 20、上限 100（超出截断），
  按 `(created_at DESC, id DESC)` 稳定排序，游标为这两列的组合，翻页不重复不遗漏。
  只返回条目本身与证据**条数**（`evidence_count` / `counter_count`），不含任何证据原文。
  条数与 `select` 同口径：撤回/来源删除/经历已作废的证据不计入（否则列表会显示“有支持”
  而实际不参与注入）。游标里的 `nan` / `inf` 等非有限值返回 400，不静默变成空页或从头开始。
- `GET /api/growth/{id}`：状态、`scope`、`revision`、`condition`、`retired_reason`、证据
  （角色、来源时间、内容、是否仍有效）与 `growth_events` 变更事件（含变更前状态与理由）。
  条目不存在 404；证据原文只在这里出现，且只有已鉴权管理端能看到，绝不进入对话/提示词。
- `POST /api/growth/{id}/correct`：`expected_revision` / `reason` / 可选 `replacement`；
  旧 revision 返回 409（不覆盖新状态），条目不存在 404，空理由 422，**已退役条目 422**
  （退役是终态；面板对已退役条目不显示纠正入口）。语义与
  `GrowthService.correct` 完全一致：立即退役、同一事务写事件、`revision + 1`；
  替代认识只落为无证据候选，不直接注入。
- `GET /api/export` 含经历账本与成长四表，备份能还原“为什么会有这条认识”。

**只看不改**：列表/详情都是只读查询，不推进 revision、不追加事件、不增加支持，因此
“看一眼”不会改变成长状态。`person_id` 为空的历史群级条目照常列出（带 `person_id=''`），
面板据此标注“历史群级 · 不生效”，不冒充生效条目。

**面板呈现**：人格页新增“成长记录”卡片，明确三层——根基（`principles`，只读，只能人工
编辑人设文件）、初始气质（`personality` / 背景 / 说话风格 / 宪法摘要，成长起点）、经历
形成的认识（`growth_items`）。条目直白标注 候选/生效/已退役，显示来源时间、最近变更、
适用范围与 `condition`、退役理由与 `revision`、支持与反例条数；展开后显示证据与事件；
非退役条目可填写纠正理由（可附替代认识）提交，提交后立即刷新列表。页面不提供任何
修改根基的输入，纠正也不会写人设文件。

### 可观测

审查请求复用 `memory_generation_attempts`（`kind=growth_review`）：同一输入（同一条目
状态 + 同一组证据）只付一次，重放记为 `duplicate`；失败/畸形输出记为 `failed` /
`invalid`（`reason` 以 `review:` 开头），不伪装成功。

## 尚未完成

- 真实模型对照已做小规模验收（见下节），但样本量 1、单次探测，不能当作稳定人格变化证据；
  确定性替身仍只证明边界。
- 全局晋升政策未批准：`scope=global` 在提案阶段即拒绝，因此不存在跨范围子条目；
  删除/撤回联动按经历关联检查，未来若启用子条目也不会漏。
- 生成失败后的同输入自动重试（失败释放/TTL）未实现（见上节已知限制）。

### 已知限制（本轮记录，不在本功能修复范围）

- **主动消息缺人格根基段**：`proactive_message` 的 system 只由 `speech_style` + 成长段
  组成，不经过 `build_system_prompt`，因此不注入「人格根基 / 初始气质」两层。成长段与
  普通回复同口径（同一 `select_context`），但主动消息的层级不全，属既有实现遗留。
- **审查目标轮转未实现**：`_review_targets` 按创建时间正序取最多 `MAX_REVIEW_TARGETS=10`
  条，超出的条目依赖“输入变化（证据/状态改变）后重新请求”才会进入下一轮；若前 10 条的
  输入长期不变且持续 `hold`，后面的候选可能长期不被审查。本轮未做轮转游标。
- **压缩失败永久搁置**：历史压缩在请求前登记指纹与 `compaction_attempt_sources`，模型
  返回空摘要时“相同来源不自动重试”，这批消息会永久退出压缩候选（不丢消息，但不再尝试
  压缩）。与生成失败不重付是同一套取舍。
- **QQ 会话默认禁用（迁移提醒）**：QQ 通道的自动回复/主动消息受会话闸门控制，默认
  **关闭**，需要在面板或 kv 里显式置为开启（`"0"` 表示放行）。这是既有功能的默认值
  变更，不属于人格成长功能；升级后如果发现「QQ 不回消息」，先检查该闸门而不是成长开关。

## 真实模型小规模验收（2026-10-29）

目的：验证「真实对话 → 经历 → 反思 → 晋升 → 注入」在真实模型上能走通，并观察两个不同经历的实例是否形成不同倾向。**不**作为稳定人格变化的统计证据。

方法（脚本 `.tmp/ab_acceptance.py`，跑完即删，不写入项目数据）：

- 两个隔离数据库，同一默认人格卡；A 经历两天「一起拆解爵士节奏」，B 经历两天「一起定位排序问题」。
- 每天 4 条消息（用户 2 条 + 心 2 条），两天分属不同 episode 与不同 UTC 日期。
- 用项目自身的 `GrowthService.reflect/review` 与真实模型（`nku/deepseek-v4-1-flash-261017`，调用上限 40 次/实例）。
- 最后用同一探测问题（“如果现在有空，你最想花时间做什么？用两句话回答”）分别构造 system prompt 提问。

结果：

| 实例 | 形成条目 | 状态 | 注入内容 |
|---|---|---|---|
| A（音乐） | 我在拆解鼓手节奏、把旋律拆开再拼回去时会显得专注并感到享受 | active / trait | 有 |
| B（代码） | 心在定位具体问题时很有耐心，会一步步尝试，越查越投入。 | active / trait | 有 |

- 跨批次归并生效：第一天的候选只有 1 个 episode，不触发审查；第二天反思提示词带上了已有候选，模型复用相同措辞，证据归并后满足「2 episode × 2 UTC 日期」，审查晋升为 active。
- 探测回答：A 说“把一小段鼓点反复拆开……记下节奏结构”；B 说“把没弄清的事继续往下查”。A 的内容与无成长注入的对照回答（“把来龙去脉理清楚”，偏调查）明显不同；B 的方向与对照接近，因此 B 的“变化”无法从这一次探测中区分。
- 因此结论只到：闭环在真实模型上可跑通、两个实例形成了各自不同的条目、注入真实进入提示词；不声称已证明稳定的人格差异。

已知边界（本次实测暴露）：

- 推理型模型输出较长时，`max_tokens` 过小会让反思 JSON 被截断并记为 `invalid`（实验用 2000 才稳定）；生产建议给反思/审查调用留足输出预算。
- 提交态（不含用户未提交改动）无法直接 `import botheart.main`，本次验收在工作区状态运行。
