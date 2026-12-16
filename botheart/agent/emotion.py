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

# 隐性低落/疲惫表达（中文日常里不直说"难过"但明显低能量）
IMPLICIT_DISTRESS_WORDS = (
    "算了", "好累", "累死", "不想说", "唉", "哎", "没劲", "崩溃", "心态崩",
    "受不了", "好烦", "有点难受", "睡不着", "好孤独", "想一个人静静", "无力",
)
# 反讽/敷衍/冷淡线索（命中时不计正向，给轻微负向与低落提示）
SARCASM_PASSIVE_WORDS = ("呵呵", "行吧", "随便吧", "随便你", "算了吧", "就这样吧")

# 单次观察允许的最大变化幅度（有界变化）
VALENCE_STEP_MAX = 0.25
AROUSAL_STEP_MAX = 0.2
DIM_STEP_MAX = 0.28
# 单次多维情绪关键词的贡献
DIM_PER_WORD = 0.14
# 单个关键词的贡献值（valence/arousal）
VALENCE_PER_WORD = 0.05
AROUSAL_PER_WORD = 0.04
# 用户负面消息时的共情降幅
EMPATHY_DROP = 0.03
# 各维度的基线（bot 默认略带愉悦）
DIM_BASELINE = {"joy": 0.1, "sadness": 0.0, "anger": 0.0, "fear": 0.0, "surprise": 0.0}

# kv 表前缀（无 channel_key 时兼容旧键 emotion_state，有 channel_key 时按会话隔离）
KV_EMOTION_KEY = "emotion_state"

# 常见否定前缀：词前 1~2 字含否定词时跳过该情绪词，避免“不开心/没生气”误加正/负分
_NEGATION_PREFIXES = ("不", "没", "别", "非", "无", "并非", "不算", "未")
# 单字情绪词常见中性复合词排除表，减少子串误命中
_FALSE_COMPOUNDS: dict[str, tuple[str, ...]] = {
    "爱": ("爱好", "可爱", "心爱", "热爱"),
    "快": ("很快", "快递", "尽快", "愉快", "快要", "快到", "快点"),
    "急": ("不急", "紧急", "应急", "急救", "急性"),
    "怕": ("哪怕", "恐怕", "生怕"),
    "烦": ("麻烦", "不烦"),
    "恼": ("苦恼", "电脑"),
    "棒": ("棒球", "接力棒", "荧光棒"),
    "惊": ("惊艳", "惊叹", "吃惊", "震惊"),
    "哭": ("哭笑不得",),
}


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _scan(text: str, words: tuple[str, ...]) -> int:
    """关键词计数：过滤紧邻否定前缀及常见中性复合词误命中。"""
    if not text:
        return 0
    hits = 0
    for w in words:
        compounds = _FALSE_COMPOUNDS.get(w, ())
        start = 0
        matched = False
        while True:
            idx = text.find(w, start)
            if idx < 0:
                break
            start = idx + len(w)
            # 跳过紧邻否定词（如“不开心”“没生气”）
            prefix = text[max(0, idx - 2) : idx]
            if any(prefix.endswith(neg) for neg in _NEGATION_PREFIXES):
                continue
            # 跳过单字词落在中性复合词内的情况（如“可爱”“快递”“麻烦”）
            if compounds:
                win = text[max(0, idx - 2) : idx + len(w) + 2]
                if any(comp in win for comp in compounds):
                    continue
            matched = True
            break
        if matched:
            hits += 1
    return hits


class EmotionEngine:
    """多维情感引擎：关键词观察、时间衰减、按会话隔离持久化。

    db 为可选（core.db.DB）：提供时情绪状态读写 kv 表，跨聊天/重启保持。
    传 channel_key 时按会话隔离（不同人/群的情绪互不串味）；留空时保持旧全局状态兼容。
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
        self._loaded_keys: set[str] = set()
        self.state = self._default_state()
        self._channel_states: dict[str, EmotionState] = {}

    def _default_state(self) -> EmotionState:
        return EmotionState(
            valence=self.base_valence,
            arousal=self.base_arousal,
            joy=DIM_BASELINE["joy"],
            label="平静",
        )

    @staticmethod
    def _kv_key(channel_key: str) -> str:
        return f"{KV_EMOTION_KEY}:{channel_key}" if channel_key else KV_EMOTION_KEY

    def _current(self, channel_key: str = "") -> EmotionState:
        if not channel_key:
            return self.state
        st = self._channel_states.get(channel_key)
        if st is None:
            st = self._default_state()
            self._set_current(st, channel_key)
        else:
            # 维护 LRU 访问顺序
            self._channel_states.pop(channel_key, None)
            self._channel_states[channel_key] = st
        return st

    def _set_current(self, state: EmotionState, channel_key: str = "") -> None:
        if not channel_key:
            self.state = state
        else:
            self._channel_states.pop(channel_key, None)
            self._channel_states[channel_key] = state
            # O(1) LRU 驱逐并同步清理 _loaded_keys，防止超多通道内存无限增长或驱逐后覆写 DB（R8-09）
            while len(self._channel_states) > 512:
                evicted = next(iter(self._channel_states))
                if evicted == channel_key:
                    break
                self._channel_states.pop(evicted, None)
                self._loaded_keys.discard(self._kv_key(evicted))

    # ---------------------------------------------------------------- 持久化

    async def _load(self, channel_key: str = "") -> None:
        """首次使用时从 kv 恢复上次情绪（按 channel_key 隔离持久化；仅读取成功后标记已加载，R8-09）。"""
        kv_key = self._kv_key(channel_key)
        if kv_key in self._loaded_keys:
            return
        if not self.db:
            self._loaded_keys.add(kv_key)
            return
        try:
            row = await self.db.query_one("SELECT value FROM kv WHERE key=?", (kv_key,))
            if row and row.get("value"):
                self._set_current(EmotionState.from_dict(json.loads(row["value"])), channel_key)
            if len(self._loaded_keys) > 1024:
                self._loaded_keys.intersection_update({self._kv_key(k) for k in self._channel_states} | {KV_EMOTION_KEY})
            self._loaded_keys.add(kv_key)
        except Exception:
            log.warning("读取情绪状态失败，使用默认", exc_info=True)

    async def _save(self, channel_key: str = "") -> None:
        """把当前情绪状态写入 kv（跨会话持久化）。"""
        if not self.db:
            return
        kv_key = self._kv_key(channel_key)
        try:
            await self.db.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (kv_key, json.dumps(self._current(channel_key).to_dict(), ensure_ascii=False)),
            )
        except Exception:
            log.warning("保存情绪状态失败", exc_info=True)

    # ---------------------------------------------------------------- 状态

    def decay(self, now: float | None = None, channel_key: str = "") -> None:
        """随时间向基线回归：每 10 分钟 *0.95（两维 + 多维护度）。"""
        now = now or time.time()
        cur_state = self._current(channel_key)
        elapsed_min = max(0.0, (now - cur_state.updated_at) / 60.0) if cur_state.updated_at else 0.0
        factor = 0.95 ** (elapsed_min / 10.0)
        valence = self.base_valence + (cur_state.valence - self.base_valence) * factor
        arousal = self.base_arousal + (cur_state.arousal - self.base_arousal) * factor
        dims = {}
        for key, base in DIM_BASELINE.items():
            cur = getattr(cur_state, key)
            dims[key] = round(_clamp(base + (cur - base) * factor, 0.0, 1.0), 4)
        updated = EmotionState(
            valence=round(_clamp(valence, -1.0, 1.0), 4),
            arousal=round(_clamp(arousal, 0.0, 1.0), 4),
            joy=dims["joy"],
            sadness=dims["sadness"],
            anger=dims["anger"],
            fear=dims["fear"],
            surprise=dims["surprise"],
            updated_at=now,
        )
        updated.label = updated.dominant()
        self._set_current(updated, channel_key)

    async def observe(self, text: str, is_user: bool, channel_key: str = "") -> None:
        """观察一条消息并更新对应会话的情感状态（观察前先衰减，随后持久化）。"""
        await self._load(channel_key)
        now = time.time()
        self.decay(now, channel_key=channel_key)
        s = self._current(channel_key)

        # valence / arousal（沿用两维逻辑 + 隐性低落与反讽线索）
        pos_hits = _scan(text, POSITIVE_WORDS)
        neg_hits = _scan(text, NEGATIVE_WORDS)
        distress_hits = _scan(text, IMPLICIT_DISTRESS_WORDS)
        sarcasm_hits = _scan(text, SARCASM_PASSIVE_WORDS)
        stripped = (text or "").strip()
        short_ellipsis = (
            len(stripped) <= 12
            and ("..." in stripped or "……" in stripped)
            and pos_hits == 0
        )
        # 反讽/冷淡词命中时抑制正面词误判（如“呵呵太棒了”“行吧开心”）
        effective_pos = 0 if sarcasm_hits > 0 else pos_hits
        effective_neg = neg_hits + distress_hits + sarcasm_hits
        d_valence = VALENCE_PER_WORD * (effective_pos - effective_neg)
        d_arousal = AROUSAL_PER_WORD * _scan(text, EXCITED_WORDS)
        if distress_hits > 0 or short_ellipsis:
            d_valence -= 0.03
            d_arousal -= 0.03
        if is_user and effective_neg > 0:
            d_valence -= EMPATHY_DROP  # 用户负面/隐性低落时共情

        # 多维护度（每维度单次步长上限 DIM_STEP_MAX，防堆词瞬间打满 1.0）
        joy_hits = 0 if sarcasm_hits > 0 else _scan(text, JOY_WORDS)
        sad_hits = _scan(text, SAD_WORDS) + distress_hits + (1 if short_ellipsis else 0)
        updated = EmotionState(
            valence=_clamp(s.valence + _clamp(d_valence, -VALENCE_STEP_MAX, VALENCE_STEP_MAX), -1.0, 1.0),
            arousal=_clamp(s.arousal + _clamp(d_arousal, -AROUSAL_STEP_MAX, AROUSAL_STEP_MAX), 0.0, 1.0),
            joy=_clamp(s.joy + min(DIM_STEP_MAX, DIM_PER_WORD * joy_hits), 0.0, 1.0),
            sadness=_clamp(s.sadness + min(DIM_STEP_MAX, DIM_PER_WORD * sad_hits), 0.0, 1.0),
            anger=_clamp(s.anger + min(DIM_STEP_MAX, DIM_PER_WORD * _scan(text, ANGER_WORDS)), 0.0, 1.0),
            fear=_clamp(s.fear + min(DIM_STEP_MAX, DIM_PER_WORD * _scan(text, FEAR_WORDS)), 0.0, 1.0),
            surprise=_clamp(s.surprise + min(DIM_STEP_MAX, DIM_PER_WORD * _scan(text, SURPRISE_WORDS)), 0.0, 1.0),
            updated_at=now,
        )
        updated.label = updated.dominant()
        self._set_current(updated, channel_key)
        log.debug("情感更新(%s): %s", channel_key or "default", updated.describe())
        await self._save(channel_key)

    def get_state(self, channel_key: str = "") -> EmotionState:
        """返回对应会话的当前情感状态；若距上次更新超过 60s 自动衰减。"""
        st = self._current(channel_key)
        now = time.time()
        if st.updated_at and now - st.updated_at >= 60.0:
            self.decay(now, channel_key=channel_key)
            st = self._current(channel_key)
        return st

    def describe(self, channel_key: str = "") -> str:
        """情感状态的中文描述（用于注入 prompt）。"""
        return self.get_state(channel_key).describe()
