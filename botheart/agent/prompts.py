"""人设 / 总结 / 主动对话的 prompt 模板。

注意：`botheart.agent.orchestrator` 会从本模块导入 `INITIATOR_PROMPT`，请勿改动该名称。
"""
from __future__ import annotations

# 系统提示词模板（三层人格，优先级从高到低）：
#   人格根基 {foundation}（不变层，永不自动改写）
#   → 初始气质 {initial}（起点描述；自定义宪法原文保留并标为初始描述）
#   → 成长倾向 {growth}（active trait，位置在初始气质之后；空时整段省略）
#   → 对话示例 / 情感状态 / 当前时间 / 记忆注入区。
# `{foundation}`/`{initial}`/`{growth}` 为空时整段省略；`{memory_context}` 非空时按
# 格式 `——相关记忆——\n{memory_context}\n——` 呈现，为空时省略。
SYSTEM_PROMPT_TEMPLATE = """{foundation}{initial}{growth}# 对话示例（仅作语气参照，不要照搬句式）
{dialogue_examples}

# 当前状态
{emotion}

# 当前时间
{now_str}

# 相关记忆
——相关记忆——
{memory_context}
——
"""

# 初始气质的字段版：只在没有自定义宪法时使用；有宪法时宪法原文即初始描述，
# 不再重复注入喜好/习惯/相处/底线，避免同一信息两种表述稀释注意力。
BASICS_TEMPLATE = """
# 喜好
喜欢：{likes}
不喜欢：{dislikes}

# 习惯
{habits}

# 与人的相处
{relationship}

# 底线
{rules}
"""

# 记忆区为空时,格式化结果中会出现的整段文本(用于剔除)。
_EMPTY_MEMORY_SECTION = "\n# 相关记忆\n——相关记忆——\n\n——"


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
