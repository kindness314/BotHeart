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
