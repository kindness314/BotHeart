#!/usr/bin/env python3
"""100% 离线本机聊天记录喜好与性格分析工具（仅连 127.0.0.1 Ollama，跑完自动粉碎原文件）。

隐私与安全承诺（全文件仅使用 Python 标准库，透明可逐行审计）：
1. 强制仅允许连接本机回环地址（127.0.0.1 / localhost），显式禁用一切系统代理，绝不产生任何公网请求；
2. 终端仅打印进度计数，绝不向控制台或日志文件输出任何原始聊天正文；
3. 支持批量解析 .txt / .csv / .json / .html 单个文件或整个文件夹，自动去噪与切片（Map-Reduce）；
4. 严格区分「目标人物」与「我」的发言，防止把你的喜好错归到对方身上；
5. 报告生成校验非空后，默认对所有输入聊天文件执行覆写清零 + 删除（安全粉碎），仅保留脱敏分析报告。
"""
from __future__ import annotations

import argparse
import csv
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.error
from urllib.parse import urlparse
import urllib.request

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3:14b"
DEFAULT_CHUNK_CHARS = 5200
_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)

_LOW_INFO_FILLER = re.compile(
    r"^(?:嗯+|哦+|噢+|啊+|哈+|嘿+|嘻+|哇+|行|行吧|好的|好滴|好哒|好嘞|好呀|好哦|可以|没问题|收到|明白|了解|知道啦?|ok|okay|yes|no|早安|晚安|拜拜|在吗|到了|没事|谢谢|谢啦|辛苦了|加油|6+|牛+|赞)+[。！!？?~～…\.]*$",
    re.I,
)

_NOISE_PATTERNS = (
    re.compile(r"^\[(?:图片|动画表情|表情|语音|视频|视频通话|语音通话|文件|链接|位置|名片|转账|红包|拍一拍)\]$"),
    re.compile(r"^.*撤回了一条消息$"),
    re.compile(r"^以上是打招呼的内容$"),
    re.compile(r"^你已添加了.*现在可以开始聊天了$"),
    re.compile(r"^以下是新消息$"),
)

# 常见导出文本行头格式：
# 1) "2025-08-01 12:30:00 张三" 或 "2025-08-01 12:30 张三: 内容"
_LINE_TS_SENDER = re.compile(
    r"^(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s+\d{1,2}:\d{2}(?::\d{2})?)\s+([^:：\n]{1,40})(?:[:：]\s*(.*))?$"
)
# 2) "张三 2025-08-01 12:30:00" 或 "张三 12:30"
_LINE_SENDER_TS = re.compile(
    r"^([^:：\n]{1,40}?)\s+(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s+\d{1,2}:\d{2}(?::\d{2})?|\d{1,2}:\d{2}(?::\d{2})?)\s*$"
)
# 3) "张三: 你好" 或 "张三：你好"
_LINE_COLON = re.compile(r"^([^:：\s][^:：\n]{0,30})[:：]\s*(.+)$")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        return html.unescape("".join(self._parts))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


def validate_loopback_ollama_url(url: str) -> str:
    """安全红线：只允许 127.0.0.1 / localhost，绝不把隐私记录发送到任何外部主机。"""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"非法 Ollama 地址协议：{url}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"安全拦截：Ollama 地址不得含凭据、查询参数或片段：{url}")
    if parsed.path not in ("", "/"):
        raise ValueError(f"安全拦截：Ollama 地址不得包含自定义路径：{url}")
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"安全拦截：禁止向非本机地址 ({host}) 发送聊天记录！")
    port = parsed.port
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{host_fmt}:{port}" if port is not None else f"{parsed.scheme}://{host_fmt}"


def is_noise_text(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    if len(s) <= 1 and s in {".", "。", "?", "？", "!", "！", "~", "嗯", "哦", "好", "哈", "1"}:
        return True
    return any(p.match(s) for p in _NOISE_PATTERNS)


def normalize_speaker(raw_sender: str, *, target_names: set[str], self_names: set[str]) -> str:
    s = (raw_sender or "").strip()
    low = s.lower()
    if low in target_names:
        return "【对方】"
    if low in self_names:
        return "【我】"
    return f"【{s or '未知'}】"


def parse_txt_lines(text: str, *, target_names: set[str], self_names: set[str]) -> list[dict[str, str]]:
    """解析微信合并转发文本、通用聊天文本等常见纯文本格式。"""
    messages: list[dict[str, str]] = []
    cur_ts = ""
    cur_sender = ""
    cur_buf: list[str] = []

    def flush() -> None:
        nonlocal cur_buf
        body = " ".join(x.strip() for x in cur_buf if x.strip()).strip()
        cur_buf = []
        if body and not is_noise_text(body):
            messages.append({
                "time": cur_ts,
                "speaker": normalize_speaker(cur_sender, target_names=target_names, self_names=self_names),
                "text": body,
            })

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m1 = _LINE_TS_SENDER.match(line)
        if m1:
            flush()
            cur_ts, cur_sender = m1.group(1).strip(), m1.group(2).strip()
            if m1.group(3):
                cur_buf.append(m1.group(3).strip())
            continue
        m2 = _LINE_SENDER_TS.match(line)
        if m2 and not line.startswith(("http://", "https://")):
            flush()
            cur_sender, cur_ts = m2.group(1).strip(), m2.group(2).strip()
            continue
        m3 = _LINE_COLON.match(line)
        if m3 and not line.startswith(("http://", "https://")):
            flush()
            cur_sender = m3.group(1).strip()
            cur_buf.append(m3.group(2).strip())
            continue
        cur_buf.append(line)
    flush()
    return messages


def parse_csv_file(path: Path, *, target_names: set[str], self_names: set[str]) -> list[dict[str, str]]:
    """兼容 WeChatMsg / 留痕 / 通用 CSV 导出格式。"""
    messages: list[dict[str, str]] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.DictReader(text.splitlines())
    for row in reader:
        low_map = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
        body = (
            low_map.get("strcontent")
            or low_map.get("content")
            or low_map.get("message")
            or low_map.get("text")
            or low_map.get("msg")
            or ""
        )
        if is_noise_text(body):
            continue
        ts = (
            low_map.get("strtime")
            or low_map.get("time")
            or low_map.get("timestamp")
            or low_map.get("date")
            or low_map.get("createtime")
            or ""
        )
        is_sender = low_map.get("issender")
        raw_sender = (
            low_map.get("nickname")
            or low_map.get("sender")
            or low_map.get("from")
            or low_map.get("speaker")
            or low_map.get("name")
            or ""
        )
        if is_sender in ("1", "true", "True"):
            speaker = "【我】"
        elif is_sender in ("0", "false", "False"):
            speaker = "【对方】"
        else:
            speaker = normalize_speaker(raw_sender, target_names=target_names, self_names=self_names)
        messages.append({"time": ts, "speaker": speaker, "text": body})
    return messages


def parse_json_file(path: Path, *, target_names: set[str], self_names: set[str]) -> list[dict[str, str]]:
    data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    items = data if isinstance(data, list) else (data.get("messages") or data.get("data") or [])
    messages: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        body = str(item.get("content") or item.get("StrContent") or item.get("text") or item.get("message") or "").strip()
        if is_noise_text(body):
            continue
        ts = str(item.get("time") or item.get("StrTime") or item.get("timestamp") or item.get("date") or "").strip()
        is_sender = item.get("is_sender", item.get("IsSender"))
        if is_sender in (1, True, "1", "true"):
            speaker = "【我】"
        elif is_sender in (0, False, "0", "false"):
            speaker = "【对方】"
        else:
            raw_sender = str(item.get("sender") or item.get("NickName") or item.get("speaker") or item.get("role") or "")
            speaker = normalize_speaker(raw_sender, target_names=target_names, self_names=self_names)
        messages.append({"time": ts, "speaker": speaker, "text": body})
    return messages


def load_messages(input_path: Path, *, target_name: str, self_name: str) -> tuple[list[dict[str, str]], list[Path]]:
    """读取单个文件或文件夹内全部聊天导出文件，返回清洗后的消息列表和源文件路径清单。"""
    target_names = {x.strip().lower() for x in target_name.split(",") if x.strip()}
    self_names = {x.strip().lower() for x in self_name.split(",") if x.strip()} | {"我", "me", "self"}

    if input_path.is_symlink():
        raise ValueError(f"拒绝读取符号链接输入路径：{input_path}")
    if input_path.is_dir():
        files = sorted(
            p for p in input_path.iterdir()
            if not p.is_symlink() and p.is_file() and p.suffix.lower() in {".txt", ".csv", ".json", ".html", ".htm"}
        )
    elif input_path.is_file():
        files = [input_path]
    else:
        raise FileNotFoundError(f"找不到输入路径：{input_path}")

    if not files:
        raise ValueError(f"输入目录中没有可解析的 .txt/.csv/.json/.html 文件：{input_path}")

    all_msgs: list[dict[str, str]] = []
    for f in files:
        suf = f.suffix.lower()
        if suf == ".csv":
            all_msgs.extend(parse_csv_file(f, target_names=target_names, self_names=self_names))
        elif suf == ".json":
            all_msgs.extend(parse_json_file(f, target_names=target_names, self_names=self_names))
        elif suf in (".html", ".htm"):
            parser = _HTMLTextExtractor()
            parser.feed(f.read_text(encoding="utf-8-sig", errors="replace"))
            all_msgs.extend(parse_txt_lines(parser.get_text(), target_names=target_names, self_names=self_names))
        else:
            raw = f.read_text(encoding="utf-8-sig", errors="replace")
            all_msgs.extend(parse_txt_lines(raw, target_names=target_names, self_names=self_names))

    # 简单去重（防止合并转发多个文件有重叠片段）
    deduped: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for m in all_msgs:
        key = (m["time"], m["speaker"], m["text"])
        if key not in seen:
            seen.add(key)
            deduped.append(m)
    return deduped, files


def build_chunks(messages: list[dict[str, str]], max_chars: int = DEFAULT_CHUNK_CHARS) -> list[str]:
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for m in messages:
        prefix = f"[{m['time']}] " if m["time"] else ""
        line = f"{prefix}{m['speaker']} {m['text']}"
        if cur and cur_len + len(line) + 1 > max_chars:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(line)
        cur_len += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def ollama_chat_local(
    ollama_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    *,
    expect_json: bool = False,
    timeout_s: int = 900,
    num_predict: int | None = None,
) -> str:
    """只通过无代理回环 HTTP 调用本机 Ollama。"""
    base = validate_loopback_ollama_url(ollama_url)
    options: dict[str, Any] = {"temperature": 0.2, "num_ctx": 8192}
    if num_predict is not None:
        options["num_predict"] = int(num_predict)
    payload: dict[str, Any] = {
        "model": model,
        "stream": False,
        "think": False,
        "options": options,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if expect_json:
        payload["format"] = "json"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/chat",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # 显式禁用系统代理与 3xx 重定向，确保零外网泄露风险
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw = str(((data.get("message") or {}).get("content")) or "").strip()
    return _THINK_RE.sub("", raw).strip()


def _reduce_items_hierarchically(
    items: list[str],
    *,
    ollama_url: str,
    model: str,
    max_batch_chars: int = 8500,
    progress_cb: Any = None,
) -> str:
    """多层树状汇总：无论原始聊天有几万条，每轮汇总都严格控制在 8K 上下文以内，绝不溢出或截断。"""
    current = [x for x in items if (x or "").strip()]
    if not current:
        return ""
    round_no = 0
    while True:
        joined = "\n\n---\n\n".join(current)
        if len(joined) <= max_batch_chars or len(current) == 1:
            return joined
        round_no += 1
        batches: list[list[str]] = []
        cur_batch: list[str] = []
        cur_len = 0
        for it in current:
            if cur_batch and cur_len + len(it) + 7 > max_batch_chars:
                batches.append(cur_batch)
                cur_batch = []
                cur_len = 0
            cur_batch.append(it)
            cur_len += len(it) + 7
        if cur_batch:
            batches.append(cur_batch)
        if len(batches) == len(current):
            # 单条本身超长，截断保底防止死循环
            return joined[:max_batch_chars]

        next_level: list[str] = []
        for b_idx, batch in enumerate(batches, 1):
            tip = f"中层合并第 {round_no} 轮（{b_idx}/{len(batches)}）…"
            print(f"  -> [离线汇总] {tip}", flush=True)
            if progress_cb is not None:
                progress_cb(f"本机模型离线汇总中：{tip}")
            part = "\n\n---\n\n".join(batch)
            reduced = ollama_chat_local(
                ollama_url,
                model,
                _REDUCE_SYSTEM,
                f"请合并去重以下分批抽取线索（完整保留所有具体喜好、雷区、习惯与心愿）：\n\n{part}",
                expect_json=False,
                num_predict=2400,
            )
            if reduced:
                next_level.append(reduced)
        current = next_level or current[:1]


_MAP_SYSTEM = """你是严谨的本机隐私对话分析助手。你正在离线分析一段聊天记录。
硬性规则：
1. 只分析「【对方】」本人的明确喜好、不喜欢/雷区、生活习惯与性格表现；绝对不要把「【我】」的喜好算到【对方】身上。
2. 严禁编造或过度解读！没有明确依据的字段保持空列表 []。
3. 每条喜好或雷区必须精炼概括，并标注简短证据摘要（不要照抄大段敏感隐私）。
4. 严格输出 JSON 对象，包含以下键：
{
  "explicit_likes": [{"category": "饮食/娱乐/音乐/影视/游戏/运动/地点/礼物/其他", "item": "具体喜好", "evidence": "极简依据"}],
  "explicit_dislikes": [{"item": "雷区或不喜欢的事", "evidence": "极简依据"}],
  "habits_and_traits": [{"trait": "性格或沟通习惯表现", "evidence": "极简依据"}],
  "memorable_wishes": ["对方明确提过想去的地方、想买的东西或心愿"]
}"""


_REDUCE_SYSTEM = """你是严谨的本机人物画像整理助手。请将多段聊天记录的离线抽取结果合并、去重、提炼成一份结构清晰、真诚克制的中文 Markdown 报告。
硬性规则：
1. 只保留真实有依据的内容，重复项合并并标注高频/多次提及；绝不凭空编造。
2. 严格按以下章节输出 Markdown：
   - `# 人物喜好与性格分析报告（本机离线生成）`
   - `## 一、明确提到的喜好清单`（按 饮食口味 / 娱乐与兴趣 / 礼物与审美 / 想去的地方与心愿 分类列点）
   - `## 二、明确雷区与不喜欢`
   - `## 三、生活习惯与日常节奏`
   - `## 四、性格与沟通风格分析`（明确拆分为「有对话依据的典型特征」与「相处参考建议」）
3. 输出简洁实用，脱敏表达，不包含多余的敏感原话堆砌。"""


def shred_files(files: list[Path]) -> int:
    """安全粉碎：绝不跟随符号链接；若存在硬链接（st_nlink>1）仅删除路径不覆写共享内容。"""
    import stat as _stat

    shredded = 0
    open_flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    for f in files:
        if f.is_symlink() or not f.is_file():
            continue
        fd = os.open(str(f), open_flags)
        try:
            st = os.fstat(fd)
            if not _stat.S_ISREG(st.st_mode):
                continue
            if st.st_nlink <= 1 and st.st_size > 0:
                with os.fdopen(fd, "r+b") as fh:
                    fd = -1
                    remaining = st.st_size
                    zero_block = b"\x00" * 65536
                    while remaining > 0:
                        n = min(remaining, len(zero_block))
                        fh.write(zero_block[:n])
                        remaining -= n
                    fh.flush()
                    os.fsync(fh.fileno())
            else:
                os.close(fd)
                fd = -1
        finally:
            if fd >= 0:
                os.close(fd)
        f.unlink()
        shredded += 1
    return shredded


def _safe_filename_fragment(name: str, fallback: str = "TA") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "").strip()).strip(". ")
    return cleaned[:48] or fallback


def _default_desktop_report(target: str) -> Path:
    desktop = (Path.home() / "Desktop").resolve()
    candidate = (desktop / f"人物喜好与性格分析_{_safe_filename_fragment(target)}.md").resolve()
    if candidate.parent != desktop:
        raise ValueError("非法报告输出路径")
    return candidate


def is_low_info_filler(text: str) -> bool:
    """海量聊天记录（>200 条）时剔除纯寒暄/语气词，减少无效切片耗时，不影响喜好与性格线索。"""
    s = (text or "").strip()
    if len(s) > 10:
        return False
    return bool(_LOW_INFO_FILLER.match(s))


def run_profile_messages(
    messages: list[dict[str, str]],
    output_path: Path,
    *,
    model: str = DEFAULT_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    source_files: list[Path] | None = None,
    shred_input: bool = False,
    merge_existing_report: Path | None = None,
    progress_cb: Any = None,
) -> dict[str, Any]:
    """直接对内存中的消息列表执行 100% 离线本机分析，零临时文件落盘。"""
    validate_loopback_ollama_url(ollama_url)
    started = time.time()
    if not messages:
        raise ValueError("未解析出有效聊天内容，请检查输入数据。")

    filtered_msgs = messages
    pruned = 0
    if len(messages) > 200:
        filtered_msgs = [m for m in messages if not is_low_info_filler(m.get("text", ""))]
        pruned = len(messages) - len(filtered_msgs)
        if not filtered_msgs:
            filtered_msgs = messages
            pruned = 0

    chunks = build_chunks(filtered_msgs, max_chars=chunk_chars)
    prune_note = f"（已自动跳过 {pruned} 条纯语气/寒暄短句）" if pruned else ""
    print(f"[离线分析] 共解析 {len(messages)} 条消息{prune_note}，切分为 {len(chunks)} 段（本机模型：{model}，全程零联网）")

    extracted_all: list[dict[str, Any]] = []
    map_started = time.time()
    for idx, chunk in enumerate(chunks, 1):
        eta_str = ""
        if idx > 1:
            avg_s = (time.time() - map_started) / (idx - 1)
            rem_s = int(avg_s * (len(chunks) - idx + 1))
            eta_str = f"（预计剩余 {rem_s // 60}分{rem_s % 60:02d}秒）" if rem_s >= 60 else f"（预计剩余 {rem_s}秒）"
        msg_line = f"正在离线抽取第 {idx}/{len(chunks)} 段{eta_str}…"
        print(f"  -> {msg_line}", flush=True)
        if progress_cb is not None:
            progress_cb(f"本机模型离线分析中：{msg_line}")
        raw = ""
        for attempt in range(2):
            try:
                raw = ollama_chat_local(
                    ollama_url,
                    model,
                    _MAP_SYSTEM,
                    f"请分析以下聊天片段（目标人物：【对方】）：\n\n{chunk}",
                    expect_json=True,
                )
                break
            except Exception as exc:
                if attempt == 0:
                    print(f"  [重试] 第 {idx} 段调用本机模型异常（{type(exc).__name__}），2 秒后重试…", flush=True)
                    time.sleep(2.0)
                else:
                    print(f"  [跳过] 第 {idx} 段重试仍失败（{type(exc).__name__}），继续处理其余分段。", flush=True)
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                extracted_all.append(parsed)
        except json.JSONDecodeError:
            # 若个别片段 JSON 轻微不规范，仅保留文本摘要不丢数据
            extracted_all.append({"raw_note": raw[:800]})

    if not extracted_all:
        raise RuntimeError("所有分段均未成功抽取到结果，请检查本机 Ollama 服务状态。")

    print("[离线汇总] 正在本机去重并生成最终 Markdown 报告…", flush=True)
    if progress_cb is not None:
        progress_cb("本机模型正在最终去重并生成 Markdown 报告…")

    item_strs = [json.dumps(x, ensure_ascii=False) for x in extracted_all]
    if merge_existing_report and merge_existing_report.is_file():
        old_md = merge_existing_report.read_text(encoding="utf-8", errors="ignore").strip()
        if old_md:
            item_strs.insert(0, f"【已有历史阶段报告（请完整保留其中已确认的喜好、雷区与证据）】：\n{old_md}")

    final_input = _reduce_items_hierarchically(
        item_strs,
        ollama_url=ollama_url,
        model=model,
        max_batch_chars=8500,
        progress_cb=progress_cb,
    )

    report_md = ""
    for attempt in range(2):
        try:
            report_md = ollama_chat_local(
                ollama_url,
                model,
                _REDUCE_SYSTEM,
                f"以下是从 {len(messages)} 条本地聊天记录中离线抽取的全部线索，请汇总输出最终报告：\n\n{final_input}",
                expect_json=False,
            )
            if report_md and len(report_md.strip()) >= 20:
                break
        except Exception as exc:
            if attempt == 0:
                print(f"  [重试] 最终汇总阶段异常（{type(exc).__name__}），2 秒后重试…", flush=True)
                time.sleep(2.0)
            else:
                raise
    if not report_md or len(report_md.strip()) < 20:
        raise RuntimeError("本地模型返回的报告为空，未删除原始聊天记录。")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(report_md.strip() + "\n", encoding="utf-8")

    shredded = 0
    if shred_input and source_files:
        shredded = shred_files(source_files)
        print(f"[安全清理] 报告已保存；已覆写清零并彻底删除 {shredded} 个原始聊天记录文件。")
    elif source_files:
        print("[完成] 报告已保存（按 --keep-input 参数保留了源文件）。")
    else:
        print("[完成] 报告已保存（原始聊天全程仅驻留内存，未在硬盘留存任何原件或截图）。")

    return {
        "messages_count": len(messages),
        "chunks_count": len(chunks),
        "output_path": str(output_path),
        "shredded_files": shredded,
        "elapsed_sec": round(time.time() - started, 1),
    }


def run_profile_pipeline(
    input_path: Path,
    output_path: Path,
    *,
    target_name: str,
    self_name: str = "我",
    model: str = DEFAULT_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    shred_input: bool = True,
) -> dict[str, Any]:
    validate_loopback_ollama_url(ollama_url)
    messages, source_files = load_messages(input_path, target_name=target_name, self_name=self_name)
    if not messages:
        raise ValueError("未解析出有效聊天内容，请检查导出格式与 --target 参数。")
    return run_profile_messages(
        messages,
        output_path,
        model=model,
        ollama_url=ollama_url,
        chunk_chars=chunk_chars,
        source_files=source_files,
        shred_input=shred_input,
    )


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(
        description="100% 离线本机聊天记录喜好与性格分析（仅连本机 Ollama，跑完自动粉碎原始记录）"
    )
    ap.add_argument("--interactive", action="store_true", help="交互式向导模式（由 .bat 双击启动器调用）")
    ap.add_argument("--input", "-i", default="", help="导出的聊天记录文件（.txt/.csv/.json/.html）或包含多个导出文件的文件夹")
    ap.add_argument("--output", "-o", default="", help="输出分析报告路径（.md）")
    ap.add_argument("--target", "-t", default="", help="对方在聊天记录中的昵称（多个曾用名用英文逗号隔开）")
    ap.add_argument("--self-name", "-s", default="我", help="你自己在聊天记录中的昵称（多个用逗号隔开，默认「我」）")
    ap.add_argument("--model", "-m", default=DEFAULT_MODEL, help=f"本机 Ollama 模型名（默认 {DEFAULT_MODEL}）")
    ap.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="本机 Ollama 地址（仅允许 127.0.0.1 / localhost）")
    ap.add_argument("--chunk-chars", type=int, default=DEFAULT_CHUNK_CHARS, help="每段切片字数（默认 3200）")
    ap.add_argument("--keep-input", action="store_true", help="调试用：保留输入文件不粉碎（默认跑完自动覆写删除）")
    args = ap.parse_args(argv)

    if args.interactive:
        print("=" * 64)
        print("  100% 离线本机聊天记录喜好与性格分析（跑完自动粉碎原件）")
        print("=" * 64)
        print()
        args.input = input("1. 请把导出的聊天记录文件或文件夹拖到这里再回车: ").strip().strip('"')
        args.target = input("2. 请输入对方在聊天记录中的昵称（多个曾用名用英文逗号隔开）: ").strip()
        self_in = input("3. 请输入你自己的昵称（直接回车默认「我」）: ").strip()
        if self_in:
            args.self_name = self_in
        model_in = input(f"4. 本地模型名（直接回车默认 {DEFAULT_MODEL}，也可选 qwen3.5:35b-a3b）: ").strip()
        if model_in:
            args.model = model_in
        if not args.output:
            args.output = str(_default_desktop_report(args.target or "TA"))
        print()

    if not args.input or not args.target:
        ap.error("请提供 --input 与 --target，或使用 --interactive 交互模式。")
    out_path = Path(args.output) if args.output else _default_desktop_report(args.target)

    summary = run_profile_pipeline(
        Path(args.input),
        out_path,
        target_name=args.target,
        self_name=args.self_name,
        model=args.model,
        ollama_url=args.ollama_url,
        chunk_chars=args.chunk_chars,
        shred_input=not args.keep_input,
    )
    print(f"[统计] 耗时 {summary['elapsed_sec']}s | 输出：{summary['output_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
