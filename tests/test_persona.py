"""人设管理测试：默认模板生成、保存读回、system prompt 组装。"""
from botheart.agent.persona import PersonaManager
from botheart.schemas.persona import EmotionState, PersonaCard


async def test_default_persona_created(tmp_path):
    pm = PersonaManager(tmp_path / "persona.yaml")
    card = pm.get()
    assert card.name
    assert (tmp_path / "persona.yaml").exists()


async def test_save_roundtrip(tmp_path):
    pm = PersonaManager(tmp_path / "persona.yaml")
    card = pm.get()
    card.name = "测试芯"
    card.personality = ["独立", "机灵"]
    await pm.save(card)
    pm2 = PersonaManager(tmp_path / "persona.yaml")
    loaded = pm2.get()
    assert loaded.name == "测试芯"
    assert loaded.personality == ["独立", "机灵"]


def test_system_prompt_contains_identity():
    pm = PersonaManager.__new__(PersonaManager)
    card = PersonaCard(name="小芯", speech_style="口语化")
    emo = EmotionState()
    sp = pm.build_system_prompt(card, emo, "2026-08-13 12:00", "记忆片段")
    assert "小芯" in sp
    assert "记忆片段" in sp
    assert "2026-08-13" in sp


def test_system_prompt_empty_memory():
    pm = PersonaManager.__new__(PersonaManager)
    card = PersonaCard(name="小芯")
    sp = pm.build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "")
    assert "记忆片段" not in sp
