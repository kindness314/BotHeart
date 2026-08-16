"""Web API 工具函数测试：.env 读写（保留注释、原子替换）。"""
from pathlib import Path

from botheart.web.api import _env_read, _env_write


def test_env_roundtrip_preserves_comments(tmp_path):
    """写回 .env 保留注释与无关行，原位更新已有键，追加新键。"""
    p: Path = tmp_path / ".env"
    p.write_text(
        "# 注释行\nBOTHEART_LLM_BASE_URL=https://old/v1\n\nBOTHEART_LLM_MOCK=false\n",
        encoding="utf-8",
    )
    _env_write(p, {"BOTHEART_LLM_BASE_URL": "https://new/v1", "BOTHEART_NEW_KEY": "x"})
    text = p.read_text(encoding="utf-8")
    assert "# 注释行" in text
    assert "BOTHEART_LLM_BASE_URL=https://new/v1" in text
    assert "BOTHEART_LLM_MOCK=false" in text  # 未提交的键保留原值
    assert "BOTHEART_NEW_KEY=x" in text  # 新键追加
    assert _env_read(p)["BOTHEART_LLM_BASE_URL"] == "https://new/v1"
    assert _env_read(p)["BOTHEART_NEW_KEY"] == "x"


def test_env_write_atomic_no_tmp_leftover(tmp_path):
    """原子写：无 .tmp 残留。"""
    p: Path = tmp_path / ".env"
    p.write_text("A=1\n", encoding="utf-8")
    _env_write(p, {"A": "2"})
    assert not (tmp_path / ".env.tmp").exists()
    assert p.read_text(encoding="utf-8").strip() == "A=2"


def test_settings_snapshot_covers_all_editable_keys():
    """快照必须返回 _EDITABLE_KEYS 全部键，面板新增参数不能遗漏。"""
    from botheart.web.api import _EDITABLE_KEYS, _settings_snapshot

    class FakeDeps:
        class Settings:
            pass

        settings = Settings()
        # 用真实 config 值填充
        from botheart.config import settings as real

        for _key in _EDITABLE_KEYS:
            setattr(settings, _key, getattr(real, _key, None))

    snap = _settings_snapshot(FakeDeps())
    missing = [k for k in _EDITABLE_KEYS if k not in snap]
    assert not missing, f"快照缺键: {missing}"
    assert snap["agent_tool_rounds"] == 3
    assert snap["sandbox_retry_attempts"] == 1
    # 敏感字段打码
    assert snap["llm_api_key"] == "sk-***"



async def test_sandbox_invoke_retries_on_failure(monkeypatch):
    """沙箱失败按 sandbox_retry_attempts 重试，成功后不再重试。"""
    from botheart.config import settings
    from botheart.sandbox import SandboxManager, SandboxResult

    monkeypatch.setattr(settings, "sandbox_retry_attempts", 2)
    mgr = SandboxManager(enabled=True, image="", pool_size=0, timeout=30)
    calls = {"n": 0}

    async def fake_run(code):
        calls["n"] += 1
        return SandboxResult(ok=True) if calls["n"] >= 3 else SandboxResult(ok=False, error="boom")

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.invoke("print(1)")
    assert calls["n"] == 3, "应重试到成功（1 次 + 2 次重试）"
    assert "执行成功" in out


async def test_sandbox_invoke_retry_exhausted(monkeypatch):
    """重试耗尽后返回失败结果。"""
    from botheart.config import settings
    from botheart.sandbox import SandboxManager, SandboxResult

    monkeypatch.setattr(settings, "sandbox_retry_attempts", 1)
    mgr = SandboxManager(enabled=True, image="", pool_size=0, timeout=30)
    calls = {"n": 0}

    async def fake_run(code):
        calls["n"] += 1
        return SandboxResult(ok=False, error="boom")

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.invoke("print(1)")
    assert calls["n"] == 2, "1 次 + 1 次重试"
    assert "执行失败" in out and "boom" in out


def test_config_has_embed_local_model():
    """BOTHEART_EMBED_ENGINE=local 装配依赖的字段必须存在（曾缺失导致启动崩溃）。"""
    from botheart.config import settings

    assert hasattr(settings, "embed_local_model")
    assert settings.embed_local_model  # 非空默认
