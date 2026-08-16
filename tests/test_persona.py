"""人设管理测试：默认人设（心+宪法）、保存读回、system prompt 组装。"""
from botheart.agent.persona import PersonaManager, default_persona
from botheart.schemas.persona import EmotionState, PersonaCard


async def test_default_persona_created(tmp_path):
    pm = PersonaManager(tmp_path / "persona.yaml")
    card = pm.get()
    assert card.name
    assert (tmp_path / "persona.yaml").exists()


def test_default_persona_is_xin_with_constitution():
    card = default_persona()
    assert card.name == "心"
    assert "人格公理" in card.constitution
    assert "真实永远优先于表演" in card.constitution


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
    assert loaded.constitution == card.constitution


def test_system_prompt_injects_constitution():
    pm = PersonaManager.__new__(PersonaManager)
    card = default_persona()
    sp = pm.build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "")
    assert sp.startswith("# Persona Constitution")
    assert "人格公理" in sp
    assert "心" in sp


def test_system_prompt_without_constitution():
    pm = PersonaManager.__new__(PersonaManager)
    card = PersonaCard(name="测试")
    sp = pm.build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "")
    assert not sp.startswith("# Persona Constitution")
    assert "测试" in sp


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

async def test_corrupted_persona_falls_back(tmp_path):
    """人设文件损坏（非法 YAML / 字段类型错）回退默认人设，不抛异常。"""
    pm = PersonaManager(tmp_path / "persona.yaml")
    bad = tmp_path / "persona.yaml"
    bad.write_text("name: [broken\n  rules: 123", encoding="utf-8")  # 非法 YAML
    card = pm.get()
    assert card.name == "心"  # 回退默认


async def test_wrong_type_persona_falls_back(tmp_path):
    """字段类型错（rules 为字符串）也回退默认。"""
    pm = PersonaManager(tmp_path / "persona.yaml")
    bad = tmp_path / "persona.yaml"
    bad.write_text("name: 测试\nrules: 不是列表", encoding="utf-8")
    card = pm.get()
    assert isinstance(card.rules, list)

async def test_atomic_write_no_tmp_leftover(tmp_path):
    """保存人设后无 .tmp 残留，文件内容正确。"""
    pm = PersonaManager(tmp_path / "persona.yaml")
    card = pm.get()
    card.name = "原子芯"
    await pm.save(card)
    assert not (tmp_path / "persona.yaml.tmp").exists()
    loaded = PersonaManager(tmp_path / "persona.yaml").get()
    assert loaded.name == "原子芯"
