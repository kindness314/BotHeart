"""人设 / 总结 / 主动对话的 prompt 模板。

注意：`botheart.agent.orchestrator` 会从本模块导入 `INITIATOR_PROMPT`，请勿改动该名称。
"""
from __future__ import annotations

# 系统提示词模板:人格宪法(最高优先级)→ 身份 → {basics}(喜好/习惯/相处/底线,宪法非空时
# 整段省略避免重复)→ 对话示例 / 情感状态 / 当前时间 / 记忆注入区。
# `{constitution}` 为人格宪法占位(空时省略);`{memory_context}` 为记忆注入占位,
# 非空时按格式 `——相关记忆——\n{memory_context}\n——` 呈现,为空时省略。
SYSTEM_PROMPT_TEMPLATE = """{constitution}你是 {name}{avatar_emoji}，{gender}性，{age} 岁。
{basics}
# 对话示例（仅作语气参照，不要照搬句式）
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

# 宪法未提供时,{basics} 展开为基础设定段;宪法提供时置空(宪法已涵盖,避免双重表述稀释注意力)。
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
