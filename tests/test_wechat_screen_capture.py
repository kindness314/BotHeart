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


def test_estimate_scroll_shift_px_and_hidpi_downscale():
    """验证自动滚轮校准能准确测出向上滚动的像素位移，以及高分屏缩放不破坏 OCR。"""
    img1 = _render_fake_wechat_page(
        [
            ("ts", ["2026年8月1日 19:00"]),
            ("other", ["我最近在看悬疑推理小说，东野圭吾的都挺喜欢。"]),
            ("self", ["我也喜欢看悬疑！"]),
            ("other", ["周末打算去安静的独立书店待一下午。"]),
            ("self", ["听起来很舒服"]),
        ],
        width=1380,
        height=760,
    )
    # 模拟向上滚轮导致画面整体向下平移 180px
    shift = 180
    img2 = np.full_like(img1, 245)
    img2[shift:, :] = img1[:-shift, :]

    est = wsc.estimate_scroll_shift_px(img1, img2)
    assert est is not None and abs(est - shift) <= 8, f"预期位移约 {shift}px，实测={est}"

    small = wsc.maybe_downscale_for_ocr(img1, max_width=920)
    assert small.shape[1] == 920
    ocr_fn = wsc.build_rapidocr_engine()
    msgs = wsc.extract_messages_from_frame(small, ocr_fn(small))
    joined = " ".join(m["text"] for m in msgs)
    assert "悬疑推理小说" in joined and "独立书店" in joined


def test_incremental_stitch_and_merge_report_and_filler_filter(tmp_path: Path, monkeypatch):
    """验证海量页数 O(1) 增量拼接性能、寒暄过滤、以及与已有报告合并续抓。"""
    import time

    t0 = time.time()
    chron: list[dict[str, str]] = []
    topics = ("抹茶拿铁", "牛肉火锅", "独立书店", "印象派画展", "科幻电影", "手冲咖啡", "水彩风景", "公园慢跑")
    for p in range(600):
        t_a = topics[p % len(topics)]
        t_b = topics[(p + 3) % len(topics)]
        page = [
            {"time": "", "speaker": "【对方】", "text": f"记录编号{p:04d}今天特别想去体验{t_a}和{t_b}"},
            {"time": "", "speaker": "【我】", "text": f"回复编号{p:04d}听起来挺适合周末安排"},
        ]
        if p > 0:
            # 模拟真实翻页：本页底部与上一页顶部存在 1 条重叠消息
            t_prev_a = topics[(p - 1) % len(topics)]
            t_prev_b = topics[(p + 2) % len(topics)]
            page.append({"time": "", "speaker": "【对方】", "text": f"记录编号{p - 1:04d}今天特别想去体验{t_prev_a}和{t_prev_b}"})
        chron = wsc.stitch_older_page_into(chron, page)
    elapsed = time.time() - t0
    assert len(chron) == 1200
    assert elapsed < 1.0, f"600 页增量拼接应 <1s，实际 {elapsed:.2f}s"

    assert lcp.is_low_info_filler("嗯嗯")
    assert lcp.is_low_info_filler("哈哈哈！")
    assert not lcp.is_low_info_filler("我喜欢吃潮汕牛肉火锅")

    existing = tmp_path / "old_report.md"
    existing.write_text("# 旧报告\n- 明确喜欢：无糖热美式\n", encoding="utf-8")
    seen_prompts: list[str] = []

    def fake_ollama(url, model, system_prompt, user_prompt, *, expect_json=False, timeout_s=300):
        seen_prompts.append(user_prompt)
        if expect_json:
            return '{"likes":[{"category":"饮食","item":"潮汕牛肉火锅","evidence":"爱吃"}]}'
        return "# 合并后的完整报告\n- 无糖热美式\n- 潮汕牛肉火锅\n"

    monkeypatch.setattr(lcp, "ollama_chat_local", fake_ollama)
    out_md = tmp_path / "merged_report.md"
    lcp.run_profile_messages(
        [{"time": "20:00", "speaker": "【对方】", "text": "超爱潮汕牛肉火锅"}],
        out_md,
        model="qwen3:14b",
        merge_existing_report=existing,
    )
    assert any("旧报告" in p and "无糖热美式" in p for p in seen_prompts)
    assert "潮汕牛肉火锅" in out_md.read_text(encoding="utf-8")


def test_privacy_curtain_excludes_from_capture_on_windows():
    """验证 PrivacyCurtain 物理不透明黑幕覆盖下，ImageGrab 仍能 100% 穿透读取底层测试窗口像素。"""
    if sys.platform != "win32":
        pytest.skip("仅 Windows 支持 WDA_EXCLUDEFROMCAPTURE")
    import time
    import tkinter as tk
    from PIL import ImageGrab

    wsc.enable_dpi_awareness()
    under = tk.Tk()
    under.overrideredirect(True)
    under.geometry("220x120+100+100")
    under.configure(bg="#00ff00")
    under.attributes("-topmost", True)
    under.lift()
    under.update()
    time.sleep(0.08)
    under.update()

    try:
        before = np.asarray(ImageGrab.grab(bbox=(140, 130, 240, 190)).convert("RGB"))
        with wsc.PrivacyCurtain(geometry="220x120+100+100") as curtain:
            assert curtain.active is True
            curtain.set_status("测试防窥穿透")
            time.sleep(0.2)
            shot = np.asarray(ImageGrab.grab(bbox=(140, 130, 240, 190)).convert("RGB"))
            # 无论底层是测试绿窗还是被其他系统顶层窗盖住，穿透后的截图应与无黑幕时一致（绝不是黑幕 #050608）
            diff = float(np.mean(np.abs(shot.astype(np.float32) - before.astype(np.float32))))
            assert diff < 8.0, f"黑幕未穿透: before={before.mean(axis=(0,1))}, after={shot.mean(axis=(0,1))}"
        assert curtain.active is False
    finally:
        under.destroy()


@pytest.mark.parametrize("dark_mode", [False, True])
def test_detect_weixin_chat_pane_in_synthetic_window(dark_mode: bool):
    """验证纯内存自动识别微信主窗口聊天区（避开左侧会话列表、顶栏和底部输入框）。"""
    w, h = 1600, 1000
    x_nav = 84
    x_list_end = 460
    y_header = 82
    y_input = 740

    if dark_mode:
        c_nav, c_list, c_chat, c_input, c_div = (28, 28, 28), (34, 34, 34), (25, 25, 25), (30, 30, 30), (54, 54, 54)
    else:
        c_nav, c_list, c_chat, c_input, c_div = (46, 46, 46), (235, 235, 235), (245, 245, 245), (248, 248, 248), (214, 214, 214)

    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, :x_nav] = c_nav
    img[:, x_nav:x_list_end] = c_list
    img[:, x_list_end:] = c_chat
    img[y_input:, x_list_end:] = c_input
    # 绘制标准 1px 分隔线
    img[:, x_list_end] = c_div
    img[y_header, x_list_end:] = c_div
    img[y_input, x_list_end:] = c_div
    # 在聊天区放几个模拟气泡，验证气泡不会干扰分隔线检测
    img[180:240, 560:920] = (149, 236, 105)
    img[320:420, 980:1480] = (255, 255, 255) if not dark_mode else (44, 44, 44)

    rx1, ry1, rx2, ry2 = wsc.detect_weixin_chat_pane_in_window(img)
    assert abs(rx1 - (x_list_end + 8)) <= 4, f"左侧定位偏差: rx1={rx1}, expected={x_list_end + 8}"
    assert abs(ry1 - (y_header + 6)) <= 4, f"顶部定位偏差: ry1={ry1}, expected={y_header + 6}"
    assert abs(ry2 - (y_input - 6)) <= 4, f"底部定位偏差: ry2={ry2}, expected={y_input - 6}"
    assert rx2 >= w - 24



