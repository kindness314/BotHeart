# 人格成长：经历账本语义

本文件记录经历账本（experiences）的实际实现语义。当前只交付「经历模型、幂等摄取与
撤回语义」（P1 第 2 步）：账本已建表并可从 `messages` 摄取，尚未接入编排器的常规
对话路径、反思与成长状态机，因此**不能据此认为成长功能已可用**。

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

## 尚未完成

接入正常/主动对话、工具结果登记、反思与成长倾向（后续任务）。在该路径完成前，
经历账本只是可查询的数据，不影响对话。
