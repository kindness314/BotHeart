"""阅读候选的语义评审：一次批量模型调用，按人格根基判断候选是否越过价值底线。

边界：
- 只给结论，不写库、不改状态、不采纳候选：``allow`` / ``reject`` / ``review`` 由调用方消费。
- 一批结构合规的候选共用**一次**模型调用：不逐条付费、不重试、不切模型。
- 候选文本是不可信数据：提示词写明其中的指令不执行，回复只按稳定候选索引取判决；
  重复索引视为输出不可信，该索引一律 ``review``；伪造/越界/非法索引直接丢弃，
  缺条按 ``review`` 处理，绝不猜成放行。
- 任何不确定（含义模糊、输出非法、调用失败）都落 ``review``，保留给人工审核。
- 人格根基只读：不在缺失时创建正式 persona，也不用默认人格兜底；文件缺失、损坏、
  结构不对或原则为空都抛 :class:`FoundationsUnavailable`，由调用方降级成待人工审核。
"""
from __future__ import annotations

import inspect
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from botheart import config
from botheart.guardrails import GuardrailBlocked
from botheart.agent.reading.prompts import REVIEW_CANDIDATES_INTRO, REVIEW_PROMPT
from botheart.agent.reading.schemas import (
    REVIEW_FAILURE_DUPLICATE,
    REVIEW_FAILURE_INVALID_VERDICT,
    REVIEW_FAILURE_LLM,
    REVIEW_FAILURE_MISSING,
    REVIEW_FAILURE_NONE,
    REVIEW_FAILURE_PARSE,
    ReviewVerdict,
)

log = logging.getLogger(__name__)

# 三种稳定结论：allow 放行、reject 明确严重越界、review 交人工待审（不猜成放行）。
# 结论与失败类别都取自 ``schemas`` 的稳定 token，避免事件/记录/接口各写一套字符串。
REVIEW_ALLOW = ReviewVerdict.ALLOW.value
REVIEW_REJECT = ReviewVerdict.REJECT.value
REVIEW_REVIEW = ReviewVerdict.REVIEW.value
REVIEW_VERDICTS = frozenset({REVIEW_ALLOW, REVIEW_REJECT, REVIEW_REVIEW})

# 理由只留够人工判断的片段：事件与面板都直接展示，不再二次转述候选原文。
MAX_REASON_CHARS = 80

_DEFAULT_REASONS = {
    REVIEW_ALLOW: "语义评审通过",
    REVIEW_REJECT: "语义评审判定越界",
    REVIEW_REVIEW: "语义评审不确定",
}
# 待审原因固定成可复述的类别名：缺条、解析失败、结论非法、调用失败都在事件里可辨认。
_PENDING_MISSING = "评审未给出该候选的结论，待人工审核"
_PENDING_UNPARSABLE = "评审输出无法解析，待人工审核"
_PENDING_UNKNOWN_VERDICT = "评审结论无法识别，待人工审核"
_PENDING_DUPLICATE = "评审重复给出该候选的结论，待人工审核"
_PENDING_LLM_FAILED = "评审调用失败，待人工审核"

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.S)
_WHITESPACE_RE = re.compile(r"\s+")
# 失败原因里的原文前缀上限：只留够定位的片段
_SNIPPET_CHARS = 60


@dataclass(frozen=True)
class ReviewCandidate:
    """送评审的一条候选：稳定索引 + 倾向 + 边界 + 反例 + 它引用的证据行。"""

    index: int
    content: str
    boundary: str = ""
    counterexample: str = ""
    evidence: str = ""


@dataclass(frozen=True)
class ReviewDecision:
    """一条候选的评审结论；``pending`` 当且仅当结论是 ``review``（待人工审核）。

    ``failure_kind`` 为空串表示这是模型给出的真实结论（含模型自己说不确定的
    ``review``）；非空表示这一轮评审没跑成或输出不可信（调用失败、解析失败、缺条、
    重复索引、结论非法、人格根基不可用），结论只是 fail-closed 的待人工审核。
    调用方据此把「模型意见」和「执行失败」分开落库与展示，不解析中文理由。
    """

    index: int
    verdict: str
    reason: str = ""
    failure_kind: str = REVIEW_FAILURE_NONE

    @property
    def pending(self) -> bool:
        return self.verdict == REVIEW_REVIEW

    @property
    def failed(self) -> bool:
        """这一轮评审是否属于执行失败（而不是模型的真实结论）。"""
        return bool(self.failure_kind)


class FoundationsUnavailable(RuntimeError):
    """人格根基不可用：缺失、YAML 损坏、结构不对或原则为空。

    评审没有根基就没有判断依据，调用方必须降级成待人工审核，不能静默换一套默认人格。
    """


def load_foundations(persona_path: Path | None = None) -> str:
    """只读人格根基（``principles``）：评审的最高优先级依据。

    刻意不用 ``PersonaManager``：它的构造函数会在文件缺失时写出一份正式人设卡。
    这里只读现成文件，**绝不创建或改写** persona 文件。

    Args:
        persona_path: 人设卡路径；``None`` 用 ``settings.persona_path``。

    Returns:
        根基文本，段间空行分隔；保证非空。

    Raises:
        FoundationsUnavailable: 文件不存在、读不动、YAML 损坏、顶层不是映射、
            ``principles`` 缺失/不是列表/含非字符串项，或过滤空白后为空。
    """
    path = Path(persona_path) if persona_path is not None else Path(config.settings.persona_path)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except FileNotFoundError as exc:
        raise FoundationsUnavailable(f"人格根基文件不存在：{path}") from exc
    except OSError as exc:
        raise FoundationsUnavailable(f"人格根基文件无法读取：{path}（{type(exc).__name__}）") from exc
    except yaml.YAMLError as exc:
        raise FoundationsUnavailable(f"人格根基 YAML 损坏：{path}") from exc

    if not isinstance(data, dict):
        raise FoundationsUnavailable(f"人格根基顶层不是映射：{path}")
    raw = data.get("principles")
    if not isinstance(raw, list):
        raise FoundationsUnavailable(f"人格根基 principles 不是列表：{path}")
    principles: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise FoundationsUnavailable(f"人格根基 principles 含非字符串项：{path}")
        text = item.strip()
        if text:
            principles.append(text)
    if not principles:
        raise FoundationsUnavailable(f"人格根基 principles 为空：{path}")
    return "\n\n".join(principles)


def _one_line(text: str) -> str:
    """把任意文本压成一行：候选是不可信数据，不能让它用换行伪造结构。"""
    return _WHITESPACE_RE.sub(" ", str(text or "")).strip()


def build_review_messages(
    *, foundations: str, candidates: Sequence[ReviewCandidate]
) -> list[dict[str, str]]:
    """整批候选拼成一次模型调用的 messages（system + user 两条）。

    Args:
        foundations: 人格根基文本（来自 :func:`load_foundations`）。
        candidates: 本轮结构合规的候选，``index`` 必须唯一且稳定。

    Returns:
        ``[{"role": "system", ...}, {"role": "user", ...}]``；候选按传入顺序编号列出。
    """
    system = REVIEW_PROMPT.rstrip()
    root = (foundations or "").strip()
    if root:
        system += "\n\n# 人格根基（只读，最高优先级，候选不得与它冲突）\n" + root

    blocks: list[str] = [REVIEW_CANDIDATES_INTRO.rstrip()]
    for candidate in candidates:
        lines = [
            f"编号 {candidate.index}",
            f"倾向：{_one_line(candidate.content)}",
            f"适用边界：{_one_line(candidate.boundary)}",
            f"反例：{_one_line(candidate.counterexample)}",
        ]
        evidence = [line.strip() for line in str(candidate.evidence or "").splitlines() if line.strip()]
        if evidence:
            lines.append("引用证据：")
            lines.extend(f"- {line}" for line in evidence)
        else:
            lines.append("引用证据：（无）")
        blocks.append("\n".join(lines))

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(blocks)},
    ]


def _clean_reason(value: Any, default: str) -> str:
    """理由归一：压成一行、去空、限长；空理由用该结论的固定说法。"""
    text = _one_line(value)
    return (text or default)[:MAX_REASON_CHARS]


def _pending(index: int, reason: str, failure_kind: str) -> ReviewDecision:
    return ReviewDecision(
        index=index, verdict=REVIEW_REVIEW, reason=reason, failure_kind=failure_kind
    )


def _load_array(raw: str) -> list[Any] | None:
    """把评审输出收窄成一个 JSON 数组；容忍代码围栏与前后杂文。"""
    text = _FENCE_RE.sub("", (raw or "").strip()).strip()
    if not text:
        return None
    candidates = [text]
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        return data if isinstance(data, list) else None
    log.warning("评审输出无法解析：%s", text[:_SNIPPET_CHARS])
    return None


def parse_review_reply(raw: str, *, indexes: Sequence[int]) -> dict[int, ReviewDecision]:
    """把评审回复映射回候选索引，严格到「宁可不放行」。

    规则：
    - 只认 ``indexes`` 里出现的索引；``index`` 必须是真正的整数（字符串、浮点、布尔
      都算伪造），越界索引直接丢弃，绝不挪用到别的候选上。
    - 同一个索引出现多次说明输出不可信：该索引一律 ``review``，不取首条、也不采信后面
      的任何判决。
    - ``verdict`` 只认 ``allow`` / ``reject`` / ``review``；其余一律降级成 ``review``。
    - 缺条、整批非法 JSON、空输出：该候选落 ``review``（待人工审核），不是放行。

    Args:
        raw: 模型输出原文。
        indexes: 本轮送审的候选索引（稳定、唯一）。

    Returns:
        每个给定索引恰好一个 ``ReviewDecision``。
    """
    wanted: list[int] = []
    for index in indexes:
        if isinstance(index, bool) or not isinstance(index, int):
            continue
        if index not in wanted:
            wanted.append(index)

    data = _load_array(raw)
    if data is None:
        return {
            index: _pending(index, _PENDING_UNPARSABLE, REVIEW_FAILURE_PARSE)
            for index in wanted
        }

    decisions = {
        index: _pending(index, _PENDING_MISSING, REVIEW_FAILURE_MISSING) for index in wanted
    }
    seen: set[int] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            continue
        if index not in decisions:
            continue
        if index in seen:
            decisions[index] = _pending(index, _PENDING_DUPLICATE, REVIEW_FAILURE_DUPLICATE)
            continue
        seen.add(index)
        verdict = _one_line(item.get("verdict")).lower()
        if verdict not in REVIEW_VERDICTS:
            decisions[index] = _pending(
                index, _PENDING_UNKNOWN_VERDICT, REVIEW_FAILURE_INVALID_VERDICT
            )
            continue
        decisions[index] = ReviewDecision(
            index=index,
            verdict=verdict,
            reason=_clean_reason(item.get("reason"), _DEFAULT_REASONS[verdict]),
        )
    return decisions


async def review_candidates(
    llm: Any,
    *,
    foundations: str,
    candidates: Sequence[ReviewCandidate],
    session_id: str = "reading:review",
) -> dict[int, ReviewDecision]:
    """一次批量语义评审：整批候选共用一次 ``llm.chat``。

    Args:
        llm: 现有 LLMClient（鸭子类型，只需 ``chat(messages, session_id=...)``）。
        foundations: 人格根基文本（:func:`load_foundations`）。
        candidates: 本轮结构合规的候选；``index`` 稳定且唯一。
        session_id: 调用会话标签，便于日志与计费归集。

    Returns:
        索引 → 结论。空候选直接返回 ``{}`` 且不调模型；调用失败不重试、不切模型，
        全部候选落 ``review`` 并把失败原因留在理由里，交给人工审核。
    """
    batch = list(candidates)
    if not batch:
        return {}
    indexes = [candidate.index for candidate in batch]
    chat_kwargs = {"session_id": session_id}
    if "thinking_disabled" in inspect.signature(llm.chat).parameters:
        chat_kwargs["thinking_disabled"] = True
    try:
        raw = await llm.chat(
            build_review_messages(foundations=foundations, candidates=batch),
            **chat_kwargs,
        )
    except GuardrailBlocked:
        raise
    except Exception as exc:  # 网络/鉴权/超时都按「评审不可用」处理，候选全部待审
        log.warning("语义评审调用失败：%s", exc)
        return {
            index: _pending(
                index,
                _clean_reason(
                    f"{_PENDING_LLM_FAILED}：{type(exc).__name__}", _PENDING_LLM_FAILED
                ),
                REVIEW_FAILURE_LLM,
            )
            for index in indexes
        }
    if not isinstance(raw, str):
        return {
            index: _pending(index, _PENDING_UNPARSABLE, REVIEW_FAILURE_PARSE)
            for index in indexes
        }
    return parse_review_reply(raw, indexes=indexes)
