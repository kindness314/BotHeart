#!/usr/bin/env python3
"""沙箱容器内执行的独立脚本：接收 JSON 任务，执行代码并输出一行 JSON 结果。

任务来源：优先取命令行参数 argv[1]（docker exec 经 argv 传递，跨平台可靠）；
无参数时从 stdin 逐行读取（兼容旧协议/手工测试）。
任务格式（一行 JSON）：{"id": "...", "code": "...", "timeout": 30}
结果格式（一行 JSON）：{"id": ..., "ok": bool, "stdout": str, "stderr": str, "error": str|None}

注意：本文件不 import botheart 的任何模块，只依赖 Python 标准库，
由 docker/Dockerfile.sandbox 复制进镜像（/app/runner.py）作为容器入口。
"""

import json
import subprocess
import sys

# 各输出流截断上限（字节）
MAX_OUTPUT = 64 * 1024


def truncate(text: str) -> str:
    """将输出截断到 MAX_OUTPUT 字节以内（按 UTF-8 字节数截断，避免截断非法字符）。"""
    data = text.encode("utf-8", errors="replace")
    if len(data) <= MAX_OUTPUT:
        return text
    return data[:MAX_OUTPUT].decode("utf-8", errors="ignore")


def run_task(task: dict) -> dict:
    """执行单个任务：用子进程跑 code，捕获输出与错误。"""
    task_id = task.get("id")
    code = task.get("code") or ""
    timeout = float(task.get("timeout") or 30)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "id": task_id,
            "ok": proc.returncode == 0,
            "stdout": truncate(proc.stdout),
            "stderr": truncate(proc.stderr),
            "error": None,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "id": task_id,
            "ok": False,
            "stdout": truncate(exc.stdout or ""),
            "stderr": truncate(exc.stderr or ""),
            "error": f"执行超时（{timeout:.0f}s）",
        }
    except Exception as exc:
        # 兜底：任何异常都作为失败结果返回，不让容器内脚本崩溃
        return {
            "id": task_id,
            "ok": False,
            "stdout": "",
            "stderr": "",
            "error": f"{type(exc).__name__}: {exc}",
        }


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
