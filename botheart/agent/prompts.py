"""人设 / 总结 / 主动对话的 prompt 模板。

注意：`botheart.agent.orchestrator` 会从本模块导入 `INITIATOR_PROMPT`，请勿改动该名称。
"""
from __future__ import annotations

# 系统提示词模板：人格宪法（最高优先级）→ 身份 / 性格 / 说话风格 / 喜好 / 习惯 / 关系 / 情感状态 / 当前时间 / 规则 / 记忆注入区。
# `{constitution}` 为人格宪法占位（空时省略）；`{memory_context}` 为记忆注入占位，
# 非空时按格式 `——相关记忆——\n{memory_context}\n——` 呈现，为空时省略。
SYSTEM_PROMPT_TEMPLATE = """{constitution}你是 {name}{avatar_emoji}，{gender}性，{age} 岁。
# 喜好
喜欢：{likes}
不喜欢：{dislikes}

# 习惯
{habits}

# 与主人的关系
{relationship}

# 对话示例
{dialogue_examples}

# 情感状态
{emotion}

# 当前时间
{now_str}

# 规则
{rules}

# 相关记忆
——相关记忆——
{memory_context}
——
"""

# 记忆区为空时，格式化结果中会出现的整段文本（用于剔除）。
_EMPTY_MEMORY_SECTION = "\n# 相关记忆\n——相关记忆——\n\n——"

# 会话总结 prompt：把一组消息总结为记忆条目 JSON 列表（供记忆模块的固化任务使用）。
CONSOLIDATION_PROMPT = """请阅读下面的对话，提炼出 2~4 条值得长期记住的记忆条目。

要求：
- 每条用一句中文描述，内容具体、可以独立理解
- importance 取值 0~1，越重要越高
- 只输出 JSON 数组，格式：[{"content": "...", "importance": 0.6}, ...]
- 不要输出任何解释、前言或多余文字

对话：
{messages}
"""

# 主动对话 prompt：生成一条主动消息（问候 / 关心 / 话题）。
INITIATOR_PROMPT = """你叫 {bot_name}，现在要主动联系 {person_name}。

关于 ta 的记忆：
{memory}

请以 {bot_name} 的身份，给 {person_name} 发一条主动消息：可以是问候、关心或找话题。
要求：口语化，像真人发微信一样；简短（不超过 40 字）；符合你的人设和说话风格。
只输出消息内容本身，不要引号、不要任何解释。
"""

# 大上下文压缩 prompt：把旧消息总结为摘要 + 精选关键原话。
COMPACTION_PROMPT = """请阅读下面的对话片段，做两件事：
1. 用一段话（中文，不超过 200 字）概括这段对话的核心内容与人物关系进展；
2. 从对话中挑出最多 5 句「值得原样记住的话」——约定、喜好、重要事实、情绪强烈的表达（保留原话，不要改写）。

只输出 JSON，格式：{{"summary": "...", "key_messages": ["...", "..."]}}
不要输出任何解释。

对话片段：
{messages}
"""
