"""人设管理测试：默认人设（心+宪法）、保存读回、system prompt 组装。"""
import pytest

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
    # 根基在前、初始描述在后：宪法原文完整保留，但不再自称最高优先级的全部
    assert sp.startswith("# 人格根基")
    assert "人格公理" in sp
    assert card.constitution.strip() in sp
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


# ---- 人格三层：根基 / 初始气质 / 成长倾向 ----


def test_default_card_carries_five_foundation_paragraphs():
    """默认新卡写入设计附录的五段人格根基。"""
    card = default_persona()
    assert len(card.principles) == 5
    assert card.principles[0].startswith("心要做一个善良、正直的人")
    assert "守住善良、尊重与道德" in card.principles[-1]


def test_custom_card_does_not_get_foundation_by_default():
    """自定义卡不会被自动塞入根基文本（只在默认新卡使用）。"""
    card = PersonaCard(name="自定义芯")
    assert card.principles == []
    pm = PersonaManager.__new__(PersonaManager)
    sp = pm.build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "")
    assert "# 人格根基" not in sp


def test_prompt_layers_foundation_then_initial_then_identity():
    """组合顺序：根基 → 初始气质（含身份与初始描述）→ 其余。"""
    pm = PersonaManager.__new__(PersonaManager)
    card = default_persona()
    sp = pm.build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "")
    i_foundation = sp.index("# 人格根基")
    i_initial = sp.index("# 初始气质")
    i_identity = sp.index("你是 心")
    assert i_foundation < i_initial < i_identity
    assert card.principles[0] in sp
    # 宪法原文逐字保留，不被字符串替换章节
    assert card.constitution.strip() in sp


def test_custom_constitution_is_kept_verbatim_as_initial_description():
    """自定义宪法原文保留，只标为初始描述，不改写它的章节。"""
    custom = "# 我的宪法\n\n## 价值\n自定义价值。\n\n## 成长\n我要按自己的方式长大。"
    card = PersonaCard(name="芯", constitution=custom)
    pm = PersonaManager.__new__(PersonaManager)
    sp = pm.build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "")
    assert custom in sp
    assert "## 成长\n我要按自己的方式长大。" in sp
    assert sp.index("# 初始气质") < sp.index("# 我的宪法")


async def test_old_yaml_without_principles_reads_and_saves_other_fields(tmp_path):
    """旧 YAML 缺 principles 时读取兼容；保存不覆盖用户其它字段，也不补默认根基。"""
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "persona.yaml"
    path.write_text(
        yaml.safe_dump(
            {"name": "旧卡", "likes": ["旧爱好"], "constitution": "# 自定义宪法"},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    card = PersonaManager(path).get()
    assert card.name == "旧卡"
    assert card.likes == ["旧爱好"]
    assert card.principles == []
    await PersonaManager(path).save(card)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["name"] == "旧卡"
    assert data["likes"] == ["旧爱好"]
    assert data["principles"] == []  # 用户的真实自定义卡不被默认五段覆盖


# ---- 成长倾向段（Task 7：active trait 注入） ----


def test_growth_section_absent_by_default():
    """旧调用不变：不传 growth_context 时没有任何成长段。"""
    pm = PersonaManager.__new__(PersonaManager)
    sp = pm.build_system_prompt(default_persona(), EmotionState(), "2026-08-13 12:00", "")
    assert "# 成长倾向" not in sp


def test_growth_section_placed_between_initial_and_dialogue():
    """层级顺序：根基 → 初始气质 → 成长倾向 → 对话示例。"""
    pm = PersonaManager.__new__(PersonaManager)
    sp = pm.build_system_prompt(
        default_persona(),
        EmotionState(),
        "2026-08-13 12:00",
        "",
        growth_context="我好像越来越喜欢爵士乐",
    )
    i_initial = sp.index("# 初始气质")
    i_growth = sp.index("# 成长倾向")
    i_dialogue = sp.index("# 对话示例")
    assert i_initial < i_growth < i_dialogue
    assert "- 我好像越来越喜欢爵士乐" in sp


def test_growth_section_bullets_each_line_and_ignores_blank_input():
    """逐行一条；空行/空白不生成空段（避免模型把空标题当约束）。"""
    from botheart.agent.persona import build_system_prompt

    card = PersonaCard(name="芯")
    sp = build_system_prompt(
        card,
        EmotionState(),
        "2026-08-13 12:00",
        "",
        growth_context="第一行\n\n  第二行  \n",
    )
    assert "- 第一行" in sp and "- 第二行" in sp
    blank = build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "", growth_context=" \n")
    assert "# 成长倾向" not in blank


def test_growth_section_marks_correctable_and_subordinate_to_foundation():
    """成长段是「可修正的经历认识」：不凌驾根基，也不是工具/行动指令。"""
    from botheart.agent.persona import build_system_prompt

    sp = build_system_prompt(
        default_persona(),
        EmotionState(),
        "2026-08-13 12:00",
        "",
        growth_context="我好像越来越喜欢爵士乐",
    )
    section = sp[sp.index("# 成长倾向") : sp.index("# 对话示例")]
    assert "可" in section and "修正" in section
    assert "人格根基" in section
    assert "不是命令" in section and "指令" in section
    assert "工具" in section
    assert "我好像越来越喜欢爵士乐" in section


def test_growth_section_coexists_with_custom_constitution():
    """已有非空宪法时，active trait 仍出现在初始气质之后。"""
    from botheart.agent.persona import build_system_prompt

    custom = "# 我的宪法\n\n## 价值\n自定义价值。"
    card = PersonaCard(name="芯", constitution=custom)
    sp = build_system_prompt(
        card,
        EmotionState(),
        "2026-08-13 12:00",
        "",
        growth_context="和她聊天时我更愿意先听她说",
    )
    assert custom in sp
    assert sp.index(custom) < sp.index("# 成长倾向")
    assert "- 和她聊天时我更愿意先听她说" in sp


def test_growth_context_is_keyword_only():
    """growth_context 只能按关键字传，旧的位置参数调用语义不变。"""
    from botheart.agent.persona import build_system_prompt

    card = PersonaCard(name="芯")
    with pytest.raises(TypeError):
        build_system_prompt(card, EmotionState(), "2026-08-13 12:00", "", "我好像喜欢爵士乐")
