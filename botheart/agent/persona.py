"""人设管理：读写人设卡（yaml），组合 system prompt。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from botheart.agent.prompts import SYSTEM_PROMPT_TEMPLATE, _EMPTY_MEMORY_SECTION
from botheart.logging import get_logger
from botheart.schemas import EmotionState, PersonaCard

log = get_logger(__name__)


def default_persona() -> PersonaCard:
    """默认人设卡（与 data/persona.yaml 的模板内容一致）。"""
    return PersonaCard()


def _fmt_list(items: list[str], sep: str = "、") -> str:
    """列表转中文顿号分隔文本。"""
    return sep.join(str(x) for x in items) if items else "（无）"


def _fmt_rules(rules: list[str]) -> str:
    """规则列表转编号文本。"""
    return "\n".join(f"{i}. {r}" for i, r in enumerate(rules, 1))


def _fmt_dialogue(examples: list[Any]) -> str:
    """对话示例转多行文本。"""
    if not examples:
        return "（暂无）"
    lines = []
    for ex in examples:
        lines.append(f"主人：{ex.user}")
        lines.append(f"你：{ex.bot}")
    return "\n".join(lines)


def build_system_prompt(
    card: PersonaCard,
    emotion: EmotionState,
    now_str: str,
    memory_context: str = "",
) -> str:
    """组合人设、情感、时间与记忆，输出完整 system prompt 文本。

    memory_context 非空时按 `——相关记忆——\n{memory_context}\n——` 注入，为空则整段省略。
    """
    prompt = SYSTEM_PROMPT_TEMPLATE.format(
        name=card.name,
        avatar_emoji=card.avatar_emoji,
        gender=card.gender,
        age=card.age,
        background=card.background,
        personality=_fmt_list(card.personality),
        speech_style=card.speech_style,
        likes=_fmt_list(card.likes),
        dislikes=_fmt_list(card.dislikes),
        habits=_fmt_list(card.habits, "；"),
        relationship=card.relationship,
        dialogue_examples=_fmt_dialogue(card.dialogue_examples),
        emotion=emotion.describe(),
        now_str=now_str,
        rules=_fmt_rules(card.rules),
        memory_context=memory_context,
    )
    if not memory_context or not memory_context.strip():
        prompt = prompt.replace(_EMPTY_MEMORY_SECTION, "")
    return prompt.rstrip() + "\n"


class PersonaManager:
    """人设卡管理。

    - 文件不存在时写入默认人设卡；
    - get() 每次从文件读取，支持外部热编辑；
    - build_system_prompt 组合完整 system prompt。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._write(default_persona())
            log.info("默认人设已写入: %s", self.path)

    def _write(self, card: PersonaCard) -> None:
        """序列化写回 yaml 文件（allow_unicode 保留中文）。"""
        with open(self.path, "w", encoding="utf-8") as f:
            yaml.safe_dump(card.model_dump(), f, allow_unicode=True, sort_keys=False)

    def get(self) -> PersonaCard:
        """从文件读取当前人设卡（每次读，支持热编辑）。"""
        if not self.path.exists():
            log.warning("人设文件不存在，使用默认人设: %s", self.path)
            return default_persona()
        with open(self.path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return PersonaCard.model_validate(data)

    async def save(self, card: PersonaCard) -> None:
        """写回人设文件（await 形式，供 Web 面板等调用）。"""
        self._write(card)
        log.info("人设已保存: %s", self.path)

    def build_system_prompt(
        self,
        card: PersonaCard,
        emotion: EmotionState,
        now_str: str,
        memory_context: str = "",
    ) -> str:
        """组合 system prompt（委托模块级函数）。"""
        return build_system_prompt(card, emotion, now_str, memory_context)
