"""本机离线聊天记录喜好与性格分析工具单元测试（仅使用合成假数据，不触碰真实用户文件）。"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.local_chat_profiler import (
    build_chunks,
    load_messages,
    run_profile_pipeline,
    shred_files,
    validate_loopback_ollama_url,
)


def test_loopback_guard_blocks_all_external_hosts():
    assert validate_loopback_ollama_url("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
    assert validate_loopback_ollama_url("http://localhost:11434") == "http://localhost:11434"
    for bad in (
        "https://api.openai.com/v1",
        "http://192.168.1.5:11434",
        "http://example.com:11434",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_loopback_ollama_url(bad)


def test_multi_format_parsing_dedup_and_speaker_isolation(tmp_path: Path):
    folder = tmp_path / "exports"
    folder.mkdir()

    (folder / "part1.txt").write_text(
        "2025-10-01 12:00:00 小林: 我超爱吃抹茶冰淇淋，但完全吃不了香菜\n"
        "2025-10-01 12:01:00 阿明: [图片]\n"
        "2025-10-01 12:02:00 阿明: 我倒是挺喜欢吃香菜的\n",
        encoding="utf-8",
    )
    (folder / "part2.csv").write_text(
        "StrTime,IsSender,NickName,StrContent\n"
        "2025-10-02 20:00:00,0,小林,周末想去云南看雪山\n"
        "2025-10-02 20:01:00,1,阿明,好呀我也想去\n"
        "2025-10-02 20:02:00,0,小林,[动画表情]\n",
        encoding="utf-8",
    )
    (folder / "part3.json").write_text(
        json.dumps([
            {"time": "2025-10-02 20:00:00", "is_sender": 0, "content": "周末想去云南看雪山"},  # 重复项应去重
            {"time": "2025-10-03 21:00:00", "sender": "小林", "content": "平时睡前喜欢听爵士乐"},
        ], ensure_ascii=False),
        encoding="utf-8",
    )

    msgs, files = load_messages(folder, target_name="小林", self_name="阿明")
    assert len(files) == 3
    # 过滤掉 [图片]/[动画表情] 并去重后应剩 5 条
    assert len(msgs) == 5
    speakers = [(m["speaker"], m["text"]) for m in msgs]
    assert ("【对方】", "我超爱吃抹茶冰淇淋，但完全吃不了香菜") in speakers
    assert ("【我】", "我倒是挺喜欢吃香菜的") in speakers
    assert ("【对方】", "平时睡前喜欢听爵士乐") in speakers

    chunks = build_chunks(msgs, max_chars=80)
    assert len(chunks) >= 2


def test_pipeline_shreds_input_only_after_valid_report(tmp_path: Path):
    src = tmp_path / "fake_chat.txt"
    src.write_text(
        "2025-11-01 19:00 小林: 我最喜欢喝生椰拿铁，讨厌熬夜被催\n"
        "2025-11-01 19:02 阿明: 记住了\n",
        encoding="utf-8",
    )
    out = tmp_path / "profile.md"

    # 1. 模型返回空报告时绝不误删原文件（含 1 次重试均为空）
    with patch("scripts.local_chat_profiler.ollama_chat_local", side_effect=['{}', '', '']):
        with pytest.raises(RuntimeError):
            run_profile_pipeline(src, out, target_name="小林", self_name="阿明", shred_input=True)
    assert src.is_file()

    # 2. 模型正常产出报告后自动安全粉碎输入文件
    fake_map = json.dumps({
        "explicit_likes": [{"category": "饮食", "item": "生椰拿铁", "evidence": "明确表示最喜欢喝"}],
        "explicit_dislikes": [{"item": "熬夜被催", "evidence": "明确表示讨厌"}],
        "habits_and_traits": [],
        "memorable_wishes": [],
    }, ensure_ascii=False)
    fake_reduce = "# 人物喜好与性格分析报告（本机离线生成）\n\n## 一、明确提到的喜好清单\n- 饮食：生椰拿铁\n"
    with patch("scripts.local_chat_profiler.ollama_chat_local", side_effect=[fake_map, fake_reduce]):
        summary = run_profile_pipeline(src, out, target_name="小林", self_name="阿明", shred_input=True)

    assert summary["shredded_files"] == 1
    assert not src.exists()
    assert out.is_file() and "生椰拿铁" in out.read_text(encoding="utf-8")


def test_hierarchical_tree_reduce_stays_within_context_limit():
    """验证海量切片（如上万条聊天）多层树状汇总不会超出 8K 上下文。"""
    from scripts.local_chat_profiler import _reduce_items_hierarchically

    seen_lens: list[int] = []

    def fake_ollama(url, model, sys_p, usr_p, **kw):
        seen_lens.append(len(usr_p))
        return "精简汇总条目：喜欢手冲咖啡、讨厌香菜。"

    items = [f"分段{i}：" + ("喜欢抹茶拿铁与独立书店，" * 30) for i in range(40)]
    with patch("scripts.local_chat_profiler.ollama_chat_local", side_effect=fake_ollama):
        final_txt = _reduce_items_hierarchically(
            items,
            ollama_url="http://127.0.0.1:11434",
            model="qwen3:14b",
            max_batch_chars=2000,
        )
    assert len(final_txt) <= 2000
    assert seen_lens and max(seen_lens) <= 2200

