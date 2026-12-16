#!/usr/bin/env python3
"""沙箱容器内执行的独立脚本：接收 JSON 任务，执行代码并输出一行 JSON 结果。

任务来源：优先取命令行参数 argv[1]（docker exec 经 argv 传递，跨平台可靠）；
无参数时从 stdin 逐行读取（兼容旧协议/手工测试）。
任务格式（一行 JSON）：{"id": "...", "code": "...", "timeout": 30}
结果格式（一行 JSON）：{"id": ..., "ok": bool, "stdout": str, "stderr": str,
  "error": str|None, "files": [{"name", "b64", "mime"}]}

产出文件：代码把要给用户的文件保存到环境变量 SANDBOX_OUT 指向的目录
（每任务独立，执行后收集并清空）；图片由上层直接发到会话。

注意：本文件不 import botheart 的任何模块，只依赖 Python 标准库，
由 docker/Dockerfile.sandbox 复制进镜像（/app/runner.py）作为容器入口。
"""

import base64
import itertools
import json
import mimetypes
import os
import shutil
import stat
import subprocess
import sys
import threading

# 各输出流截断上限（字节）
MAX_OUTPUT = 64 * 1024
# 产出文件：单文件 / 总量 / 数量上限（base64 前）
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_FILES = 5
OUT_ROOT = "/tmp/sandbox_out"

# 执行前注入：matplotlib 无头后端与中文字体（库不存在则跳过；输出目录由 run_task 建好）
_PREAMBLE = (
    "try:\n"
    "    import matplotlib\n"
    "    matplotlib.use('Agg')\n"
    "    matplotlib.rcParams['font.sans-serif'] = ['Noto Sans CJK SC', 'DejaVu Sans']\n"
    "    matplotlib.rcParams['axes.unicode_minus'] = False\n"
    "except ImportError:\n"
    "    pass\n"
)


def truncate(text: str) -> str:
    """将输出截断到 MAX_OUTPUT 字节以内（按 UTF-8 字节数截断，避免截断非法字符）。"""
    data = text.encode("utf-8", errors="replace")
    if len(data) <= MAX_OUTPUT:
        return text
    return data[:MAX_OUTPUT].decode("utf-8", errors="ignore")


MAX_SCAN_ENTRIES = 1024


def _read_bounded_stream(stream, buf: bytearray, limit: int) -> None:
    """增量排空子进程管道，超出上限后继续丢弃避免子进程阻塞且防止 OOM。"""
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            remaining = limit - len(buf)
            if remaining > 0:
                buf.extend(chunk[:remaining])
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def collect_files(out_dir: str) -> list[dict]:
    """收集任务产出文件为 base64 列表；使用 dir_fd + O_NOFOLLOW + fstat 防符号链接 TOCTOU。"""
    files: list[dict] = []
    total = 0
    if not os.path.isdir(out_dir):
        return files
    use_dir_fd = hasattr(os, "O_DIRECTORY") and os.name == "posix"
    dir_fd = None
    try:
        if use_dir_fd:
            dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
            dir_fd = os.open(out_dir, dir_flags)
            with os.scandir(dir_fd) as it:
                names = sorted(entry.name for entry in itertools.islice(it, MAX_SCAN_ENTRIES))
        else:
            with os.scandir(out_dir) as it:
                names = sorted(entry.name for entry in itertools.islice(it, MAX_SCAN_ENTRIES))
    except OSError:
        if dir_fd is not None:
            os.close(dir_fd)
        return files

    try:
        for name in names:
            if len(files) >= MAX_FILES or total >= MAX_TOTAL_BYTES:
                break
            if "/" in name or "\\" in name or name in (".", ".."):
                continue
            try:
                if use_dir_fd and dir_fd is not None:
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                    fd = os.open(name, flags, dir_fd=dir_fd)
                else:
                    path = os.path.join(out_dir, name)
                    if os.path.islink(path):
                        continue
                    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    continue
                size = st.st_size
                if size == 0 or size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
                    continue
                with os.fdopen(fd, "rb", closefd=True) as f:
                    fd = -1
                    raw = f.read(MAX_FILE_BYTES + 1)
                if not raw or len(raw) > MAX_FILE_BYTES or total + len(raw) > MAX_TOTAL_BYTES:
                    continue
                b64 = base64.b64encode(raw).decode("ascii")
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                files.append({"name": name, "b64": b64, "mime": mime})
                total += len(raw)
            except OSError:
                continue
            finally:
                if fd >= 0:
                    os.close(fd)
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    return files


def run_task(task: dict) -> dict:
    """执行单个任务：用子进程跑 code，捕获输出、错误与产出文件。"""
    import math
    import re as _re

    raw_task_id = str(task.get("id") or "")
    if not _re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_task_id):
        return {"id": raw_task_id, "ok": False, "stdout": "", "stderr": "", "error": "非法 task_id", "files": []}
    task_id = raw_task_id
    code = task.get("code") or ""
    raw_timeout = task.get("timeout")
    try:
        timeout = float(30 if raw_timeout is None else raw_timeout)
    except (TypeError, ValueError):
        timeout = 30.0
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 1800:
        timeout = 30.0
    # 每任务独立输出目录：执行后收集并删除，池化容器复用不串文件
    out_dir = os.path.join(OUT_ROOT, task_id)
    os.makedirs(out_dir, exist_ok=True)
    safe_env_keys = ("PATH", "LANG", "LC_ALL", "TZ", "HOME", "TMPDIR", "MPLCONFIGDIR", "FONTCONFIG_PATH", "XDG_CACHE_HOME")
    env = {k: os.environ[k] for k in safe_env_keys if k in os.environ}
    env["SANDBOX_OUT"] = out_dir
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, '-I', '-c', _PREAMBLE + code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,  # 独立进程组：结束时整组清理，孙进程不残留
        )
        out_buf = bytearray()
        err_buf = bytearray()
        t_out = threading.Thread(target=_read_bounded_stream, args=(proc.stdout, out_buf, MAX_OUTPUT), daemon=True)
        t_err = threading.Thread(target=_read_bounded_stream, args=(proc.stderr, err_buf, MAX_OUTPUT), daemon=True)
        t_out.start()
        t_err.start()
        try:
            proc.wait(timeout=timeout)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            result = {
                "id": task_id,
                "ok": proc.returncode == 0,
                "stdout": truncate(out_buf.decode("utf-8", errors="replace")),
                "stderr": truncate(err_buf.decode("utf-8", errors="replace")),
                "error": None,
            }
        except subprocess.TimeoutExpired:
            result = {
                "id": task_id,
                "ok": False,
                "stdout": "",
                "stderr": "",
                "error": f"执行超时（{timeout:.0f}s）",
            }
    except Exception as exc:
        # 兜底：任何异常都作为失败结果返回，不让容器内脚本崩溃
        result = {
            "id": task_id,
            "ok": False,
            "stdout": "",
            "stderr": "",
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        # start_new_session 使子进程 PID 成为组 ID，主进程退出后组仍可能存活。
        if proc is not None:
            try:
                import signal

                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                proc.wait()
    result["files"] = collect_files(out_dir)
    shutil.rmtree(out_dir, ignore_errors=True)
    return result


def main() -> int:
    """主入口：任务来自 argv[1] 或 stdin；逐行处理直到输入结束。"""
    tasks = []
    if len(sys.argv) > 1:
        tasks.append(sys.argv[1])
    else:
        stdin = sys.stdin.buffer
        for raw in stdin:
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                tasks.append(line)

    stdout = sys.stdout.buffer
    for line in tasks:
        try:
            task = json.loads(line)
        except json.JSONDecodeError:
            # 非法输入行直接跳过，保持健壮
            continue
        result = run_task(task)
        stdout.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
        stdout.flush()
    if not tasks:
        # 容器内以 PID 1 常驻：无任务时保持存活，等待 docker exec 携带 argv 执行
        import time as _time

        while True:
            _time.sleep(3600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
