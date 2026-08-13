"""模块 D：人设 / 情感 / 主动对话。"""
from botheart.agent.emotion import EmotionEngine
from botheart.agent.initiator import Initiator
from botheart.agent.persona import PersonaManager, build_system_prompt

__all__ = ["PersonaManager", "EmotionEngine", "Initiator", "build_system_prompt"]
