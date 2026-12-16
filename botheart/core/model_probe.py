"""LLM 端点模型自检与自动适配。

背景：换供应商/网关下架模型时，配置里的模型名会变成无效值，运行时才 400/404，
表现为「消息没回复」而无明显提示（实测踩过：视觉模型名不匹配导致图片全部丢失）。

做法：启动后台探测一次
1. GET {base_url}/models 拿可用模型与能力（是否支持图片输入）
2. 每个已配置角色（chat/think/vision）用 1 token 的最小推理探测是否真能用
   （有的端点不在 /models 里列出别名，但请求能路由成功，例如 deepseek-chat → deepseek-flash）
3. 不可用 → 按能力自动换成端点上的可用模型；视觉找不到支持图片的模型则关闭视觉
   （调用方自动退回 NapCat OCR），绝不把无效配置留在运行期

探测结果写入 LAST_REPORT，由 /api/status 暴露给面板。
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import httpx
from openai import AsyncOpenAI

from botheart.guardrails import GuardrailBlocked, get_guardrails, is_pro_model

log = logging.getLogger(__name__)

# 最近一次自检结果（面板状态接口读取；None 表示尚未探测）
LAST_REPORT: dict[str, Any] | None = None

_FAST_HINTS = ("flash", "mini", "fast", "lite", "turbo")

# 自动改写的角色 → .env 键（与面板保持一致）
_ENV_KEYS = {
    "chat": "BOTHEART_LLM_CHAT_MODEL",
    "think": "BOTHEART_LLM_THINK_MODEL",
    "vision": "BOTHEART_VISION_MODEL",
}


def _persist(path: Any, values: dict[str, str]) -> None:
    """把自动适配结果写回 .env（原位更新已有键，缺失则追加）。

    只写通过探测的模型名，且做字符白名单校验，避免污染配置文件。
    写失败只告警：运行期已生效，不影响本次启动。
    """
    try:
        if not path.exists():
            return
        safe = {k: v for k, v in values.items() if v and re.fullmatch(r"[\w./@:-]+", v)}
        if not safe:
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        out, seen = [], set()
        for line in lines:
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                key = s.partition("=")[0].strip()
                if key in safe:
                    out.append(f"{key}={safe[key]}")
                    seen.add(key)
                    continue
            out.append(line)
        for key, val in safe.items():
            if key not in seen:
                out.append(f"{key}={val}")
        payload = "\n".join(out) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            if os.name != "nt":
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            try:
                tmp.replace(path)
            except OSError:
                # bind mount 不支持原子替换（Device busy）→ 直接覆盖并保持最小权限
                path.write_text(payload, encoding="utf-8")
                if os.name != "nt":
                    try:
                        os.chmod(path, 0o600)
                    except OSError:
                        pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        log.info("模型自检结果已写回 %s: %s", path, safe)
    except Exception:
        log.warning("模型自检结果写回配置失败（运行期已生效）", exc_info=True)


async def list_models(base_url: str, api_key: str, timeout: float = 15.0) -> list[dict]:
    """端点可用模型列表：[{id, image}]；取不到返回空列表。"""
    url = base_url.rstrip("/") + "/models"
    try:
        async with get_guardrails().request(base_url, operation="models", billable=False):
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
                resp.raise_for_status()
                payload = resp.json()
    except GuardrailBlocked:
        raise
    except Exception as exc:
        log.warning("模型列表获取失败: %s (%s)", url, exc)
        return []
    items: list[dict] = []
    for m in payload.get("data") or []:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        # OpenAI 原生味道的 input_modalities，与旧版 modalities.input 两种都兼容
        modalities = m.get("input_modalities") or (m.get("modalities") or {}).get("input") or []
        items.append({"id": str(m["id"]), "image": "image" in modalities})
    return items


async def model_works(base_url: str, api_key: str, model: str, timeout: float = 30.0) -> bool:
    """最小推理探测：能拿到 200 即视为可用（输出内容不重要）。"""
    if not model:
        return False
    try:
        async with get_guardrails().request(base_url, model, "chat") as call:
            client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=0)
            resp = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=1,
            )
            call.record_usage(getattr(resp, "usage", None))
        return True
    except GuardrailBlocked:
        raise
    except Exception as exc:
        log.info("模型探测失败: %s (%s)", model, exc)
        return False


def choose_fallback(models: list[dict], need_image: bool, configured: str = "") -> str:
    """按能力选替代模型；同族优先，其次偏快的小模型，最后取第一个可用。"""
    candidates = [m["id"] for m in models if not need_image or m["image"]]
    if not candidates:
        return ""
    family = configured.split("/")[-1].split("-")[0].lower() if configured else ""

    def score(item: tuple[int, str]) -> tuple[int, int, int]:
        idx, mid = item
        same_family = 0 if family and family in mid.lower() else 1
        fast = 0 if any(h in mid.lower() for h in _FAST_HINTS) else 1
        return (same_family, fast, idx)

    return sorted(enumerate(candidates), key=score)[0][1]


_PNG_1PX = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


async def vision_works(base_url: str, api_key: str, model: str, timeout: float = 45.0) -> bool:
    """图片探测：端点模型列表声称支持图片也可能实际 400，用 1x1 PNG 真打一次。"""
    if not model:
        return False
    try:
        kwargs: dict = {}
        if "deepseek" in model:
            kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
        async with get_guardrails().request(base_url, model, "vision") as call:
            client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=0)
            resp = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": [
                    {"type": "text", "text": "看图"},
                    {"type": "image_url", "image_url": {"url": _PNG_1PX}},
                ]}],
                max_tokens=8,
                **kwargs,
            )
            call.record_usage(getattr(resp, "usage", None))
        return True
    except GuardrailBlocked:
        raise
    except Exception as exc:
        log.info("视觉模型探测失败: %s (%s)", model, exc)
        return False


async def probe_and_apply(
    settings: Any, base_url: str | None = None, api_key: str | None = None, env_path: str = ".env"
) -> dict:
    """门禁拒绝立即停止整轮探测，并保留所有角色配置。"""
    global LAST_REPORT
    original = {name: getattr(settings, name) for name in (
        "llm_chat_model", "llm_think_model", "vision_model"
    )}
    try:
        service = get_guardrails()
        service.check_open()
        for model in original.values():
            service.check_model(model, block_pro=getattr(settings, "llm_block_pro", None))
        return await _probe_and_apply(settings, base_url, api_key, env_path)
    except GuardrailBlocked as exc:
        for name, value in original.items():
            setattr(settings, name, value)
        LAST_REPORT = {
            "base_url": base_url or settings.llm_base_url,
            "endpoint_ok": False, "roles": {}, "paused": True,
            "warnings": [f"模型自检已暂停：{exc}"],
        }
        raise


async def _probe_and_apply(
    settings: Any, base_url: str | None = None, api_key: str | None = None, env_path: str = ".env"
) -> dict:
    """探测并对不可用的配置自动改配（原地修改 settings + 回写 .env），返回报告。"""
    global LAST_REPORT
    base = base_url or settings.llm_base_url
    key = api_key or settings.llm_api_key
    report: dict[str, Any] = {"base_url": base, "endpoint_ok": False, "roles": {}, "warnings": []}
    if not key:
        report["warnings"].append("未配置 API Key，跳过模型自检")
        LAST_REPORT = report
        return report

    models = await list_models(base, key)
    if not models:
        report["warnings"].append("端点模型列表不可用，跳过自检（运行时仍可直接请求）")
        LAST_REPORT = report
        return report
    report["endpoint_ok"] = True
    report["available"] = [m["id"] for m in models]
    probe_timeout = float(getattr(settings, "llm_timeout_s", 90) or 90)
    if bool(getattr(settings, "llm_block_pro", False)):
        models = [m for m in models if not is_pro_model(m["id"])]

    async def resolve_text_role(role: str, configured: str) -> str:
        if not configured:
            report["roles"][role] = {"configured": "", "effective": "", "ok": False, "reason": "未配置"}
            return ""
        if await model_works(base, key, configured, probe_timeout):
            report["roles"][role] = {"configured": configured, "effective": configured, "ok": True, "reason": ""}
            return configured
        replacement = choose_fallback(models, False, configured)
        if replacement and replacement != configured and await model_works(base, key, replacement, probe_timeout):
            report["roles"][role] = {
                "configured": configured,
                "effective": replacement,
                "ok": True,
                "reason": f"原模型不可用，已自动切换为 {replacement}",
            }
            report["warnings"].append(f"{role}: {configured} 不可用 → 自动改用 {replacement}")
            log.warning("模型自动适配 %s: %s → %s", role, configured, replacement)
            return replacement
        report["roles"][role] = {
            "configured": configured,
            "effective": configured,
            "ok": False,
            "reason": "模型不可用且端点无可用替代，请求将失败",
        }
        report["warnings"].append(f"{role}: {configured} 不可用，且找不到替代模型")
        return configured

    settings.llm_chat_model = await resolve_text_role("chat", settings.llm_chat_model)
    settings.llm_think_model = await resolve_text_role("think", settings.llm_think_model)

    vision_cfg = settings.vision_model
    if vision_cfg:
        if await vision_works(base, key, vision_cfg, probe_timeout):
            report["roles"]["vision"] = {
                "configured": vision_cfg, "effective": vision_cfg, "ok": True, "reason": "",
            }
        else:
            replacement = choose_fallback(models, True, vision_cfg)
            if replacement and await vision_works(base, key, replacement, probe_timeout):
                settings.vision_model = replacement
                report["roles"]["vision"] = {
                    "configured": vision_cfg,
                    "effective": replacement,
                    "ok": True,
                    "reason": f"原模型不支持图片，已自动切换为 {replacement}",
                }
                report["warnings"].append(f"vision: {vision_cfg} 不可用 → 自动改用 {replacement}")
                log.warning("模型自动适配 vision: %s → %s", vision_cfg, replacement)
            else:
                settings.vision_model = ""
                report["roles"]["vision"] = {
                    "configured": vision_cfg,
                    "effective": "",
                    "ok": False,
                    "reason": "端点上没有支持图片的模型，视觉已关闭（回退 NapCat OCR）",
                }
                report["warnings"].append("vision: 无可用图片模型，已关闭视觉（回退 OCR）")
                log.warning("无可用图片模型，视觉已关闭（回退 OCR）")
    else:
        report["roles"]["vision"] = {"configured": "", "effective": "", "ok": False, "reason": "未配置（走 OCR 兜底）"}

    LAST_REPORT = report
    # 只回写真正变更过的项（原值可用时不动配置）
    changes: dict[str, str] = {}
    for role, env_key in _ENV_KEYS.items():
        info = report["roles"].get(role) or {}
        if info.get("ok") and info.get("effective") and info.get("configured") != info.get("effective"):
            changes[env_key] = info["effective"]
        elif role == "vision" and info.get("configured") and not info.get("ok"):
            changes[env_key] = ""  # 视觉不可用 → 清空，走 OCR 兜底
    if changes:
        _persist(Path(env_path), changes)
    log.info(
        "模型自检完成: chat=%s think=%s vision=%s",
        settings.llm_chat_model or "-", settings.llm_think_model or "-", settings.vision_model or "-",
    )
    return report
