#!/usr/bin/env python3
"""100% 离线微信/桌面聊天窗口自动翻页 OCR 抓取 + 本机 Ollama 隐私画像工具。

隐私与合规设计：
1. 不破解数据库、不读取进程内存、不注入任何 DLL；仅对你手动框选的聊天显示区域做纯本地截屏 OCR；
2. 所有截图与识别文本默认全程仅驻留内存（零截图落盘、零临时原件落盘），终端只打印页数/条数，绝不打印任何聊天内容；
3. 自动向上翻页、识别左右气泡（左侧/非绿=【对方】，右侧/绿色=【我】）、自动剔除居中时间戳与系统提示、滑动窗口拼接去重；
4. 随时按 Esc 键（或把鼠标移出框选区）即可立刻停止翻页，并马上把已抓到的内容交给本机 127.0.0.1 Ollama 生成报告。
"""
from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
import ctypes
from difflib import SequenceMatcher
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.request

import numpy as np
from PIL import Image, ImageGrab

# 允许同目录导入 local_chat_profiler
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from local_chat_profiler import (  # noqa: E402
    DEFAULT_CHUNK_CHARS,
    DEFAULT_MODEL,
    DEFAULT_OLLAMA_URL,
    is_noise_text,
    run_profile_messages,
    validate_loopback_ollama_url,
)

# Windows 常量
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_WHEEL = 0x0800
_WHEEL_DELTA = 120
_VK_ESCAPE = 0x1B

_TIMESTAMP_PATTERNS = (
    re.compile(r"^\d{1,2}:\d{2}$"),
    re.compile(r"^(?:昨天|前天|今天|星期[一二三四五六日天]|周[一二三四五六日天])\s*\d{1,2}:\d{2}$"),
    re.compile(r"^\d{4}年\d{1,2}月\d{1,2}日(?:\s*\d{1,2}:\d{2})?$"),
    re.compile(r"^\d{1,2}月\d{1,2}日(?:\s*\d{1,2}:\d{2})?$"),
    re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?$"),
)

_SYSTEM_TIP_PATTERNS = (
    re.compile(r"^查看更多消息$"),
    re.compile(r"^以下为?新消息$"),
    re.compile(r"^以上是打招呼的内容$"),
    re.compile(r"^.*撤回了一条消息$"),
    re.compile(r"^.*拍了拍.*$"),
    re.compile(r"^你已添加了.*$"),
    re.compile(r"^对方开启了朋友验证.*$"),
    re.compile(r"^正在加载.*$"),
)

_OCR_NOISE_PATTERNS = (
    re.compile(r"^\[?(?:图片|表情|动画表情|语音|视频|视频通话|语音通话|文件|转账|红包|位置|名片)\]?$"),
    re.compile(r"^\d+[\"'”’]$"),  # 语音秒数如 5"
)


def enable_dpi_awareness() -> None:
    """开启 Per-Monitor DPI 感知，保证 tkinter 框选、截图坐标与鼠标滚动像素 1:1 对齐。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def is_escape_pressed() -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000)
    except Exception:
        return False


def get_cursor_pos() -> tuple[int, int]:
    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    pt = _POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def scroll_up_at(x: int, y: int, *, notches: int = 8, focus_click_pos: tuple[int, int] | None = None) -> None:
    """向指定坐标发送平滑向上滚轮事件（分批发送大格数，兼顾速度与 Qt/Weixin 渲染稳定）。"""
    user32 = ctypes.windll.user32
    if focus_click_pos is not None:
        user32.SetCursorPos(int(focus_click_pos[0]), int(focus_click_pos[1]))
        time.sleep(0.05)
        user32.mouse_event(_MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        user32.mouse_event(_MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        time.sleep(0.08)

    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.02)
    remaining = max(0, int(notches))
    while remaining > 0:
        burst = min(remaining, 4)
        user32.mouse_event(_MOUSEEVENTF_WHEEL, 0, 0, _WHEEL_DELTA * burst, 0)
        remaining -= burst
        if remaining > 0:
            time.sleep(0.018)


def select_screen_region_gui() -> tuple[int, int, int, int] | None:
    """弹出半透明全屏框选蒙版，让用户用鼠标框选微信中间的聊天消息区。"""
    import tkinter as tk

    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN

    root = tk.Tk()
    root.overrideredirect(True)
    root.geometry(f"{vw}x{vh}+{vx}+{vy}")
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.28)
    root.configure(bg="#0b1020", cursor="crosshair")

    canvas = tk.Canvas(root, bg="#0b1020", highlightthickness=0, cursor="crosshair")
    canvas.pack(fill=tk.BOTH, expand=True)

    # 顶部提示条
    banner = canvas.create_text(
        vw // 2,
        42,
        text="按住鼠标左键框选【微信聊天消息区】（不含左侧列表和底部输入框），松开确认 | 按 Esc 取消",
        fill="#00e5ff",
        font=("Microsoft YaHei UI", 16, "bold"),
    )
    _ = banner

    state: dict[str, Any] = {"start": None, "rect": None, "label": None, "result": None}

    def on_down(evt: Any) -> None:
        state["start"] = (evt.x, evt.y)
        if state["rect"]:
            canvas.delete(state["rect"])
        if state["label"]:
            canvas.delete(state["label"])
        state["rect"] = canvas.create_rectangle(
            evt.x, evt.y, evt.x, evt.y, outline="#00e5ff", width=3, fill="#123048", stipple="gray25"
        )
        state["label"] = canvas.create_text(
            evt.x, max(18, evt.y - 14), text="", fill="#ffffff", font=("Consolas", 12, "bold"), anchor="sw"
        )

    def on_drag(evt: Any) -> None:
        if not state["start"] or not state["rect"]:
            return
        x0, y0 = state["start"]
        canvas.coords(state["rect"], x0, y0, evt.x, evt.y)
        w = abs(evt.x - x0)
        h = abs(evt.y - y0)
        canvas.coords(state["label"], min(x0, evt.x), max(18, min(y0, evt.y) - 10))
        canvas.itemconfigure(state["label"], text=f"{w} x {h} px")

    def on_up(evt: Any) -> None:
        if not state["start"]:
            return
        x0, y0 = state["start"]
        left = vx + min(x0, evt.x)
        top = vy + min(y0, evt.y)
        right = vx + max(x0, evt.x)
        bottom = vy + max(y0, evt.y)
        if (right - left) >= 160 and (bottom - top) >= 160:
            state["result"] = (int(left), int(top), int(right), int(bottom))
            root.destroy()

    def on_esc(_evt: Any) -> None:
        state["result"] = None
        root.destroy()

    canvas.bind("<ButtonPress-1>", on_down)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_up)
    root.bind("<Escape>", on_esc)
    root.focus_force()
    root.mainloop()
    return state["result"]


def _is_timestamp_text(text: str) -> bool:
    s = (text or "").strip()
    return any(p.match(s) for p in _TIMESTAMP_PATTERNS)


def _is_system_tip(text: str) -> bool:
    s = (text or "").strip()
    return any(p.match(s) for p in _SYSTEM_TIP_PATTERNS)


def _is_ocr_noise(text: str) -> bool:
    s = (text or "").strip()
    if is_noise_text(s):
        return True
    return any(p.match(s) for p in _OCR_NOISE_PATTERNS)


def _green_bubble_ratio(img_rgb: np.ndarray, x1: int, y1: int, x2: int, y2: int) -> float:
    """检测文本框周边背景是否呈现微信「我方」标志性绿色气泡（兼容浅色 #95EC69 与深色 #2AAE67/#3EB575）。"""
    h, w = img_rgb.shape[:2]
    pad = 6
    rx1 = max(0, x1 - pad)
    ry1 = max(0, y1 - pad)
    rx2 = min(w, x2 + pad)
    ry2 = min(h, y2 + pad)
    patch = img_rgb[ry1:ry2, rx1:rx2]
    if patch.size == 0:
        return 0.0
    r = patch[:, :, 0].astype(np.int16)
    g = patch[:, :, 1].astype(np.int16)
    b = patch[:, :, 2].astype(np.int16)
    is_green = (g >= 115) & ((g - r) >= 18) & ((g - b) >= 18)
    return float(np.mean(is_green))


def extract_messages_from_frame(
    img_rgb: np.ndarray,
    ocr_items: list[tuple[Any, str, float]],
    *,
    target_label: str = "【对方】",
    self_label: str = "【我】",
    drop_top_edge: bool = False,
    drop_bottom_edge: bool = False,
    min_score: float = 0.55,
) -> list[dict[str, str]]:
    """把单帧 OCR 框按微信左右气泡位置与绿色气泡特征还原为有序消息列表。"""
    if not ocr_items:
        return []
    h, w = img_rgb.shape[:2]
    if w <= 0 or h <= 0:
        return []

    parsed_boxes: list[dict[str, Any]] = []
    for quad, raw_text, score in ocr_items:
        text = str(raw_text or "").strip()
        if not text or float(score) < min_score:
            continue
        xs = [float(pt[0]) for pt in quad]
        ys = [float(pt[1]) for pt in quad]
        x1, x2 = min(xs), max(xs)
        y1, y2 = min(ys), max(ys)
        bh = max(1.0, y2 - y1)
        bw = max(1.0, x2 - x1)
        if bh < 7:
            continue
        if drop_top_edge and y1 <= 3:
            continue
        if drop_bottom_edge and y2 >= h - 3:
            continue
        # 过滤左右最外侧头像区（避免带文字的头像图片被误识别成消息）
        if x2 <= w * 0.105 or x1 >= w * 0.895:
            continue
        parsed_boxes.append({
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "cx": (x1 + x2) / 2.0, "cy": (y1 + y2) / 2.0,
            "bw": bw, "bh": bh, "text": text,
        })

    # 先按视觉行聚类（解决同一行被 OCR 拆成左右两段时，右边 y1 略小 1~2px 导致倒序的问题），行内按 x1 从左到右
    parsed_boxes.sort(key=lambda b: (b["cy"], b["x1"]))
    visual_rows: list[list[dict[str, Any]]] = []
    for box in parsed_boxes:
        placed = False
        for row in reversed(visual_rows):
            ref = row[0]
            tol = 0.55 * max(ref["bh"], box["bh"])
            if abs(box["cy"] - ref["cy"]) <= tol:
                row.append(box)
                placed = True
                break
        if not placed:
            visual_rows.append([box])
    visual_rows.sort(key=lambda r: min(b["cy"] for b in r))
    ordered_boxes: list[dict[str, Any]] = []
    for row in visual_rows:
        row.sort(key=lambda b: b["x1"])
        ordered_boxes.extend(row)

    messages: list[dict[str, str]] = []
    current_time = ""
    last_box: dict[str, Any] | None = None

    for box in ordered_boxes:
        text = box["text"]
        cx = box["cx"]
        bw = box["bw"]
        x1, x2 = box["x1"], box["x2"]
        y1, y2 = box["y1"], box["y2"]
        centered = abs(cx - (w / 2.0)) <= 0.16 * w and bw <= 0.58 * w

        if centered and _is_timestamp_text(text):
            current_time = text
            last_box = None
            continue
        if centered and _is_system_tip(text):
            last_box = None
            continue
        if _is_ocr_noise(text):
            continue

        green_ratio = _green_bubble_ratio(img_rgb, int(x1), int(y1), int(x2), int(y2))
        left_margin = x1 / w
        right_margin = (w - x2) / w

        if green_ratio >= 0.12:
            speaker = self_label
        elif right_margin < 0.24 and left_margin > 0.22:
            speaker = self_label
        elif left_margin < 0.26:
            speaker = target_label
        elif cx > w * 0.55:
            speaker = self_label
        else:
            speaker = target_label

        # 判断是否属于上一条气泡的续行（同一说话人且行间距符合气泡内换行）
        same_bubble = False
        if last_box is not None and messages and messages[-1]["speaker"] == speaker:
            v_gap = y1 - last_box["y2"]
            line_h = max(last_box["bh"], box["bh"])
            same_row = abs(box["cy"] - last_box["cy"]) <= 0.55 * line_h
            # 同一气泡内换行通常间隙 <= 0.95 * line_h，且横坐标起点/终点与气泡对齐
            if same_row or (-0.3 * line_h <= v_gap <= max(14.0, 0.95 * line_h)):
                same_bubble = True

        if same_bubble:
            sep = " " if (messages[-1]["text"][-1:].isascii() and text[:1].isascii()) else ""
            messages[-1]["text"] = (messages[-1]["text"] + sep + text).strip()
            last_box = {
                "x1": min(last_box["x1"], x1),
                "y1": min(last_box["y1"], y1),
                "x2": max(last_box["x2"], x2),
                "y2": max(last_box["y2"], y2),
                "cy": box["cy"],
                "bh": box["bh"],
            }
        else:
            messages.append({
                "time": current_time,
                "speaker": speaker,
                "text": text,
            })
            last_box = dict(box)

    return messages


def _norm_for_match(text: str) -> str:
    return re.sub(r"[\s，。！？、,.!?;:：；\"'“”‘’()（）\[\]【】]", "", (text or "").strip().lower())


def _msg_similar(a: dict[str, str], b: dict[str, str]) -> bool:
    if a.get("speaker") != b.get("speaker"):
        return False
    na = _norm_for_match(a.get("text", ""))
    nb = _norm_for_match(b.get("text", ""))
    if not na or not nb:
        return na == nb
    if na == nb:
        return True
    if min(len(na), len(nb)) >= 8 and (na in nb or nb in na):
        return True
    return SequenceMatcher(None, na, nb).ratio() >= 0.90


def stitch_older_page_into(
    chronological: list[dict[str, str]],
    older_page: list[dict[str, str]],
) -> list[dict[str, str]]:
    """O(1) 增量向上拼接单页消息到已有【从旧到新】序列，避免海量页数下 O(N^2) 变慢。"""
    clean_page = [m for m in older_page if (m.get("text") or "").strip()]
    if not clean_page:
        return chronological
    if not chronological:
        return list(clean_page)

    max_k = min(len(clean_page), len(chronological), 25)
    best_k = 0
    for k in range(max_k, 0, -1):
        matches = sum(
            1 for i in range(k) if _msg_similar(clean_page[len(clean_page) - k + i], chronological[i])
        )
        need = k if k <= 2 else max(2, int(k * 0.8 + 0.5))
        if matches >= need:
            best_k = k
            break

    if best_k > 0:
        merged_overlap: list[dict[str, str]] = []
        for i in range(best_k):
            older_m = clean_page[len(clean_page) - best_k + i]
            newer_m = chronological[i]
            chosen = older_m if len(older_m["text"]) > len(newer_m["text"]) else newer_m
            merged_overlap.append(chosen)
        return clean_page[:-best_k] + merged_overlap + chronological[best_k:]

    # 兜底：若页面最底 1 条因翻页边缘残缺导致尾部错位，尝试跳过最底 1 条再对齐
    if len(clean_page) >= 2:
        trimmed = clean_page[:-1]
        max_k2 = min(len(trimmed), len(chronological), 20)
        for k in range(max_k2, 0, -1):
            if all(_msg_similar(trimmed[len(trimmed) - k + i], chronological[i]) for i in range(k)):
                return trimmed[:-k] + chronological

    # 无重叠时直接前置并去重接缝处
    if _msg_similar(clean_page[-1], chronological[0]):
        chosen = clean_page[-1] if len(clean_page[-1]["text"]) > len(chronological[0]["text"]) else chronological[0]
        return clean_page[:-1] + [chosen] + chronological[1:]
    return clean_page + chronological


def stitch_upward_pages(pages_newest_first: list[list[dict[str, str]]]) -> list[dict[str, str]]:
    """将从底向上逐页抓取的消息列表按重叠窗口对齐拼接为【从旧到新】的去重序列。"""
    chronological: list[dict[str, str]] = []
    for page in pages_newest_first:
        chronological = stitch_older_page_into(chronological, page)

    deduped: list[dict[str, str]] = []
    for msg in chronological:
        if deduped and _msg_similar(deduped[-1], msg):
            if len(msg["text"]) > len(deduped[-1]["text"]):
                deduped[-1] = msg
            continue
        deduped.append(msg)
    return deduped


def estimate_scroll_shift_px(prev_rgb: np.ndarray, curr_rgb: np.ndarray) -> int | None:
    """估计向上滚轮一次后的垂直像素位移 dy（像素），用于自动校准翻页步长到 ~68% 屏高。"""
    if prev_rgb.shape != curr_rgb.shape:
        return None
    h, w = prev_rgb.shape[:2]
    if h < 160 or w < 120:
        return None
    # 降采样灰度并避开最外侧头像与滚动条
    x_l = max(0, int(w * 0.12))
    x_r = min(w, int(w * 0.88))
    p = prev_rgb[::2, x_l:x_r:4].mean(axis=2)
    c = curr_rgb[::2, x_l:x_r:4].mean(axis=2)
    ph = p.shape[0]
    y0 = int(ph * 0.10)
    sh = int(ph * 0.24)
    if sh < 12 or y0 + sh >= ph:
        return None
    strip = p[y0 : y0 + sh]
    # 若该条带几乎纯色（无文字特征），不强行校准
    if float(np.std(strip)) < 4.0:
        return None

    best_dy = None
    best_mae = 999.0
    min_dy = max(4, int(ph * 0.05))
    max_dy = ph - y0 - sh
    for dy in range(min_dy, max_dy, 2):
        mae = float(np.mean(np.abs(strip - c[y0 + dy : y0 + dy + sh])))
        if mae < best_mae:
            best_mae = mae
            best_dy = dy
    if best_dy is None or best_mae > 10.0:
        return None
    return best_dy * 2


def maybe_downscale_for_ocr(img_rgb: np.ndarray, *, max_width: int = 920) -> np.ndarray:
    """高分屏（150%/200% DPI）下适度缩放至 ~920px 宽，OCR 提速约 40%~50% 且中文精度不降。"""
    h, w = img_rgb.shape[:2]
    if max_width <= 0 or w <= max_width:
        return img_rgb
    scale = max_width / float(w)
    new_h = max(1, int(round(h * scale)))
    pil_small = Image.fromarray(img_rgb).resize((max_width, new_h), Image.Resampling.BILINEAR)
    return np.asarray(pil_small)


def frame_diff_mae(prev_rgb: np.ndarray, curr_rgb: np.ndarray) -> float:
    """快速计算相邻两帧画面变化幅度（用于判断是否已滚到聊天记录最顶部）。"""
    if prev_rgb.shape != curr_rgb.shape:
        return 255.0
    # 4 倍降采样灰度均值差，极快
    p = prev_rgb[::4, ::4].mean(axis=2)
    c = curr_rgb[::4, ::4].mean(axis=2)
    return float(np.mean(np.abs(p - c)))


def ensure_local_ollama_running(ollama_url: str = DEFAULT_OLLAMA_URL) -> None:
    """若本机 Ollama 未启动，自动以 D:\\Ollama\\models 配置在后台拉起。"""
    base = validate_loopback_ollama_url(ollama_url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _alive() -> bool:
        try:
            with opener.open(f"{base}/api/version", timeout=2) as resp:
                return resp.status == 200
        except Exception:
            return False

    if _alive():
        return

    candidates = [
        Path(r"D:\Ollama\ollama.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
    ]
    exe = next((p for p in candidates if p.is_file()), None)
    if exe is None:
        raise RuntimeError("本机 Ollama 服务未运行且未找到 ollama.exe，请先启动 Ollama。")

    env = os.environ.copy()
    if Path(r"D:\Ollama\models").exists():
        env.setdefault("OLLAMA_MODELS", r"D:\Ollama\models")
    env.setdefault("OLLAMA_HOST", "127.0.0.1:11434")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    print(f"[本机模型] 检测到 Ollama 未启动，正在拉起 {exe} serve …", flush=True)
    subprocess.Popen(
        [str(exe), "serve"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    for _ in range(30):
        time.sleep(0.5)
        if _alive():
            print("[本机模型] Ollama 本机服务已就绪（127.0.0.1:11434）。", flush=True)
            return
    raise RuntimeError("已尝试启动本机 Ollama，但 15 秒内未响应 127.0.0.1:11434。")


def build_rapidocr_engine() -> Callable[[np.ndarray], list[tuple[Any, str, float]]]:
    """初始化 100% 离线 RapidOCR（PP-OCRv4 ONNX，无需联网）。"""
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR()

    def _run(img_rgb: np.ndarray) -> list[tuple[Any, str, float]]:
        result, _ = engine(img_rgb)
        if not result:
            return []
        return [(item[0], str(item[1]), float(item[2])) for item in result]

    return _run


def capture_region_upward(
    region: tuple[int, int, int, int],
    *,
    max_pages: int = 0,
    scroll_notches: int = 0,
    scroll_wait_s: float = 0.24,
    top_retries: int = 3,
    max_ocr_width: int = 920,
    ocr_fn: Callable[[np.ndarray], list[tuple[Any, str, float]]] | None = None,
) -> list[dict[str, str]]:
    """对指定屏幕区域自动向上翻页、流水线纯内存 OCR 并 O(1) 增量拼接去重。

    - max_pages=0 表示不限页数，一直翻到聊天记录最顶部（随时按 Esc 或移开鼠标立刻停下并分析）；
    - scroll_notches=0 表示自动校准滚轮步长至每页约 68% 屏高（高分大窗口提速 2~3 倍）。
    """
    enable_dpi_awareness()
    if ocr_fn is None:
        print("[初始化] 正在加载纯离线中文 OCR 引擎（RapidOCR ONNX）…", flush=True)
        ocr_fn = build_rapidocr_engine()

    x1, y1, x2, y2 = region
    box_w = x2 - x1
    box_h = y2 - y1
    cx = (x1 + x2) // 2
    cy = (y1 + y2) // 2
    focus_pos = (max(x1 + 8, x2 - 14), min(y2 - 8, y1 + 14))

    auto_calibrate = scroll_notches <= 0
    cur_notches = max(4, min(14, int(round(box_h / 135.0)))) if auto_calibrate else int(scroll_notches)
    calibrated = not auto_calibrate
    limit_label = "不限（自动翻到顶）" if max_pages <= 0 else f"最多 {max_pages} 页"

    print(
        f"[准备抓取] 选区 {box_w}x{box_h} px | {limit_label} | 初始滚轮 {cur_notches} 格（{'自动校准' if auto_calibrate else '手动'}）\n"
        "           提示：抓取期间请勿操作鼠标；随时按【Esc】或将鼠标移出选区即可立刻停止并开始分析！",
        flush=True,
    )
    for sec in (2, 1):
        print(f"           倒计时 {sec}s …", flush=True)
        for _ in range(10):
            if is_escape_pressed():
                print("[已取消] 检测到 Esc，未开始抓取。")
                return []
            time.sleep(0.1)

    chronological: list[dict[str, str]] = []
    prev_rgb: np.ndarray | None = None
    same_count = 0
    started = time.time()
    page_idx = 0

    def _ocr_worker(frame_rgb: np.ndarray, drop_top: bool, drop_bottom: bool) -> list[dict[str, str]]:
        work_img = maybe_downscale_for_ocr(frame_rgb, max_width=max_ocr_width)
        items = ocr_fn(work_img)
        return extract_messages_from_frame(
            work_img,
            items,
            drop_top_edge=drop_top,
            drop_bottom_edge=drop_bottom,
        )

    # 首次轻点右上空白安全区激活窗口焦点（不滚轮）
    scroll_up_at(cx, cy, notches=0, focus_click_pos=focus_pos)
    time.sleep(0.10)

    pending_future: Future[list[dict[str, str]]] | None = None
    pending_page_no = 0

    def _drain_pending() -> None:
        nonlocal chronological, pending_future
        if pending_future is None:
            return
        page_msgs = pending_future.result()
        pending_future = None
        chronological = stitch_older_page_into(chronological, page_msgs)
        elapsed = max(0.1, time.time() - started)
        t_cnt = sum(1 for m in chronological if m["speaker"] == "【对方】")
        s_cnt = len(chronological) - t_cnt
        cap_txt = f"/{max_pages}" if max_pages > 0 else ""
        print(
            f"\r[离线抓取] 第 {pending_page_no}{cap_txt} 页 | 已去重 {len(chronological)} 条"
            f"（对方 {t_cnt} / 我 {s_cnt}）| {pending_page_no / elapsed:.1f} 页/秒 | 耗时 {elapsed:.0f}s  ",
            end="",
            flush=True,
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        while max_pages <= 0 or page_idx < max_pages:
            if is_escape_pressed():
                print(f"\n[手动停止] 检测到 Esc，在第 {page_idx} 页停止翻页，准备分析已抓内容。", flush=True)
                break

            shot = ImageGrab.grab(bbox=region, all_screens=True)
            img_rgb = np.asarray(shot.convert("RGB"))
            del shot  # 立刻释放 PIL 图像对象，永不落盘

            if prev_rgb is not None:
                mae = frame_diff_mae(prev_rgb, img_rgb)
                if mae < 1.2:
                    same_count += 1
                    if same_count >= top_retries:
                        print(f"\n[到达顶部] 连续 {top_retries} 次翻页画面未变化，判定已到达聊天记录最顶部。", flush=True)
                        break
                    # 微信加载更早历史消息可能需要 ~0.65s，再多滚一次等待
                    scroll_up_at(cx, cy, notches=cur_notches + 2)
                    time.sleep(0.65)
                    continue
                same_count = 0

                # 第 2 帧自动校准滚轮步长，使每次翻页稳定移动 ~68% 屏高（既不漏消息又提速 2~3 倍）
                if not calibrated:
                    dy = estimate_scroll_shift_px(prev_rgb, img_rgb)
                    if dy is not None and dy > 20:
                        target_dy = box_h * 0.68
                        new_notches = max(4, min(24, int(round(cur_notches * target_dy / float(dy)))))
                        if new_notches != cur_notches:
                            cur_notches = new_notches
                            print(
                                f"\n[自动校准] 实测单次位移 {dy}/{box_h}px，滚轮自动调至 {cur_notches} 格（目标 ~68% 屏高）",
                                flush=True,
                            )
                        calibrated = True

            # 等上一帧后台 OCR 完成并 O(1) 增量拼接，然后把当前帧丢给后台线程并行 OCR
            _drain_pending()
            page_idx += 1
            pending_page_no = page_idx
            pending_future = pool.submit(
                _ocr_worker,
                img_rgb,
                (max_pages <= 0 or page_idx < max_pages),
                (page_idx > 1),
            )
            prev_rgb = img_rgb

            if max_pages > 0 and page_idx >= max_pages:
                _drain_pending()
                print(f"\n[达到页数上限] 已抓满 {max_pages} 页。", flush=True)
                break

            # 主线程翻页 + 等待渲染的同时，后台线程正在并行执行当前帧的 RapidOCR！
            scroll_up_at(cx, cy, notches=cur_notches)

            wait_steps = max(1, int(scroll_wait_s / 0.05))
            aborted = False
            for _ in range(wait_steps):
                if is_escape_pressed():
                    print(f"\n[手动停止] 检测到 Esc，在第 {page_idx} 页停止翻页，准备分析已抓内容。", flush=True)
                    aborted = True
                    break
                mx, my = get_cursor_pos()
                if not (x1 - 80 <= mx <= x2 + 80 and y1 - 80 <= my <= y2 + 80):
                    print(f"\n[安全停止] 检测到鼠标移出聊天区，在第 {page_idx} 页停止翻页，准备分析已抓内容。", flush=True)
                    aborted = True
                    break
                time.sleep(0.05)
            if aborted:
                break

        _drain_pending()

    print("", flush=True)
    # 最终相邻去重
    deduped: list[dict[str, str]] = []
    for msg in chronological:
        if deduped and _msg_similar(deduped[-1], msg):
            if len(msg["text"]) > len(deduped[-1]["text"]):
                deduped[-1] = msg
            continue
        deduped.append(msg)
    return deduped


def save_messages_as_txt(messages: list[dict[str, str]], path: Path, *, target_name: str, self_name: str = "我") -> None:
    lines: list[str] = []
    for m in messages:
        who = target_name if m["speaker"] == "【对方】" else self_name
        ts = m.get("time") or ""
        if ts:
            lines.append(f"{who} {ts}")
            lines.append(m["text"])
        else:
            lines.append(f"{who}: {m['text']}")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_console_utf8()
    ap = argparse.ArgumentParser(
        description="100% 离线微信聊天窗口自动翻页 OCR 抓取 + 本机 Ollama 喜好与性格分析（零截图落盘、零原件落盘）"
    )
    ap.add_argument("--interactive", action="store_true", help="交互式向导模式（由 .bat 双击启动器调用）")
    ap.add_argument("--name", "-n", default="TA", help="报告文件名标识（如对方昵称，默认 TA）")
    ap.add_argument("--output", "-o", default="", help="输出分析报告路径（.md），默认写到桌面")
    ap.add_argument("--model", "-m", default=DEFAULT_MODEL, help=f"本机 Ollama 模型名（默认 {DEFAULT_MODEL}）")
    ap.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="本机 Ollama 地址（仅允许 127.0.0.1 / localhost）")
    ap.add_argument("--max-pages", type=int, default=0, help="最多向上翻页数（默认 0=不限，一直翻到顶部；随时按 Esc 停下并分析）")
    ap.add_argument("--scroll-notches", type=int, default=0, help="每次向上滚轮格数（默认 0=自动校准至约 68%% 屏高）")
    ap.add_argument("--scroll-wait", type=float, default=0.24, help="每次翻页等待渲染秒数（默认 0.24s）")
    ap.add_argument("--chunk-chars", type=int, default=DEFAULT_CHUNK_CHARS, help=f"每段切片字数（默认 {DEFAULT_CHUNK_CHARS}）")
    ap.add_argument("--merge-report", default="", help="可选：把本次抓取结果与已有分析报告（.md）合并去重，便于分时段续抓")
    ap.add_argument("--region", default="", help="可选：手动指定选区 x1,y1,x2,y2（留空则弹出鼠标框选）")
    ap.add_argument("--capture-only", default="", help="可选：只抓文字保存到指定 .txt，暂不调用模型分析")
    args = ap.parse_args(argv)

    if args.interactive:
        print("=" * 64)
        print("  微信聊天窗口 100% 离线高速自动翻页抓取 + 本机 Ollama 隐私画像")
        print("  - 不破解数据库 / 不联网 / 零截图落盘 / 零聊天原件落盘")
        print("  - 自动校准大步长翻页 + 流水线并行 OCR（支持上万条长记录）")
        print("=" * 64)
        print()
        print("使用前请先做两步：")
        print("  1. 打开电脑微信，点进目标聊天窗口（想全抓就拉到最底；想从某月继续就点「查找聊天记录->按日期」跳到那一天）")
        print("  2. 建议把微信窗口拉大/最大化（单页展示更多消息，翻页更快！）")
        print()
        name_in = input("1. 给这份报告起个称呼（例如对方昵称，直接回车默认 TA）: ").strip()
        if name_in:
            args.name = name_in
        pages_in = input("2. 最多向上翻多少页（直接回车默认 0=不限一直翻到顶；随时按 Esc 立刻停止并分析）: ").strip()
        if pages_in:
            try:
                args.max_pages = max(0, int(pages_in))
            except ValueError:
                print(f"[提示] 页数输入无效，继续使用默认值 {args.max_pages}。")
        model_in = input(f"3. 本机 Ollama 模型名（直接回车默认 {DEFAULT_MODEL}）: ").strip()
        if model_in:
            args.model = model_in
        default_out = Path.home() / "Desktop" / f"人物喜好与性格分析_{args.name}.md"
        if default_out.is_file():
            merge_in = input(f"4. 桌面已存在同名报告，是否把本次抓到的更早记录【合并补充】进旧报告？(Y/n，默认 Y): ").strip().lower()
            if merge_in != "n":
                args.merge_report = str(default_out)
        print()

    if args.region:
        parts = [int(p.strip()) for p in args.region.split(",")]
        if len(parts) != 4:
            raise ValueError("--region 必须是 x1,y1,x2,y2 四个整数")
        region = (parts[0], parts[1], parts[2], parts[3])
    else:
        print("[步骤 1/3] 请先确保微信已打开目标聊天窗口并停留在最新消息底部。")
        print("           即将弹出半透明框选蒙版，请用鼠标框选中间的【聊天消息区】…", flush=True)
        time.sleep(0.5)
        region = select_screen_region_gui()
        if not region:
            print("[已取消] 未框选有效区域，退出。")
            return 1

    print("[步骤 2/3] 开始纯离线自动翻页 OCR 抓取…", flush=True)
    messages = capture_region_upward(
        region,
        max_pages=args.max_pages,
        scroll_notches=args.scroll_notches,
        scroll_wait_s=args.scroll_wait,
    )
    if not messages:
        print("[提示] 未识别到有效聊天文字，未生成报告。")
        return 1

    target_cnt = sum(1 for m in messages if m["speaker"] == "【对方】")
    self_cnt = sum(1 for m in messages if m["speaker"] == "【我】")
    print(f"[抓取完成] 共获得去重消息 {len(messages)} 条（对方 {target_cnt} 条 / 我 {self_cnt} 条）。", flush=True)

    if args.capture_only:
        out_txt = Path(args.capture_only)
        save_messages_as_txt(messages, out_txt, target_name=args.name)
        print(f"[已保存纯文本] {out_txt}（提示：分析完后可用 local_chat_profiler.py 自动粉碎）")
        return 0

    out_md = Path(args.output) if args.output else (
        Path.home() / "Desktop" / f"人物喜好与性格分析_{args.name}.md"
    )
    print(f"[步骤 3/3] 启动本机离线模型（{args.model}）分析，原始聊天全程仅驻留内存不落盘…", flush=True)
    ensure_local_ollama_running(args.ollama_url)
    merge_path = Path(args.merge_report) if args.merge_report else None
    summary = run_profile_messages(
        messages,
        out_md,
        model=args.model,
        ollama_url=args.ollama_url,
        chunk_chars=args.chunk_chars,
        merge_existing_report=merge_path,
    )
    print(f"[全部完成] 耗时 {summary['elapsed_sec']}s | 报告已生成：{summary['output_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
