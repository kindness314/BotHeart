"""阅读书目目录：加载 catalog/*.yaml、按规则筛选、校验选书计划。

只读 YAML，不改写任何书目文件；不做缓存与持久化。
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

KINDS = (
    "novel_cn",
    "novel_foreign",
    "philosophy_cn",
    "marxist",
    "philosophy_west",
    "game",
)
RISKS = ("low", "medium", "high")
TEXTS = ("public_domain", "user_provided", "summary_only")

# 选书规则
MAX_SELECTED_WORKS = 3
MAX_PER_KIND = 2
MIN_KINDS = 2

# 默认书目目录：本模块同级的 catalog/
CATALOG_DIR = Path(__file__).resolve().parent / "catalog"


class ReadingCatalogError(ValueError):
    """书目文件缺失、格式错误或内容不合法。"""


class ReadingSelectionError(ValueError):
    """选书计划违反选书规则。"""


class CatalogWork(BaseModel):
    """书目中的一部作品；书目文件只读，实例不可变。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    title: str
    author: str
    kind: str
    tags: tuple[str, ...]
    risk: str
    use: str
    text: str = "summary_only"

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        if value not in KINDS:
            raise ValueError(f"未知的 kind：{value!r}，可选 {KINDS}")
        return value

    @field_validator("risk")
    @classmethod
    def _check_risk(cls, value: str) -> str:
        if value not in RISKS:
            raise ValueError(f"未知的 risk：{value!r}，可选 {RISKS}")
        return value

    @field_validator("text")
    @classmethod
    def _check_text(cls, value: str) -> str:
        if value not in TEXTS:
            raise ValueError(f"未知的 text：{value!r}，可选 {TEXTS}")
        return value


def _read_yaml(path: Path) -> Any:
    """读取单个 YAML 文件；IO 或语法错误统一抛 ReadingCatalogError。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReadingCatalogError(f"无法读取书目文件 {path.name}：{exc}") from exc
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ReadingCatalogError(f"书目文件 {path.name} 不是合法 YAML：{exc}") from exc


def _load_file(path: Path, catalog: dict[str, CatalogWork]) -> None:
    """加载并校验一个文件，结果直接写入 catalog。"""
    data = _read_yaml(path)
    if not isinstance(data, Mapping):
        raise ReadingCatalogError(f"书目文件 {path.name} 顶层必须是映射（含 kind 与 works）")

    kind = data.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ReadingCatalogError(
            f"书目文件 {path.name} 的 kind 不合法：{kind!r}，可选 {KINDS}"
        )

    works = data.get("works")
    if not isinstance(works, list) or not works:
        raise ReadingCatalogError(f"书目文件 {path.name} 的 works 必须是非空列表")

    for index, entry in enumerate(works):
        if not isinstance(entry, Mapping):
            raise ReadingCatalogError(
                f"书目文件 {path.name} 第 {index + 1} 条不是映射：{entry!r}"
            )
        payload = dict(entry)
        entry_kind = payload.get("kind", kind)
        if entry_kind != kind:
            raise ReadingCatalogError(
                f"书目文件 {path.name} 第 {index + 1} 条（id={payload.get('id')!r}）"
                f"的 kind={entry_kind!r} 与文件声明的 kind={kind!r} 不一致"
            )
        payload["kind"] = kind
        try:
            work = CatalogWork(**payload)
        except ValidationError as exc:
            raise ReadingCatalogError(
                f"书目文件 {path.name} 第 {index + 1} 条（id={payload.get('id')!r}）字段不合法：{exc}"
            ) from exc
        if work.id in catalog:
            raise ReadingCatalogError(
                f"书目文件 {path.name} 第 {index + 1} 条的 id={work.id!r} 重复"
            )
        catalog[work.id] = work


def load_catalog(directory: Path | None = None) -> dict[str, CatalogWork]:
    """加载目录下全部 *.yaml，返回 id → 作品的映射。

    directory 为 None 时使用模块同级的 catalog/ 目录。
    """
    base = Path(directory) if directory is not None else CATALOG_DIR
    if not base.is_dir():
        raise ReadingCatalogError(f"书目目录不存在：{base}")

    paths = sorted(base.glob("*.yaml"))
    if not paths:
        raise ReadingCatalogError(f"书目目录中没有 *.yaml 文件：{base}")

    catalog: dict[str, CatalogWork] = {}
    for path in paths:
        _load_file(path, catalog)
    return catalog


def filter_catalog(
    catalog: Mapping[str, CatalogWork],
    *,
    kinds: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    risks: tuple[str, ...] = (),
) -> list[CatalogWork]:
    """按类别、标签、风险筛选书目：组内任一命中，组间必须同时满足。

    空组不约束；三组全为空时返回全部。返回值按 id 排序，保证顺序稳定。
    """
    kind_set = set(kinds)
    tag_set = set(tags)
    risk_set = set(risks)

    def matches(work: CatalogWork) -> bool:
        if kind_set and work.kind not in kind_set:
            return False
        if tag_set and not tag_set.intersection(work.tags):
            return False
        if risk_set and work.risk not in risk_set:
            return False
        return True

    return sorted(
        (work for work in catalog.values() if matches(work)),
        key=lambda work: work.id,
    )


def validate_selection(works: Sequence[CatalogWork]) -> None:
    """校验一轮选书计划；违反任一条规则抛 ReadingSelectionError。"""
    if not works:
        raise ReadingSelectionError(
            f"选书计划为空：一轮需要挑选 1–{MAX_SELECTED_WORKS} 部作品"
        )

    if len(works) > MAX_SELECTED_WORKS:
        raise ReadingSelectionError(
            f"选书数量为 {len(works)} 部，超过上限 {MAX_SELECTED_WORKS} 部"
        )

    kind_counts = Counter(work.kind for work in works)
    if len(kind_counts) < MIN_KINDS:
        raise ReadingSelectionError(
            f"选书只覆盖了 {len(kind_counts)} 个类别（{', '.join(sorted(kind_counts))}），"
            f"至少需要跨 {MIN_KINDS} 个类别"
        )

    overfull = {kind: count for kind, count in kind_counts.items() if count > MAX_PER_KIND}
    if overfull:
        detail = "；".join(f"{kind} {count} 部" for kind, count in sorted(overfull.items()))
        raise ReadingSelectionError(
            f"同一类别最多 {MAX_PER_KIND} 部，当前超标：{detail}"
        )

    if all(work.risk == "high" for work in works):
        raise ReadingSelectionError("选书不能全部是 risk=high 的作品")
