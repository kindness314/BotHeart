"""微信屏幕自动翻页 OCR 抓取脚本测试（100% 纯虚构合成图，不触碰任何真实窗口）。"""
from __future__ import annotations

from pathlib import Path
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import local_chat_profiler as lcp  # noqa: E402
import wechat_screen_capture as wsc  # noqa: E402


def _load_cn_font(size: int = 20) -> ImageFont.FreeTypeFont:
    for p in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ):
        if Path(p).exists():
            return ImageFont.truetype(p, size=size)
    pytest.skip("系统缺少中文字体，跳过合成图 OCR 测试")


def _render_fake_wechat_page(
    items: list[tuple[str, list[str]]],
    *,
    dark_mode: bool = False,
    width: int = 760,
    height: int = 620,
) -> np.ndarray:
    """绘制高保真纯虚构微信聊天页（支持浅色/深色主题、多行气泡、时间戳、带字头像）。"""
    bg = (25, 25, 25) if dark_mode else (245, 245, 245)
    other_bubble = (44, 44, 44) if dark_mode else (255, 255, 255)
    self_bubble = (42, 174, 103) if dark_mode else (149, 236, 105)
    other_text = (232, 232, 232) if dark_mode else (20, 20, 20)
    self_text = (15, 15, 15)
    ts_color = (150, 150, 150)

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    font = _load_cn_font(20)
    small = _load_cn_font(15)

    y = 26
    for kind, lines in items:
        if kind == "ts":
            txt = lines[0]
            bbox = draw.textbbox((0, 0), txt, font=small)
            tw = bbox[2] - bbox[0]
            draw.text(((width - tw) // 2, y), txt, fill=ts_color, font=small)
            y += 38
            continue

        line_h = 28
        max_w = max(draw.textbbox((0, 0), ln, font=font)[2] for ln in lines)
        pad_x, pad_y = 14, 10
        bw = max_w + pad_x * 2
        bh = len(lines) * line_h + pad_y * 2

        if kind == "other":
            # 左侧带文字的头像（应被头像过滤逻辑忽略）
            draw.rectangle((16, y, 62, y + 46), fill=(90, 120, 160))
            draw.text((22, y + 12), "头像", fill=(255, 255, 255), font=small)
            bx1 = 84
            draw.rounded_rectangle((bx1, y, bx1 + bw, y + bh), radius=8, fill=other_bubble)
            for idx, ln in enumerate(lines):
                draw.text((bx1 + pad_x, y + pad_y + idx * line_h), ln, fill=other_text, font=font)
        else:
            # 右侧带文字的头像（应被头像过滤逻辑忽略）
            draw.rectangle((width - 62, y, width - 16, y + 46), fill=(120, 100, 90))
            draw.text((width - 56, y + 12), "本人", fill=(255, 255, 255), font=small)
            bx2 = width - 84
            bx1 = bx2 - bw
            draw.rounded_rectangle((bx1, y, bx2, y + bh), radius=8, fill=self_bubble)
            for idx, ln in enumerate(lines):
                draw.text((bx1 + pad_x, y + pad_y + idx * line_h), ln, fill=self_text, font=font)

        y += bh + 28

    return np.asarray(img)


@pytest.mark.parametrize("dark_mode", [False, True])
def test_rapidocr_extracts_synthetic_wechat_bubbles_and_speakers(dark_mode: bool):
    """用真实 RapidOCR 识别浅色/深色合成微信截图，验证左右说话人、多行合并、时间戳与头像过滤。"""
    ocr_fn = wsc.build_rapidocr_engine()
    img = _render_fake_wechat_page(
        [
            ("ts", ["2026年3月12日 21:30"]),
            ("other", ["我最喜欢喝无糖热美式，", "完全喝不惯太甜的奶茶。"]),
            ("self", ["那我刚好相反，我超爱全糖焦糖玛奇朵！"]),
            ("other", ["另外我绝对不吃香菜，也不看恐怖片。"]),
        ],
        dark_mode=dark_mode,
    )
    raw = ocr_fn(img)
    msgs = wsc.extract_messages_from_frame(img, raw)

    assert len(msgs) == 3, f"应提取 3 条消息，实际={msgs}"
    assert msgs[0]["speaker"] == "【对方】"
    assert "无糖热美式" in msgs[0]["text"] and "奶茶" in msgs[0]["text"]
    assert "2026年3月12日" in msgs[0]["time"] and "21:30" in msgs[0]["time"]

    assert msgs[1]["speaker"] == "【我】"
    assert "焦糖玛奇朵" in msgs[1]["text"]

    assert msgs[2]["speaker"] == "【对方】"
    assert msgs[2]["text"].startswith("另外我绝对不吃香菜") and "恐怖片" in msgs[2]["text"]

    # 确保头像文字没有混入消息
    joined = " ".join(m["text"] for m in msgs)
    assert "头像" not in joined and "本人" not in joined


def test_stitch_upward_pages_dedups_overlap_and_preserves_order():
    """向上翻页拼接应还原为从旧到新，正确消除重叠区域（含轻微 OCR 抖动）。"""
    page_newest = [
        {"time": "", "speaker": "【对方】", "text": "周末想去独立书店逛一逛"},
        {"time": "", "speaker": "【我】", "text": "听起来很安静"},
        {"time": "", "speaker": "【对方】", "text": "顺便买两张莫奈明信片"},
    ]
    page_older = [
        {"time": "", "speaker": "【对方】", "text": "中午吃了潮汕牛肉火锅超开心"},
        {"time": "", "speaker": "【我】", "text": "我也想吃火锅"},
        {"time": "", "speaker": "【对方】", "text": "周末想去独立书店逛—逛"},  # 故意制造 1 字 OCR 抖动
        {"time": "", "speaker": "【我】", "text": "听起来很安静"},
    ]
    stitched = wsc.stitch_upward_pages([page_newest, page_older])
    texts = [m["text"] for m in stitched]
    assert len(stitched) == 5, f"重叠 2 条应合并为 5 条，实际={texts}"
    assert texts[0].startswith("中午吃了潮汕牛肉火锅")
    assert texts[-1].startswith("顺便买两张莫奈明信片")


def test_ram_only_profile_pipeline_writes_only_report(tmp_path: Path, monkeypatch):
    """验证 run_profile_messages 全程内存传递，硬盘仅生成最终报告文件。"""
    def fake_ollama(url, model, system_prompt, user_prompt, *, expect_json=False, timeout_s=300):
        if expect_json:
            return '{"likes":[{"category":"饮食","item":"无糖美式","evidence":"最喜欢喝无糖热美式"}]}'
        return "# 人物喜好与性格分析报告（本机离线生成）\n\n## 一、明确提到的喜好清单\n- 无糖热美式\n"

    monkeypatch.setattr(lcp, "ollama_chat_local", fake_ollama)
    out_md = tmp_path / "report.md"
    summary = lcp.run_profile_messages(
        [{"time": "21:30", "speaker": "【对方】", "text": "我最喜欢喝无糖热美式"}],
        out_md,
        model="qwen3:14b",
    )
    assert out_md.exists()
    assert summary["messages_count"] == 1
    assert summary["shredded_files"] == 0
    assert list(tmp_path.iterdir()) == [out_md]
