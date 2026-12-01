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
import json
import mimetypes
import os
import shutil
import subprocess
import sys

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


def collect_files(out_dir: str) -> list[dict]:
    """收集任务产出文件为 base64 列表；超限文件跳过。"""
    files: list[dict] = []
    total = 0
    if not os.path.isdir(out_dir):
        return files
    for name in sorted(os.listdir(out_dir)):
        if len(files) >= MAX_FILES or total >= MAX_TOTAL_BYTES:
            break
        path = os.path.join(out_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            # islink 先拦:符号链接可把容器内任意文件(/proc、/etc)打包外带
            continue
        size = os.path.getsize(path)
        if size == 0 or size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
            continue
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        files.append({"name": name, "b64": b64, "mime": mime})
        total += size
    return files


def run_task(task: dict) -> dict:
    """执行单个任务：用子进程跑 code，捕获输出、错误与产出文件。"""
    task_id = task.get("id")
    code = task.get("code") or ""
    timeout = float(task.get("timeout") or 30)
    # 每任务独立输出目录：执行后收集并删除，池化容器复用不串文件
    out_dir = os.path.join(OUT_ROOT, str(task_id))
    os.makedirs(out_dir, exist_ok=True)
    env = dict(os.environ, SANDBOX_OUT=out_dir)
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, '-I', '-c', _PREAMBLE + code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            start_new_session=True,  # 独立进程组：结束时整组清理，孙进程不残留
        )
        try:
            out, err = proc.communicate(timeout=timeout)
            result = {
                "id": task_id,
                "ok": proc.returncode == 0,
                "stdout": truncate(out),
                "stderr": truncate(err),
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
