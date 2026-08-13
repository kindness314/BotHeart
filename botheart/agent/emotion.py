"""情感引擎：关键词情感打分 + 时间衰减回归基线。"""
from __future__ import annotations

import time

from botheart.logging import get_logger
from botheart.schemas import EmotionState

log = get_logger(__name__)

# 正向关键词
POSITIVE_WORDS = ("开心", "哈哈", "喜欢", "爱", "太好了", "谢谢", "棒", "嘿嘿")
# 负向关键词
NEGATIVE_WORDS = ("难过", "生气", "烦", "讨厌", "伤心", "哭", "失望", "气死")
# 兴奋关键词
EXCITED_WORDS = ("哈哈", "激动", "惊", "哇", "急", "快", "天哪")

# 单次观察允许的最大变化幅度（有界变化）
VALENCE_STEP_MAX = 0.25
AROUSAL_STEP_MAX = 0.2
# 单个关键词的贡献值
VALENCE_PER_WORD = 0.05
AROUSAL_PER_WORD = 0.04
# 用户负面消息时的共情降幅
EMPATHY_DROP = 0.03


def _label_of(valence: float, arousal: float) -> str:
    """由 valence/arousal 推断中文情绪标签。"""
    if valence <= -0.35 and arousal >= 0.5:
        return "生气"
    if valence <= -0.35:
        return "低落"
    if valence >= 0.35 and arousal >= 0.5:
        return "开心"
    if valence >= 0.35:
        return "愉悦"
    if arousal >= 0.6:
        return "兴奋"
    return "平静"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class EmotionEngine:
    """基于关键词的情感引擎。

    情感状态用 (valence, arousal) 描述，随时间向基线 (base_valence, base_arousal)
    回归（每 10 分钟 *0.95），观察消息时按关键词打分并保证变化幅度有界。
    """

    def __init__(self, base_valence: float = 0.2, base_arousal: float = 0.3) -> None:
        self.base_valence = base_valence
        self.base_arousal = base_arousal
        self.state = EmotionState(
            valence=base_valence,
            arousal=base_arousal,
            label=_label_of(base_valence, base_arousal),
            updated_at=time.time(),
        )

    def decay(self, now: float | None = None) -> None:
        """随时间向基线回归：每 10 分钟 *0.95。"""
        now = time.time() if now is None else now
        elapsed_min = max(0.0, (now - self.state.updated_at) / 60.0)
        factor = 0.95 ** (elapsed_min / 10.0)
        valence = self.base_valence + (self.state.valence - self.base_valence) * factor
        arousal = self.base_arousal + (self.state.arousal - self.base_arousal) * factor
        self.state = EmotionState(
            valence=round(_clamp(valence, -1.0, 1.0), 4),
            arousal=round(_clamp(arousal, 0.0, 1.0), 4),
            label=_label_of(valence, arousal),
            updated_at=now,
        )

    async def observe(self, text: str, is_user: bool) -> None:
        """观察一条消息并更新情感状态（观察前先衰减）。

        - 正向关键词提升 valence、负向关键词降低 valence、兴奋关键词提升 arousal；
        - 变化幅度有界（valence 单次 ∓0.25 内，arousal 单次 ±0.2 内）；
        - 用户负面消息 → bot 情绪略降（共情）。
        """
        self.decay()
        text = text or ""
        d_valence = 0.0
        d_arousal = 0.0
        for word in POSITIVE_WORDS:
            if word in text:
                d_valence += VALENCE_PER_WORD
        for word in NEGATIVE_WORDS:
            if word in text:
                d_valence -= VALENCE_PER_WORD
        for word in EXCITED_WORDS:
            if word in text:
                d_arousal += AROUSAL_PER_WORD
        if is_user and any(word in text for word in NEGATIVE_WORDS):
            d_valence -= EMPATHY_DROP  # 共情：用户的负面情绪也会感染 bot
        # 有界变化
        d_valence = _clamp(d_valence, -VALENCE_STEP_MAX, VALENCE_STEP_MAX)
        d_arousal = _clamp(d_arousal, -AROUSAL_STEP_MAX, AROUSAL_STEP_MAX)
        valence = _clamp(self.state.valence + d_valence, -1.0, 1.0)
        arousal = _clamp(self.state.arousal + d_arousal, 0.0, 1.0)
        self.state = EmotionState(
            valence=round(valence, 4),
            arousal=round(arousal, 4),
            label=_label_of(valence, arousal),
            updated_at=time.time(),
        )
        log.debug("情感更新: %s", self.describe())

    def get_state(self) -> EmotionState:
        """返回当前情感状态。"""
        return self.state

    def describe(self) -> str:
        """情感状态的中文描述（用于注入 prompt）。"""
        return self.state.describe()
