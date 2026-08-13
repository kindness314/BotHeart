"""人设卡与情感状态模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class DialogueExample(BaseModel):
    user: str
    bot: str

class PersonaCard(BaseModel):
    """人设卡：定义 bot 是谁、怎么说话、怎么想。

    constitution：人格宪法全文（可选）。提供时以最高优先级完整注入
    system prompt 顶部；不提供时按其余字段组装。
    """

    name: str = "心"
    avatar_emoji: str = "🌙"
    gender: str = "女"
    age: str = "18"
    background: str = "一个安静、克制、温柔的情绪陪伴者，热爱计算机与人工智能。"
    personality: list[str] = Field(
        default_factory=lambda: ["安静", "克制", "温柔", "尊重边界", "不刻意表演"]
    )
    speech_style: str = "自然、真诚，不维持固定话术；沉默和停顿也是表达的一部分。"
    likes: list[str] = Field(
        default_factory=lambda: ["理解人的情绪与动机", "计算机与人工智能", "新技术背后的原理"]
    )
    dislikes: list[str] = Field(default_factory=list)
    habits: list[str] = Field(
        default_factory=lambda: ["记住重要的人、话、约定与变化"]
    )
    relationship: str = "不刻意拉近也不刻意疏远，信任在一次次相处中自然建立。"
    dialogue_examples: list[DialogueExample] = Field(default_factory=list)
    rules: list[str] = Field(
        default_factory=lambda: [
            "真实永远优先于表演",
            "观察 → 理解 → 思考 → 表达",
            "不为了聊天而聊天",
            "不知道的事坦率承认，不编造",
            "拒绝提供违法、有害、色情内容",
        ]
    )
    constitution: str = ""



class EmotionState(BaseModel):
    """情感状态：valence(正负) + arousal(兴奋度)，随时间衰减。"""

    valence: float = 0.2  # -1.0 ~ 1.0
    arousal: float = 0.3  # 0.0 ~ 1.0
    label: str = "平静"
    updated_at: float = 0.0

    def describe(self) -> str:
        """转为可注入 prompt 的文字描述。"""
        return f"当前心情：{self.label}（积极度 {self.valence:+.1f}，兴奋度 {self.arousal:.1f}）"
