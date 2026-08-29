"""情感引擎：多维基本情绪（喜悦/悲伤/愤怒/焦虑/惊喜）+ valence/arousal + 跨会话持久化。

关键词情感打分驱动多维状态与两维情绪，随时间衰减回归基线；
注入数据库（可选）时情绪状态跨聊天/重启保持。
"""
from __future__ import annotations

import json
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

# 多维情绪关键词（主维度驱动）
JOY_WORDS = ("开心", "哈哈", "喜欢", "爱", "太好了", "嘿嘿", "棒", "高兴")
SAD_WORDS = ("难过", "伤心", "哭", "失望", "低落", "想哭", "悲伤", "心酸")
ANGER_WORDS = ("生气", "气死", "讨厌", "烦", "愤怒", "恼", "火大")
FEAR_WORDS = ("担心", "焦虑", "紧张", "害怕", "怕", "慌")
SURPRISE_WORDS = ("哇", "惊", "天哪", "竟然", "没想到", "惊喜")

# 单次观察允许的最大变化幅度（有界变化）
VALENCE_STEP_MAX = 0.25
AROUSAL_STEP_MAX = 0.2
# 单次多维情绪关键词的贡献
DIM_PER_WORD = 0.14
# 单个关键词的贡献值（valence/arousal）
VALENCE_PER_WORD = 0.05
AROUSAL_PER_WORD = 0.04
# 用户负面消息时的共情降幅
EMPATHY_DROP = 0.03
# 各维度的基线（bot 默认略带愉悦）
DIM_BASELINE = {"joy": 0.1, "sadness": 0.0, "anger": 0.0, "fear": 0.0, "surprise": 0.0}

# k 保存到 kv 表的键
KV_EMOTION_KEY = "emotion_state"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _scan(text: str, words: tuple[str, ...]) -> int:
    return sum(1 for w in words if w in text)


class EmotionEngine:
    """多维情感引擎：关键词观察、时间衰减、可跨会话持久化。

    db 为可选（core.db.DB）：提供时情绪状态读写 kv 表，跨聊天/重启保持。
    """

    def __init__(
        self,
        base_valence: float = 0.2,
        base_arousal: float = 0.3,
        db=None,
    ) -> None:
        self.base_valence = base_valence
        self.base_arousal = base_arousal
        self.db = db
        self._loaded = False
        self.state = EmotionState(
            valence=base_valence,
            arousal=base_arousal,
            joy=DIM_BASELINE["joy"],
            label="平静",
        )

    # ---------------------------------------------------------------- 持久化

    async def _load(self) -> None:
        """首次使用时从 kv 恢复上次情绪（跨会话记忆）。"""
        if self._loaded:
            return
        self._loaded = True
        if not self.db:
            return
        try:
            row = await self.db.query_one("SELECT value FROM kv WHERE key=?", (KV_EMOTION_KEY,))
            if row and row.get("value"):
                self.state = EmotionState.from_dict(json.loads(row["value"]))
        except Exception:
            log.warning("读取情绪状态失败，使用默认", exc_info=True)

    async def _save(self) -> None:
        """把当前情绪状态写入 kv（跨会话持久化）。"""
        if not self.db:
            return
        try:
            await self.db.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (KV_EMOTION_KEY, json.dumps(self.state.to_dict(), ensure_ascii=False)),
            )
        except Exception:
            log.warning("保存情绪状态失败", exc_info=True)

    # ---------------------------------------------------------------- 状态

    def decay(self, now: float | None = None) -> None:
        """随时间向基线回归：每 10 分钟 *0.95（两维 + 多维护度）。"""
        now = now or time.time()
        elapsed_min = max(0.0, (now - self.state.updated_at) / 60.0) if self.state.updated_at else 0.0
        factor = 0.95 ** (elapsed_min / 10.0)
        valence = self.base_valence + (self.state.valence - self.base_valence) * factor
        arousal = self.base_arousal + (self.state.arousal - self.base_arousal) * factor
        dims = {}
        for key, base in DIM_BASELINE.items():
            cur = getattr(self.state, key)
            dims[key] = round(_clamp(base + (cur - base) * factor, 0.0, 1.0), 4)
        self.state = EmotionState(
            valence=round(_clamp(valence, -1.0, 1.0), 4),
            arousal=round(_clamp(arousal, 0.0, 1.0), 4),
            joy=dims["joy"],
            sadness=dims["sadness"],
            anger=dims["anger"],
            fear=dims["fear"],
            surprise=dims["surprise"],
            updated_at=now,
        )
        self.state.label = self.state.dominant()

    async def observe(self, text: str, is_user: bool) -> None:
        """观察一条消息并更新情感状态（观察前先衰减，随后持久化）。"""
        await self._load()
        now = time.time()
        self.decay(now)
        s = self.state

        # valence / arousal（沿用两维逻辑）
        d_valence = VALENCE_PER_WORD * (_scan(text, POSITIVE_WORDS) - _scan(text, NEGATIVE_WORDS))
        d_arousal = AROUSAL_PER_WORD * _scan(text, EXCITED_WORDS)
        if is_user and _scan(text, NEGATIVE_WORDS) > 0:
            d_valence -= EMPATHY_DROP  # 用户负面时共情

        # 多维护度
        self.state = EmotionState(
            valence=_clamp(s.valence + _clamp(d_valence, -VALENCE_STEP_MAX, VALENCE_STEP_MAX), -1.0, 1.0),
            arousal=_clamp(s.arousal + _clamp(d_arousal, -AROUSAL_STEP_MAX, AROUSAL_STEP_MAX), 0.0, 1.0),
            joy=_clamp(s.joy + DIM_PER_WORD * _scan(text, JOY_WORDS), 0.0, 1.0),
            sadness=_clamp(s.sadness + DIM_PER_WORD * _scan(text, SAD_WORDS), 0.0, 1.0),
            anger=_clamp(s.anger + DIM_PER_WORD * _scan(text, ANGER_WORDS), 0.0, 1.0),
            fear=_clamp(s.fear + DIM_PER_WORD * _scan(text, FEAR_WORDS), 0.0, 1.0),
            surprise=_clamp(s.surprise + DIM_PER_WORD * _scan(text, SURPRISE_WORDS), 0.0, 1.0),
            updated_at=now,
        )
        self.state.label = self.state.dominant()
        log.debug("情感更新: %s", self.describe())
        await self._save()

    def get_state(self) -> EmotionState:
        """返回当前情感状态。"""
        return self.state

    def describe(self) -> str:
        """情感状态的中文描述（用于注入 prompt）。"""
        return self.state.describe()
