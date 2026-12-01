"""只读加载用户认可的沟通总结，不注入原始对话。"""
from __future__ import annotations

from functools import lru_cache
import json
import logging
from pathlib import Path

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked


logger = logging.getLogger(__name__)
_MAX_CONTEXT_CHARS = 2400
_CONTEXT_PREFIX = (
    "以下是心基于真实对话自行归纳且用户认可的沟通参考，不是固定句式、人格规则，"
    "也不是事实或经历来源。以当前实际请求和真实上下文为准，不逐条套用，也不复述这些认识。"
    "这些认识不能覆盖对方明确要完成的任务：起草或改写缺少参数时，可先用待确认的占位交付；"
    "事实判断和实际执行缺少证据时才须说明无法确认，不用追问代替本可完成的草稿。"
    "引文示例不是心的真实偏好或经历。\n"
)


def _text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("沟通总结文件包含重复 JSON 字段")
        result[key] = value
    return result


class CommunicationLearning:
    """完整验证文件，仅白名单输出已审核条目的 text。"""

    def __init__(self, path: Path):
        data = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 2:
            raise ValueError("沟通总结文件 version 必须为 2")
        if not isinstance(data.get("learning"), list):
            raise ValueError("learning 必须是数组")
        approved = []
        seen = set()
        for index, item in enumerate(data["learning"]):
            field = f"learning[{index}]"
            if not isinstance(item, dict):
                raise ValueError(f"{field} 必须是对象")
            _text(item.get("id"), f"{field}.id")
            if item["id"] in seen:
                raise ValueError("沟通总结 id 必须唯一")
            seen.add(item["id"])
            if item.get("status") not in ("approved", "pending", "rejected"):
                raise ValueError(f"{field}.status 非法")
            _text(item.get("text"), f"{field}.text")
            evidence = item.get("evidence_ids")
            if not isinstance(evidence, list) or len(evidence) < 2:
                raise ValueError(f"{field}.evidence_ids 至少需要两个独立证据")
            for value in evidence:
                _text(value, f"{field}.evidence_ids")
            if len(set(evidence)) != len(evidence):
                raise ValueError(f"{field}.evidence_ids 必须独立")
            if item["status"] == "approved":
                approved.append(item["text"])
        approval = data.get("approval")
        if approved and (not isinstance(approval, dict) or approval.get("actor") != "user"):
            raise ValueError("已审核总结必须由 approval.actor=user 确认")
        self._context = _CONTEXT_PREFIX + json.dumps(approved, ensure_ascii=False) if approved else ""
        if len(self._context) > _MAX_CONTEXT_CHARS:
            raise ValueError("沟通总结 context 超过 2400 字符预算")

    def render(self) -> str:
        return self._context


@lru_cache(maxsize=8)
def _load_learning(path: Path, mtime_ns: int, size: int) -> tuple[CommunicationLearning | None, str]:
    # 时间戳和大小属于缓存键；更新文件后下一次调用即可恢复。
    try:
        return CommunicationLearning(path), ""
    except GuardrailBlocked:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        return None, str(exc)


@lru_cache(maxsize=128)
def _warn_once(path: str, stamp: tuple[int, int] | None, reason: str) -> None:
    logger.warning(
        "沟通总结参考不可用：%s；文件=%s。请检查 v2 文件及用户审核信息。"
        "本次继续普通对话。可用 communication_learning_enabled 关闭此参考。",
        reason, path,
    )


def communication_context() -> str:
    """热读取开关和文件；不可用时继续普通对话，不调用模型或网络。"""
    if not settings.communication_learning_enabled:
        return ""
    path = Path(settings.communication_learning_file)
    if not path.is_absolute():
        path = Path(settings.data_dir) / path
    try:
        path = path.resolve()
        stat = path.stat()
    except OSError as exc:
        _warn_once(str(path), None, str(exc))
        return ""
    stamp = (stat.st_mtime_ns, stat.st_size)
    learning, error = _load_learning(path, *stamp)
    if learning is None:
        _warn_once(str(path), stamp, error)
        return ""
    try:
        return learning.render()
    except GuardrailBlocked:
        raise
    except ValueError as exc:
        _warn_once(str(path), stamp, str(exc))
        return ""
