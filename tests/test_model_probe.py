"""模型自检与自动适配测试（端点模型列表/探测全部打桩，不发真实请求）。"""
from types import SimpleNamespace

import botheart.core.model_probe as mp


def _settings(chat="old", think="old", vision="old-v"):
    return SimpleNamespace(
        llm_base_url="http://endpoint/v1",
        llm_api_key="sk-test",
        llm_chat_model=chat,
        llm_think_model=think,
        vision_model=vision,
        llm_timeout_s=5,
    )


def _stub(monkeypatch, models, ok_models, vision_ok=()):
    async def fake_list(base, key, timeout=15.0):
        return models

    async def fake_works(base, key, model, timeout=30.0):
        return model in ok_models

    async def fake_vision(base, key, model, timeout=45.0):
        return model in vision_ok

    monkeypatch.setattr(mp, "list_models", fake_list)
    monkeypatch.setattr(mp, "model_works", fake_works)
    monkeypatch.setattr(mp, "vision_works", fake_vision)


def test_choose_fallback_prefers_same_family_then_fast():
    """同族优先，其次小快模型；视觉只从支持图片的模型里选。"""
    models = [
        {"id": "other-pro", "image": False},
        {"id": "deepseek-v4-pro", "image": False},
        {"id": "deepseek-flash", "image": True},
        {"id": "zz-image", "image": True},
    ]
    assert mp.choose_fallback(models, False, "deepseek/old") == "deepseek-flash"
    assert mp.choose_fallback(models, True, "deepseek/old") == "deepseek-flash"
    assert mp.choose_fallback([], False, "x") == ""
    assert mp.choose_fallback([{"id": "text", "image": False}], True, "x") == ""


async def test_probe_keeps_valid_config(monkeypatch):
    """配置本身可用：不改动、无告警。"""
    _stub(monkeypatch, [{"id": "old", "image": True}], {"old"}, {"old-v"})
    s = _settings()
    report = await mp.probe_and_apply(s)
    assert (s.llm_chat_model, s.llm_think_model, s.vision_model) == ("old", "old", "old-v")
    assert report["warnings"] == []
    assert report["endpoint_ok"] is True
    assert all(r["ok"] for r in report["roles"].values() if r["configured"])


async def test_probe_switches_unavailable_models(monkeypatch):
    """旧模型名失效：自动切到端点上可用模型（视觉要求支持图片）。"""
    models = [{"id": "new-flash", "image": True}, {"id": "new-pro", "image": False}]
    _stub(monkeypatch, models, {"new-flash", "new-pro"}, {"new-flash"})
    s = _settings()
    report = await mp.probe_and_apply(s)
    assert s.llm_chat_model == "new-flash"  # 同族优先 + flash 优先
    assert s.llm_think_model == "new-flash"
    assert s.vision_model == "new-flash"
    joined = " ".join(report["warnings"])
    assert "chat" in joined and "vision" in joined
    assert report["roles"]["vision"]["reason"].startswith("原模型")


async def test_probe_disables_vision_without_image_model(monkeypatch):
    """端点没有任何支持图片的模型：关闭视觉（调用方回退 OCR），文本模型照常适配。"""
    models = [{"id": "text-only", "image": False}]
    _stub(monkeypatch, models, {"text-only"}, set())
    s = _settings()
    report = await mp.probe_and_apply(s)
    assert s.llm_chat_model == "text-only"
    assert s.vision_model == ""
    assert report["roles"]["vision"]["ok"] is False
    assert "OCR" in report["roles"]["vision"]["reason"]


async def test_probe_persists_adapted_models(monkeypatch, tmp_path):
    """自动适配结果回写 .env：下次启动直接读对的值，不用再猜。"""
    env = tmp_path / ".env"
    env.write_text(
        "BOTHEART_LLM_CHAT_MODEL=old\nBOTHEART_VISION_MODEL=group/free-ds\n# 注释保留\n",
        encoding="utf-8",
    )
    _stub(monkeypatch, [{"id": "new-flash", "image": True}], {"new-flash"}, {"new-flash"})
    s = _settings(vision="group/free-ds")
    await mp.probe_and_apply(s, env_path=str(env))
    text = env.read_text(encoding="utf-8")
    assert "BOTHEART_LLM_CHAT_MODEL=new-flash" in text
    assert "BOTHEART_LLM_THINK_MODEL=new-flash" in text
    assert "BOTHEART_VISION_MODEL=new-flash" in text
    assert "# 注释保留" in text  # 其他行不动


async def test_probe_skips_when_endpoint_unreachable(monkeypatch):
    """端点不可达（列表为空）：不改配置，只记录告警，不影响运行。"""
    _stub(monkeypatch, [], set(), set())
    s = _settings()
    report = await mp.probe_and_apply(s)
    assert (s.llm_chat_model, s.llm_think_model, s.vision_model) == ("old", "old", "old-v")
    assert report["endpoint_ok"] is False
    assert report["warnings"]
