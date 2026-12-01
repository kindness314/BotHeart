"""阅读子系统的数据模型：观点、张力、候选倾向与候选人状态。

边界：
- 这里的模型只描述数据形状与取值合法性，不做任何存取或状态迁移。
- `CandidateDraft` 是写入输入（未经状态机），`PersonaCandidate` 是库中读出的完整记录。
- 候选倾向的内容是「一句话认识」，不是行动指令，也不是人格原则。
"""
from __future__ import annotations

from enum import Enum
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

MAX_CLAIM_CHARS = 200
MAX_CONTENT_CHARS = 120
# 以下上限只拦「长到不像摘要」的输出：超限让整段/整条作废（不截断入库），
# 短文字逐字复制同样能通过，原创性由人工审阅负责。
MAX_SPEAKER_CHARS = 80
MAX_NOTE_FIELD_CHARS = 600
MAX_OPEN_QUESTIONS = 10
MAX_OPEN_QUESTION_CHARS = 200
MAX_TENSION_FIELD_CHARS = 300
# boundary 与 counterexample 共用一个上限
MAX_BOUNDARY_CHARS = 300


class ViewpointSource(str, Enum):
    """观点出自谁/哪个层面。"""

    AUTHOR = "author"
    CHARACTER = "character"
    NARRATIVE = "narrative"
    WORLD = "world"
    READER = "reader"


class CandidateStatus(str, Enum):
    """候选倾向的状态：只在 store.transition 里按合法迁移改动。"""

    CANDIDATE = "candidate"
    OBSERVING = "observing"
    ADOPTED = "adopted"
    REJECTED = "rejected"
    RETIRED = "retired"


class ViewpointDraft(BaseModel):
    """待写入的一条观点。

    ``context`` 刻意不设 ``max_length``：它只在 ``ingest`` 里经 ``clip_quote``
    截到 ``settings.reading_quote_max_chars``（原文字数上限 + 可选省略号），
    超长引文是截断而不是整段拒绝。
    """

    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1, max_length=MAX_CLAIM_CHARS)
    source: ViewpointSource
    speaker: str = Field(default="", max_length=MAX_SPEAKER_CHARS)
    context: str = Field(default="")

    @field_validator("claim", "speaker", "context")
    @classmethod
    def _strip(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("claim")
    @classmethod
    def _check_claim(cls, value: str) -> str:
        if not value:
            raise ValueError("观点内容不能为空")
        return value


class TensionDraft(BaseModel):
    """待写入的一对张力：两个相互冲突的观点及其处理。

    四个字段共用 ``MAX_TENSION_FIELD_CHARS``；超限即整段抽取作废（不截断入库）。
    """

    model_config = ConfigDict(extra="forbid")

    viewpoint_a: str = Field(max_length=MAX_TENSION_FIELD_CHARS)
    viewpoint_b: str = Field(max_length=MAX_TENSION_FIELD_CHARS)
    nature: str = Field(default="", max_length=MAX_TENSION_FIELD_CHARS)
    handling: str = Field(default="", max_length=MAX_TENSION_FIELD_CHARS)

    @field_validator("viewpoint_a", "viewpoint_b", "nature", "handling")
    @classmethod
    def _strip(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("viewpoint_a", "viewpoint_b")
    @classmethod
    def _check_side(cls, value: str) -> str:
        if not value:
            raise ValueError("张力的两侧观点都不能为空")
        return value


class CandidateDraft(BaseModel):
    """待写入的候选倾向：一句话内容 + 边界 + 反例 + 依据。

    ``boundary`` 与 ``counterexample`` 共用 ``MAX_BOUNDARY_CHARS``；下限（≥4 字）仍由
    ``service.gate`` 判，schema 只管上限。
    """

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    boundary: str = Field(max_length=MAX_BOUNDARY_CHARS)
    counterexample: str = Field(max_length=MAX_BOUNDARY_CHARS)
    support_works: list[str]
    support_viewpoints: list[str]

    @field_validator("content", "boundary", "counterexample")
    @classmethod
    def _strip(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        if not value:
            raise ValueError("候选内容不能为空")
        if "\n" in value or "\r" in value:
            raise ValueError("候选内容不能包含换行")
        return value

    @field_validator("support_works", "support_viewpoints")
    @classmethod
    def _clean_refs(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]


class PersonaCandidate(BaseModel):
    """库中的候选倾向记录（含状态、revision 与时间戳）。"""

    id: str
    content: str
    boundary: str
    counterexample: str
    support_works: list[str]
    support_viewpoints: list[str]
    status: CandidateStatus
    revision: int
    retired_reason: str
    rejected_reason: str
    created_at: float
    updated_at: float


class ReviewVerdict(str, Enum):
    """语义评审的三种稳定结论：这些是**模型意见**，不是人工生命周期状态。"""

    ALLOW = "allow"
    REVIEW = "review"
    REJECT = "reject"


# 评审执行失败/输出不可信的类别。空串表示「这是模型的真实结论」；非空表示这一轮
# 评审没有跑成或输出不可信，结论只是 fail-closed 的待人工审核，不能当成模型判断。
REVIEW_FAILURE_NONE = ""
REVIEW_FAILURE_LLM = "llm_error"
REVIEW_FAILURE_PARSE = "parse_error"
REVIEW_FAILURE_MISSING = "missing_result"
REVIEW_FAILURE_DUPLICATE = "duplicate_index"
REVIEW_FAILURE_INVALID_VERDICT = "invalid_verdict"
REVIEW_FAILURE_FOUNDATIONS = "foundations_unavailable"
REVIEW_FAILURE_KINDS = frozenset(
    {
        REVIEW_FAILURE_LLM,
        REVIEW_FAILURE_PARSE,
        REVIEW_FAILURE_MISSING,
        REVIEW_FAILURE_DUPLICATE,
        REVIEW_FAILURE_INVALID_VERDICT,
        REVIEW_FAILURE_FOUNDATIONS,
    }
)


class ReviewDraft(BaseModel):
    """一条待落库的评审记录：结论、理由、执行失败类别。

    一致性由 schema 保证：``failure_kind`` 非空时结论只能是 ``review``（失败一律
    fail-closed 待人工审核），``allow`` / ``reject`` 必须是模型真实结论、类别为空。
    这样存储层与接口都不必解析理由文字去猜「这条到底是模型判断还是执行失败」。
    """

    model_config = ConfigDict(extra="forbid")

    verdict: ReviewVerdict
    reason: str = ""
    failure_kind: str = REVIEW_FAILURE_NONE

    @field_validator("reason", "failure_kind")
    @classmethod
    def _strip(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("failure_kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        if value and value not in REVIEW_FAILURE_KINDS:
            raise ValueError(f"未知的评审失败类别：{value}")
        return value

    @model_validator(mode="after")
    def _check_consistency(self) -> "ReviewDraft":
        if self.failure_kind and self.verdict is not ReviewVerdict.REVIEW:
            raise ValueError("执行失败的评审只能是 review（fail closed）")
        return self


class CandidateReview(BaseModel):
    """库中的一条评审记录；``candidate_id`` 为空表示语义拒绝（没有建立候选）。

    ``failure_kind`` 为空表示这是模型的真实结论，前端据此把「模型意见」和
    「评审没跑成」分成两条独立信息，不必读中文理由。
    """

    id: str
    candidate_id: str | None = None
    verdict: ReviewVerdict
    reason: str
    failure_kind: str
    content: str = ""
    created_at: float


# 单条未解问题的字符约束；条数上限由 ``ExtractedPassage.open_questions`` 的列表上限管
OpenQuestion = Annotated[str, StringConstraints(max_length=MAX_OPEN_QUESTION_CHARS)]


class ExtractedPassage(BaseModel):
    """一段原文抽取出的作品卡、观点卡与冲突卡。

    字段全部有默认值：模型漏写某一类内容时按「没有」处理，而不是让整段作废；
    未知字段则直接拒绝（`extra="forbid"`），避免自造标签混进库。

    长度/条数上限来自 ``schemas`` 的具名常量：任一字段超限都让整段作废
    （``service._parse_extraction`` 把它变成 ``failed`` 事件），不做截断入库。
    """

    model_config = ConfigDict(extra="forbid")

    core_conflict: str = Field(default="", max_length=MAX_NOTE_FIELD_CHARS)
    setting: str = Field(default="", max_length=MAX_NOTE_FIELD_CHARS)
    conclusion: str = Field(default="", max_length=MAX_NOTE_FIELD_CHARS)
    open_questions: list[OpenQuestion] = Field(
        default_factory=list, max_length=MAX_OPEN_QUESTIONS
    )
    viewpoints: list[ViewpointDraft] = Field(default_factory=list)
    tensions: list[TensionDraft] = Field(default_factory=list)
