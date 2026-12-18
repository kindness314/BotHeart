"""Phone Agent Phase 2：云端专用多步手机操控循环（规划 → 观测 → 动作 → 状态校验 → 反思 / 人工接管 Takeover）。

核心设计：
- 独立步骤预算（默认 12 步、封顶 20 步）与总时长预算（300 秒），不与普通聊天工具轮次互相拖垮。
- 每步通过 phone_actions 下发 ui_inspect / ui_act，并向手机实时推送 task_state（驱动顶部迷你胶囊 / 展开接管卡）。
- 防死循环反思：连续 2 步 state_hash 未变化或出现 A↔B 震荡时切换策略（滚动/返回/按需启用 Set-of-Mark 视觉）；反思 2 次仍无进展即收尾汇报。
- Takeover 人工接管：命中敏感页（银行/支付/密码/系统授权）或登录/验证码/风控时暂停，等待主人手动处理并点「继续」或「结束」。
- 视觉截图零落盘：SoM Base64 仅用于当轮内存模型请求，随即丢弃，绝不写入日志、历史或数据库。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from openai import AsyncOpenAI

from botheart.config import settings
from botheart.core.phone_actions import PhoneActionBroker, phone_actions
from botheart.core.phone_recipes import (
    match_deeplink_for_goal,
    phone_recipes,
    sanitize_skeleton_steps,
)
from botheart.guardrails import GuardrailBlocked, get_guardrails

log = logging.getLogger(__name__)

DEFAULT_TASK_BUDGET = 12
MAX_TASK_BUDGET = 20
MAX_TASK_WALL_SEC = 300.0
TAKEOVER_WAIT_SEC = 300.0
MAX_REFLECTIONS = 2

_TAKEOVER_HINTS = (
    "登录", "验证码", "滑块", "安全验证", "人脸识别", "指纹验证", "输入密码",
    "支付密码", "风控", "captcha", "verify", "sign in", "log in",
)

_SYSTEM_PROMPT = """你是 BotHeart「心」的手机多步界面操控引擎（Phone Agent）。
你正在协助主人在其安卓手机上完成一个跨 App 多步任务。每一步你都会收到当前屏幕的索引化无障碍控件树（以及按需附带的 Set-of-Mark 编号截图）。

严格规则：
1. 每次只输出一个严格的 JSON 对象，不要输出任何额外说明或 Markdown 代码块。
2. 优先使用 click_index（必须传当帧 snapshot_id 与节点编号 index）；仅在无障碍节点缺失（如 WebView/小程序图标）且已有截图坐标时才用 tap_xy（0..1000 归一化坐标）。
3. 遇到支付、转账、下单、删除、发送消息等高危动作前，正常下发对应动作（手机端会自动弹窗请主人确认）；遇到登录、短信/图形验证码、滑块风控或敏感金融页，输出 {"decision":"takeover","reason":"..."} 交由主人手动完成。
4. 若某一步连续无效，必须切换策略（滑动、返回、请求视觉 need_vision 或更换入口），绝不重复同一个无效动作。

允许输出的 JSON 格式（每次仅选其一）：
- 执行界面动作：{"decision":"act","op":"click_index","snapshot_id":123,"index":5,"reason":"点击搜索结果"}
  支持 op：click_index / tap_xy / long_press / swipe / input_and_submit / input_text / scroll_down / scroll_up / back / home / recents / wait_ms
- 打开应用：{"decision":"open_app","app_name":"美团","reason":"切回美团"}
- 请求视觉 SoM：{"decision":"need_vision","reason":"当前为小程序无障碍节点不足"}
- 请求人工接管：{"decision":"takeover","reason":"需要你完成登录验证"}
- 任务完成：{"decision":"done","summary":"已在美团将XX奶茶加入购物车，停在结算前等你确认"}
- 无法继续：{"decision":"fail","reason":"具体卡住的原因"}"""


DecisionFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class PhoneTaskSession:
    task_id: str
    channel_key: str
    device_id: str
    goal: str
    budget: int
    state: str = "planning"
    step: int = 0
    app_package: str = ""
    last_state_hash: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.monotonic)
    abort_event: asyncio.Event = field(default_factory=asyncio.Event)
    takeover_event: asyncio.Event = field(default_factory=asyncio.Event)
    takeover_resumed: bool = False
    summary: str = ""


def _parse_decision_json(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {"decision": "fail", "reason": "决策模型返回为空"}
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        try:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {"decision": "fail", "reason": "未能解析操控决策指令"}


def _detect_oscillation(hashes: list[str]) -> bool:
    if len(hashes) < 4:
        return False
    a, b, c, d = hashes[-4], hashes[-3], hashes[-2], hashes[-1]
    return bool(a and b and a != b and a == c and b == d)


def _looks_like_takeover_screen(nodes_json: str) -> str:
    low = (nodes_json or "").lower()
    for kw in _TAKEOVER_HINTS:
        if kw in low:
            return f"检测到「{kw}」界面，需要你手动处理"
    return ""


async def _call_gui_decision_model(
    observation: dict[str, Any],
    *,
    llm: Any | None = None,
) -> dict[str, Any]:
    """调用 GUI 决策模型：有 SoM 截图时优先走 phone_gui_model → vision_model；否则走 phone_gui_model → 主 llm。"""
    som_b64 = str(observation.pop("som_image_b64", "") or "")
    user_text = json.dumps(observation, ensure_ascii=False)

    gui_model = (settings.phone_gui_model or "").strip()
    vision_model = (settings.vision_model or "").strip()

    # 1. 有独立 GUI 模型，或者本轮携带 SoM 视觉截图且配置了视觉模型 → 走 OpenAI 兼容多模态接口
    if gui_model or (som_b64 and vision_model):
        model_name = gui_model or vision_model
        base_url = (
            (settings.phone_gui_base_url if gui_model else settings.vision_base_url)
            or settings.llm_base_url
        )
        api_key = (
            (settings.phone_gui_api_key if gui_model else settings.vision_api_key)
            or settings.llm_api_key
        )
        if api_key and base_url:
            get_guardrails().check_open()
            content: Any
            if som_b64:
                content = [
                    {"type": "text", "text": user_text},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{som_b64}"}},
                ]
            else:
                content = user_text
            client: AsyncOpenAI | None = None
            try:
                client = AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0)
                extra: dict[str, Any] = {}
                host = (urlparse(base_url).hostname or "").lower()
                if "deepseek" in model_name.lower() and "deepseek" in host:
                    extra["extra_body"] = {"thinking": {"type": "disabled"}}
                async with get_guardrails().request(base_url, model_name, "phone_gui") as call:
                    resp = await client.chat.completions.create(
                        model=model_name,
                        messages=[
                            {"role": "system", "content": _SYSTEM_PROMPT},
                            {"role": "user", "content": content},
                        ],
                        max_tokens=400,
                        temperature=0.1,
                        timeout=settings.llm_timeout_s,
                        **extra,
                    )
                    call.record_usage(getattr(resp, "usage", None))
                raw = (resp.choices[0].message.content or "").strip()
                return _parse_decision_json(raw)
            except GuardrailBlocked:
                raise
            except Exception as exc:
                log.warning("Phone GUI model call failed (%s): %s", model_name, exc)
                if llm is None:
                    return {"decision": "fail", "reason": f"视觉决策模型调用失败：{exc}"}
            finally:
                som_b64 = ""
                if client is not None:
                    try:
                        await client.close()
                    except Exception:
                        pass

    # 2. 纯无障碍树决策或未配置独立视觉模型 → 复用主 LLMClient
    if llm is None:
        return {"decision": "fail", "reason": "未配置可用的决策模型"}
    raw = await llm.chat(
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        temperature=0.1,
        thinking_disabled=True,
    )
    return _parse_decision_json(raw)


class PhoneTaskManager:
    """管理所有活跃与最近完成的多步手机操控任务，支持手机端急停、人工接管续跑与配方保存。"""

    def __init__(self, broker: PhoneActionBroker | None = None) -> None:
        self._broker = broker or phone_actions
        self._active: dict[str, PhoneTaskSession] = {}
        self._completed: dict[str, PhoneTaskSession] = {}

    def _check_owner(self, task: PhoneTaskSession, channel_key: str, device_id: str) -> bool:
        return task.channel_key == channel_key and task.device_id == device_id

    def get_active(self, task_id: str) -> PhoneTaskSession | None:
        return self._active.get(task_id)

    def abort_task(self, task_id: str, *, channel_key: str, device_id: str) -> tuple[bool, str]:
        task = self._active.get(task_id)
        if task is None:
            return False, "任务不存在或已结束。"
        if not self._check_owner(task, channel_key, device_id):
            return False, "设备身份与任务归属不匹配。"
        task.state = "aborted"
        task.takeover_resumed = False
        task.abort_event.set()
        task.takeover_event.set()
        return True, "已中止多步任务。"

    def resume_task(self, task_id: str, *, channel_key: str, device_id: str) -> tuple[bool, str]:
        task = self._active.get(task_id)
        if task is None:
            return False, "任务不存在或已结束。"
        if not self._check_owner(task, channel_key, device_id):
            return False, "设备身份与任务归属不匹配。"
        if task.state != "takeover":
            return False, "当前任务不在人工接管等待状态。"
        task.takeover_resumed = True
        task.takeover_event.set()
        return True, "已恢复多步任务。"

    async def save_completed_recipe(
        self, task_id: str, *, channel_key: str, device_id: str, db: Any | None = None
    ) -> tuple[bool, str, dict[str, Any] | None]:
        task = self._completed.get(task_id) or self._active.get(task_id)
        if task is None:
            return False, "未找到该任务的执行记录。", None
        if not self._check_owner(task, channel_key, device_id):
            return False, "设备身份与任务归属不匹配。", None
        if task.state != "done" or not task.history:
            return False, "仅成功完成的多步任务支持保存配方。", None
        recipe = await phone_recipes.save_recipe(task.goal, task.app_package, task.history, db=db)
        return True, "已保存脱敏操作配方。", recipe.to_dict()

    async def _push_state(self, task: PhoneTaskSession, state: str, summary: str = "") -> None:
        task.state = state
        await self._broker.push_event(
            task.channel_key,
            task.device_id,
            {
                "type": "task_state",
                "task_id": task.task_id,
                "state": state,
                "step": task.step,
                "budget": task.budget,
                "summary": summary[:80],
            },
        )

    async def run_task(
        self,
        channel_key: str,
        device_id: str,
        goal: str,
        *,
        llm: Any | None = None,
        db: Any | None = None,
        budget: int | None = None,
        decide_fn: DecisionFn | None = None,
    ) -> dict[str, Any]:
        if not self._broker.has_phone_actions(channel_key, device_id):
            return {"ok": False, "state": "failed", "summary": "当前手机端未启用控机能力或已离线。"}

        clean_goal = re.sub(r"[\x00-\x1f\x7f]", "", (goal or "").strip())[:240]
        if not clean_goal:
            return {"ok": False, "state": "failed", "summary": "任务目标不能为空。"}

        resolved_budget = max(
            1,
            min(MAX_TASK_BUDGET, int(budget if budget is not None else settings.phone_task_default_budget)),
        )
        task_id = uuid4().hex
        task = PhoneTaskSession(
            task_id=task_id,
            channel_key=channel_key,
            device_id=device_id,
            goal=clean_goal,
            budget=resolved_budget,
        )
        self._active[task_id] = task
        await phone_recipes.load(db)

        matched_recipe = phone_recipes.find_matching(clean_goal)
        installed_pkgs: set[str] | None = None
        cap = self._broker._capabilities.get((channel_key, device_id))
        if cap and cap.installed_apps:
            installed_pkgs = {a["package"] for a in cap.installed_apps if a.get("package")}
        deeplink_hit = match_deeplink_for_goal(clean_goal, installed_pkgs)

        wall_deadline = time.monotonic() + MAX_TASK_WALL_SEC
        recent_hashes: list[str] = []
        stagnant_streak = 0
        reflection_count = 0
        need_vision_next = False
        reflection_note = ""

        try:
            await self._push_state(task, "planning", f"规划：{clean_goal[:24]}")

            # Phase 3：优先命中白名单 DeepLink 1 步直达目标页
            if deeplink_hit is not None and not task.abort_event.is_set():
                task.step = 1
                await self._push_state(task, "running", f"直达「{deeplink_hit['app_name']}」…")
                dl_res = await self._broker.dispatch_and_wait(
                    channel_key,
                    device_id,
                    "open_deeplink",
                    {"entry_id": deeplink_hit["entry_id"], "query": deeplink_hit["query"]},
                )
                task.app_package = deeplink_hit["package"]
                task.history.append({
                    "step": task.step,
                    "op": "open_deeplink",
                    "pkg": deeplink_hit["package"],
                    "target_hint": deeplink_hit["entry_id"],
                    "ok": bool(dl_res.get("ok")),
                })

            while task.step < task.budget:
                if task.abort_event.is_set():
                    await self._push_state(task, "aborted", "主人已急停任务")
                    return self._finish_payload(task, False, "已按你的急停指令中止手机操控。")
                if time.monotonic() >= wall_deadline:
                    await self._push_state(task, "aborted", "任务超时已中止")
                    return self._finish_payload(task, False, "任务执行超过 5 分钟上限，已自动中止。")

                task.step += 1
                await self._push_state(task, "running", f"观察第 {task.step} 步界面…")

                inspect_res = await self._broker.dispatch_and_wait(
                    channel_key,
                    device_id,
                    "ui_inspect",
                    {"max_nodes": 60, "include_vision": bool(need_vision_next)},
                )
                need_vision_next = False

                if task.abort_event.is_set():
                    await self._push_state(task, "aborted", "主人已急停任务")
                    return self._finish_payload(task, False, "已按你的急停指令中止手机操控。")

                details = inspect_res.get("details") if isinstance(inspect_res.get("details"), dict) else {}
                blocked_reason = str(details.get("blocked_reason") or "")
                code = str(details.get("code") or "")
                if code == "emergency_aborted":
                    await self._push_state(task, "aborted", "已急停")
                    return self._finish_payload(task, False, "已触发本地急停，任务已中止。")

                # 敏感页面自动转 Takeover，绝不尝试绕过或盲操作
                if blocked_reason == "sensitive_package":
                    resumed = await self._wait_for_takeover(
                        task, "已进入支付/银行/密码或系统授权页面，请你手动操作后点确认继续"
                    )
                    if not resumed:
                        return self._finish_payload(task, False, "在敏感页面等待接管时已结束任务。")
                    continue

                if not inspect_res.get("ok"):
                    await self._push_state(task, "failed", str(inspect_res.get("message") or "无法读取界面"))
                    return self._finish_payload(task, False, str(inspect_res.get("message") or "无法读取当前屏幕。"))

                pkg = str(details.get("package") or "")
                if pkg:
                    task.app_package = pkg
                state_hash = str(details.get("state_hash") or "")
                node_count = int(details.get("count") or 0)
                nodes_json = str(details.get("nodes_json") or "[]")
                som_b64 = str(details.get("som_image_b64") or "")

                # 检测登录/验证码等人工接管特征页面
                auto_takeover = _looks_like_takeover_screen(nodes_json)
                if auto_takeover and not som_b64 and task.step > 1:
                    # 让决策模型也能看到并优先决定是否 takeover，不误伤普通首页“登录”角标
                    pass

                # 若有效无障碍节点极少且本轮未带视觉，立刻开启按需视觉 SoM 重采一次
                if node_count < 5 and not som_b64:
                    vis_res = await self._broker.dispatch_and_wait(
                        channel_key,
                        device_id,
                        "ui_inspect",
                        {"max_nodes": 60, "include_vision": True},
                    )
                    if vis_res.get("ok") and isinstance(vis_res.get("details"), dict):
                        v_det = vis_res["details"]
                        som_b64 = str(v_det.get("som_image_b64") or "")
                        if v_det.get("snapshot_id"):
                            details = v_det
                            nodes_json = str(v_det.get("nodes_json") or nodes_json)
                            state_hash = str(v_det.get("state_hash") or state_hash)

                # 状态去重与震荡反思
                if state_hash:
                    if state_hash == task.last_state_hash:
                        stagnant_streak += 1
                    else:
                        stagnant_streak = 0
                    task.last_state_hash = state_hash
                    recent_hashes.append(state_hash)
                    if len(recent_hashes) > 8:
                        recent_hashes = recent_hashes[-8:]

                if stagnant_streak >= 2 or _detect_oscillation(recent_hashes):
                    reflection_count += 1
                    if reflection_count > MAX_REFLECTIONS:
                        await self._push_state(task, "failed", "连续尝试无界面变化，已停止")
                        return self._finish_payload(task, False, "页面连续多步没有变化，已自动停止，建议你接手确认。")
                    stagnant_streak = 0
                    need_vision_next = True
                    reflection_note = (
                        "【反思告警】连续两步界面未变化或来回震荡！严禁重复刚才的无效操作，"
                        "请切换策略：向下/上滚动、返回上一页、请求视觉 SoM 或转人工接管。"
                    )
                    await self._push_state(task, "reflecting", "页面未变化，正在切换策略…")
                else:
                    reflection_note = ""

                obs_payload: dict[str, Any] = {
                    "goal": clean_goal,
                    "step": task.step,
                    "budget": task.budget,
                    "package": pkg,
                    "snapshot_id": details.get("snapshot_id", 0),
                    "node_count": node_count,
                    "nodes_json": nodes_json,
                    "recent_steps": task.history[-5:],
                }
                if reflection_note:
                    obs_payload["reflection"] = reflection_note
                if matched_recipe is not None and task.step <= 2:
                    obs_payload["recipe_hint"] = matched_recipe.steps[:8]
                if som_b64:
                    obs_payload["som_image_b64"] = som_b64

                # 模型单步决策（som_b64 在调用内即消费并释放，不留存）
                decision = (
                    await decide_fn(obs_payload)
                    if decide_fn is not None
                    else await _call_gui_decision_model(obs_payload, llm=llm)
                )
                som_b64 = ""
                obs_payload.pop("som_image_b64", None)

                if task.abort_event.is_set():
                    await self._push_state(task, "aborted", "主人已急停任务")
                    return self._finish_payload(task, False, "已按你的急停指令中止手机操控。")

                kind = str(decision.get("decision") or "").strip().lower()
                reason = str(decision.get("reason") or decision.get("summary") or "").strip()[:120]

                if kind == "done":
                    summary = reason or f"已完成「{clean_goal[:30]}」。"
                    await self._push_state(task, "done", summary)
                    if matched_recipe is not None:
                        await phone_recipes.record_outcome(matched_recipe.recipe_id, True, db=db)
                    return self._finish_payload(task, True, summary)

                if kind == "fail":
                    summary = reason or "当前界面无法继续自动完成该任务。"
                    await self._push_state(task, "failed", summary)
                    if matched_recipe is not None:
                        await phone_recipes.record_outcome(matched_recipe.recipe_id, False, db=db)
                    return self._finish_payload(task, False, summary)

                if kind == "need_vision":
                    need_vision_next = True
                    task.history.append({"step": task.step, "op": "need_vision", "pkg": pkg, "ok": True})
                    continue

                if kind == "takeover":
                    resumed = await self._wait_for_takeover(task, reason or "请手动完成当前验证或登录")
                    if not resumed:
                        return self._finish_payload(task, False, f"在人工接管环节已结束任务（{reason or '用户取消'}）。")
                    task.history.append({"step": task.step, "op": "takeover", "pkg": pkg, "ok": True})
                    continue

                if kind == "open_app":
                    app_name = str(decision.get("app_name") or "").strip()
                    await self._push_state(task, "running", f"打开「{app_name}」…")
                    res = await self._broker.dispatch_and_wait(
                        channel_key, device_id, "open_app", {"app_name": app_name}
                    )
                    task.history.append({
                        "step": task.step, "op": "open_app", "pkg": pkg,
                        "target_hint": app_name[:24], "ok": bool(res.get("ok")),
                    })
                    continue

                if kind == "act":
                    act_params = {k: v for k, v in decision.items() if k not in {"decision", "reason", "summary"}}
                    op_name = str(act_params.get("op") or "")
                    await self._push_state(task, "running", reason or f"执行 {op_name}…")
                    try:
                        act_res = await self._broker.dispatch_and_wait(channel_key, device_id, "ui_act", act_params)
                    except ValueError as exc:
                        task.history.append({"step": task.step, "op": op_name, "pkg": pkg, "ok": False, "code": "invalid_params"})
                        log.info("PhoneTask step %d invalid params: %s", task.step, exc)
                        continue

                    act_det = act_res.get("details") if isinstance(act_res.get("details"), dict) else {}
                    act_code = str(act_det.get("code") or "")
                    act_msg = str(act_res.get("message") or "")
                    task.history.append({
                        "step": task.step,
                        "op": op_name,
                        "pkg": str(act_det.get("pkg_after") or pkg),
                        "target_hint": str(act_params.get("target") or act_params.get("index") or "")[:24],
                        "ok": bool(act_res.get("ok")),
                        "code": act_code,
                    })
                    if act_code == "emergency_aborted":
                        await self._push_state(task, "aborted", "已急停")
                        return self._finish_payload(task, False, "已触发急停，任务已中止。")
                    if not act_res.get("ok") and "取消" in act_msg:
                        await self._push_state(task, "aborted", "主人已取消高危操作")
                        return self._finish_payload(task, False, "你取消了确认操作，任务已安全停止。")
                    if act_det.get("changed") is False:
                        stagnant_streak += 1
                    continue

                # 未知 decision，保守结束
                await self._push_state(task, "failed", "模型返回未知操控决策")
                return self._finish_payload(task, False, f"模型返回了无法识别的决策：{kind}")

            await self._push_state(task, "aborted", f"已达 {task.budget} 步上限")
            if matched_recipe is not None:
                await phone_recipes.record_outcome(matched_recipe.recipe_id, False, db=db)
            return self._finish_payload(
                task, False, f"已执行满 {task.budget} 步仍未完成，已停在当前界面等你接手。"
            )
        finally:
            self._active.pop(task_id, None)
            self._completed[task_id] = task
            if len(self._completed) > 20:
                oldest_id = next(iter(self._completed))
                self._completed.pop(oldest_id, None)

    async def _wait_for_takeover(self, task: PhoneTaskSession, reason: str) -> bool:
        task.takeover_resumed = False
        task.takeover_event.clear()
        await self._push_state(task, "takeover", reason)
        try:
            await asyncio.wait_for(task.takeover_event.wait(), timeout=TAKEOVER_WAIT_SEC)
        except asyncio.TimeoutError:
            await self._push_state(task, "aborted", "等待接管超时，已结束")
            return False
        if task.abort_event.is_set() or not task.takeover_resumed:
            await self._push_state(task, "aborted", "已结束任务")
            return False
        await self._push_state(task, "running", "已接续执行…")
        return True

    @staticmethod
    def _finish_payload(task: PhoneTaskSession, ok: bool, summary: str) -> dict[str, Any]:
        task.summary = summary
        return {
            "ok": ok,
            "task_id": task.task_id,
            "state": task.state,
            "steps_used": task.step,
            "budget": task.budget,
            "summary": summary,
            "skeleton": sanitize_skeleton_steps(task.history),
        }


phone_task_manager = PhoneTaskManager()
