"""Run each school query in a child process that can be killed at its deadline."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import asdict
from datetime import date
from threading import BoundedSemaphore
from time import monotonic

from botheart.ysu.queries import LEGACY_ACTIONS, NotConfiguredMeter, Query, SetupRequired, execute

_QUERY_TIMEOUT = 30.0
AGENDA_REPLY_BYTES = 512 * 1024
_COMMAND = (sys.executable, "-m", "botheart.ysu.worker")
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ysu")
_IN_FLIGHT = BoundedSemaphore(1)
_BUSY = "已有燕大查询正在处理，请稍后再试。"
_TIMEOUT = "燕大查询超时，请稍后再试。"
_UNAVAILABLE = "燕大校务服务暂时无法完成此查询，请稍后再试。"
CAS_LOGIN_REQUIRED = '燕大 CAS 授权失败，请在 BotHeart 安卓端的考试页完成认证，或在 Fedora 终端重新登录。'


def _execute_one(query: Query, credential_file: str, meter_account: str, deadline: float) -> str:
    try:
        return execute(query, credential_file, meter_account, deadline)
    except NotConfiguredMeter:
        return "尚未为燕大插件配置空调用电账号。"
    except SetupRequired:
        return "燕大 CAS 凭据文件不可用，请在本机重新生成或检查文件权限。"
    except ImportError:
        return "燕大查询依赖未安装，请在 BotHeart 的 Python 3.12 环境安装可选的 ysu-sdk。"
    except Exception as exc:
        if monotonic() >= deadline:
            return _TIMEOUT
        seen: set[int] = set()
        cur: BaseException | None = exc
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            kind = type(cur).__name__
            low = str(cur).lower()
            if kind == 'NotAuthenticatedError' or (
                kind == 'NotLoggedInError' and 'cas' in low and ('login' in low or 'expired' in low or 'redirect' in low)
            ):
                return CAS_LOGIN_REQUIRED
            cur = cur.__cause__ or cur.__context__
        return _UNAVAILABLE


def _run_process(payload: bytes, deadline: float, reply_limit: int = 64 * 1024) -> str:
    try:
        if monotonic() >= deadline:
            return _TIMEOUT
        secret_suffixes = ('_API_KEY', '_KEY', '_SECRET', '_SECRET_KEY', '_TOKEN', '_PASSWORD', '_PWD', '_PASS', '_PASSPHRASE', '_COOKIE', '_CREDENTIAL')
        env = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith((
                "BOTHEART_", "QDRANT__", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_",
                "GITHUB_", "GEMINI_", "SILICONFLOW_", "AWS_",
            ))
            and not any(key.upper().endswith(s) for s in secret_suffixes)
        }
        with subprocess.Popen(_COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env) as process:
            try:
                stdout, _ = process.communicate(payload, timeout=max(0, deadline - monotonic()))
            except BaseException as exc:
                process.kill()
                process.communicate()
                if isinstance(exc, subprocess.TimeoutExpired):
                    return _TIMEOUT
                raise
            if process.returncode or len(stdout) > reply_limit:
                return _UNAVAILABLE
        result = json.loads(stdout)
        return result if isinstance(result, str) else _UNAVAILABLE
    except (OSError, ValueError):
        return _UNAVAILABLE
    finally:
        _IN_FLIGHT.release()


async def run(query: Query) -> str:
    from botheart.config import settings

    return await run_configured(query, credential_file=settings.ysu_credential_file,
                                meter_account=settings.ysu_meter_account, allow_legacy_http=settings.ysu_allow_legacy_http)


async def run_configured(query: Query, *, credential_file: str, meter_account: str, allow_legacy_http: bool) -> str:
    if query.action in LEGACY_ACTIONS and not allow_legacy_http:
        return "该查询使用校方旧版 HTTP 接口，需由运行者在可信网络上明确启用。"
    if not _IN_FLIGHT.acquire(blocking=False):
        return _BUSY
    deadline = monotonic() + _QUERY_TIMEOUT
    try:
        data = asdict(query)
        for key in ("day", "end"):
            if data[key] is not None:
                data[key] = data[key].isoformat()
        payload = json.dumps({"query": data, "credential_file": credential_file,
                              "meter_account": meter_account, "deadline": deadline}).encode()
        reply_limit = AGENDA_REPLY_BYTES if query.action == 'agenda-snapshot' else 64 * 1024
        future = asyncio.get_running_loop().run_in_executor(_EXECUTOR, _run_process, payload, deadline, reply_limit)
    except Exception:
        _IN_FLIGHT.release()
        return _UNAVAILABLE
    # The supervisor continues to the deadline if the inbound turn is canceled.
    return await asyncio.shield(future)


def _child() -> None:
    try:
        payload = json.load(sys.stdin.buffer)
        data = payload["query"]
        for key in ("day", "end"):
            if data[key] is not None:
                data[key] = date.fromisoformat(data[key])
        with redirect_stdout(sys.stderr):
            result = _execute_one(Query(**data), payload["credential_file"], payload["meter_account"], payload["deadline"])
    except Exception:
        result = _UNAVAILABLE
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))


if __name__ == "__main__":
    _child()
