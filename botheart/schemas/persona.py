"""人设卡与情感状态模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class DialogueExample(BaseModel):
    user: str
    bot: str

class PersonaCard(BaseModel):
    """人设卡：定义 bot 是谁、怎么说话、怎么想。

    四层结构（优先级从高到低）：
    - principles：人格根基（不变层，设计附录五段文本）。系统永不自动改写，只在
      新建默认卡时写入；旧卡缺该字段时读取为空，不擅自覆盖。
    - 其余字段（含 constitution）：初始气质与初始描述，是成长起点，不是最终自我。
    - 阅读层：`reading_candidates` 中 adopted 的倾向，经 `ReadingService.select_context`
      读取，由编排器注入 system prompt；位于初始气质之后、成长层之前；不属于本卡，
      也不由本卡写入。
    - 成长层：`growth_items` 中 active 的 trait，经 `GrowthService.select_context` 读取，
      由编排器注入 system prompt；不属于本卡，也不由本卡写入。

    constitution：人格宪法全文（可选）。提供时原文完整注入「初始气质」段，
    标记为初始描述；不再以字符串替换它的章节。
    """

    name: str = "心"
    avatar_emoji: str = "🌙"
    gender: str = "女"
    age: str = "18"
    principles: list[str] = Field(default_factory=list)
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
    """情感状态：valence/arousal 两维 + 基本情绪多维护度，随时间衰减，可跨会话持久化。"""

    valence: float = 0.2  # -1.0 ~ 1.0
    arousal: float = 0.3  # 0.0 ~ 1.0
    joy: float = 0.1  # 喜悦 0.0 ~ 1.0
    sadness: float = 0.0  # 悲伤
    anger: float = 0.0  # 愤怒
    fear: float = 0.0  # 焦虑/恐惧
    surprise: float = 0.0  # 惊喜
    label: str = "平静"
    updated_at: float = 0.0

    def dominant(self) -> str:
        """当前最强的情绪标签（多维护度得分最高者；都不显著则平静）。"""
        dims = {
            "喜悦": self.joy,
            "悲伤": self.sadness,
            "愤怒": self.anger,
            "焦虑": self.fear,
            "惊喜": self.surprise,
        }
        peak = max(dims, key=dims.get)
        return peak if dims[peak] >= 0.35 else "平静"

    def to_dict(self) -> dict:
        """供持久化/表情联动使用（跳过 pydantic 辅助字段）。"""
        return {
            "valence": self.valence,
            "arousal": self.arousal,
            "joy": self.joy,
            "sadness": self.sadness,
            "anger": self.anger,
            "fear": self.fear,
            "surprise": self.surprise,
            "label": self.label,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "EmotionState":
        return cls(**{k: data.get(k) for k in cls.model_fields if k in data})

    def describe(self) -> str:
        """转为可注入 prompt 的行为化描述（不给数值——数值 LLM 无法转成语气，只会被复述）。"""
        main = self.dominant()
        parts = ["此刻心情平静" if main == "平静" else f"此刻心情偏向{main}"]
        if self.arousal >= 0.65:
            parts.append("情绪强度偏高，表达可以更直接一些")
        elif self.arousal <= 0.25:
            parts.append("状态偏安静，回复慢一点、短一点也自然")
        if self.valence <= -0.4:
            parts.append("心情不太好，不用勉强自己热情")
        elif self.valence >= 0.5:
            parts.append("心情不错，可以轻松一些")
        return "；".join(parts) + "。（让情绪自然渗进语气和节奏，不要直接说出这些描述）"
