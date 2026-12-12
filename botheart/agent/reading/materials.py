"""可追溯材料包：把阅读观点整理成带覆盖率统计的聚合结果。

与临时脚本的区别：
- 采样是**等距**的（每部作品按 id 排序后按步长取），不再只取最早的若干条；
- 输出覆盖率（作品数、观点数、采样比例、每部区间、来源分布），不把抽样说成全量；
- 每个簇保留全部成员 id 与作品分布，标签由模型给出但可回查成员，缺失即报错不静默。

聚类依赖可注入：默认用 fastembed + sklearn；测试用简单实现替换，不引入运行期依赖。
"""
from __future__ import annotations

import json
import math
import random
from collections import Counter
from typing import Any, Callable, Iterable, Sequence

LABEL_PROMPT = """下面是同一主题簇里的阅读观点。请归纳：
- label：6-14 字中文主题名，不带书名号与引号；
- thesis：一句话概括这簇在讲什么，35-60 字；
- tension：这簇内部最主要的分歧，20-45 字，无明显分歧写「无」。
只输出 JSON：{{"label": "...", "thesis": "...", "tension": "..."}}

观点：
{items}
"""


def even_sample(rows: Sequence[dict], per_work: int) -> list[dict]:
    """等距抽样：按输入顺序每 ``stride`` 条取一条，避免只取开头带偏。"""
    if per_work <= 0 or not rows:
        return []
    if len(rows) <= per_work:
        return list(rows)
    if per_work == 1:
        return [rows[0]]
    step = (len(rows) - 1) / (per_work - 1)
    return [rows[round(index * step)] for index in range(per_work)]


async def load_viewpoints(db, per_work: int) -> tuple[list[dict], dict, dict[str, str]]:
    """按作品取干净观点（排除体例标记），等距采样并统计覆盖率。"""
    try:
        rows = await db.query(
            "SELECT id, work_id, claim FROM reading_viewpoints"
            " WHERE id NOT IN (SELECT viewpoint_id FROM reading_paratext)"
            " ORDER BY work_id, id"
        )
    except Exception:
        # 没有体例标记表时按全部观点取样，语义略宽但不让整次聚合失败
        rows = await db.query(
            "SELECT id, work_id, claim FROM reading_viewpoints ORDER BY work_id, id"
        )
    summary_works = {
        row["work_id"]
        for row in await db.query(
            "SELECT DISTINCT work_id FROM reading_ingest_segments"
            " WHERE substr(segment_id, 1, instr(segment_id, ':') - 1) = 'meta'"
        )
    }
    full_works = {
        row["work_id"]
        for row in await db.query(
            "SELECT DISTINCT work_id FROM reading_ingest_segments"
            " WHERE substr(segment_id, 1, instr(segment_id, ':') - 1) <> 'meta'"
        )
    }
    by_work: dict[str, list[dict]] = {}
    for row in rows:
        by_work.setdefault(row["work_id"], []).append(row)
    sampled: list[dict] = []
    sizes: list[int] = []
    for work_id, items in by_work.items():
        sizes.append(len(items))
        # 单条观点也要保留：材料稀薄是提示，不是排除理由
        sampled.extend(even_sample(items, per_work))
    provenance = Counter(
        "summary" if work in summary_works and work not in full_works else "unknown"
        for work in by_work
    )
    sampled_provenance = Counter(
        "summary" if row["work_id"] in summary_works and row["work_id"] not in full_works else "unknown"
        for row in sampled
    )
    sizes.sort()
    coverage = {
        "works_total": len(by_work),
        "works_sampled": len({row["work_id"] for row in sampled}),
        "claims_total": len(rows),
        "claims_sampled": len(sampled),
        "sampling_ratio": round(len(sampled) / len(rows), 4) if rows else 0.0,
        "per_work_min": sizes[0] if sizes else 0,
        "per_work_median": sizes[len(sizes) // 2] if sizes else 0,
        "per_work_max": sizes[-1] if sizes else 0,
        "works_with_single_claim": sum(1 for size in sizes if size == 1),
        "provenance_works": dict(provenance),
        "provenance_claims": dict(sampled_provenance),
        "sampler": f"even-stride per work, per_work={per_work}",
    }
    source_map = {
        work: ("summary" if work in summary_works and work not in full_works else "unknown")
        for work in by_work
    }
    return sampled, coverage, source_map


def default_embed(texts: Sequence[str]) -> Any:
    import numpy as np
    from fastembed import TextEmbedding

    model = TextEmbedding(
        model_name="BAAI/bge-small-zh-v1.5", cache_dir="/app/data/fastembed_cache"
    )
    matrix = np.array(list(model.embed(list(texts), batch_size=256)), dtype=np.float32)
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-9
    return matrix


def default_cluster(matrix: Any, k: int, seed: int) -> list[int]:
    from sklearn.cluster import MiniBatchKMeans

    model = MiniBatchKMeans(n_clusters=k, random_state=seed, batch_size=2048, n_init=5)
    return list(model.fit_predict(matrix))


async def build_materials(
    db,
    llm,
    *,
    per_work: int = 60,
    k: int = 80,
    seed: int = 20261107,
    min_cluster: int = 20,
    embed_fn: Callable[[Sequence[str]], Any] | None = None,
    cluster_fn: Callable[[Any, int, int], list[int]] | None = None,
    label_fn: Callable[[Any, list[str]], Any] | None = None,
) -> dict:
    """聚合成材料包；返回 ``{"coverage", "clusters", "meta"}``。"""
    rows, coverage, source_map = await load_viewpoints(db, per_work)
    if not rows:
        return {"coverage": coverage, "clusters": [], "meta": {"error": "没有可用观点"}}
    import asyncio as _asyncio

    embed = embed_fn or default_embed
    cluster = cluster_fn or default_cluster
    claims = [row["claim"] for row in rows]
    matrix = await _asyncio.to_thread(embed, claims)
    labels = await _asyncio.to_thread(cluster, matrix, min(k, max(1, len(rows))), seed)
    if len(labels) != len(rows):
        raise ValueError("聚类结果与观点数量不一致")
    buckets: dict[int, list[int]] = {}
    for index, label in enumerate(labels):
        buckets.setdefault(int(label), []).append(index)
    clusters: list[dict] = []
    unlabeled = 0
    for label, indexes in buckets.items():
        if len(indexes) < min_cluster:
            continue
        exemplars = [rows[index]["claim"] for index in indexes[:6]]
        works = Counter(rows[index]["work_id"] for index in indexes)
        provenance = Counter(
            source_map.get(rows[index]["work_id"], "unknown") for index in indexes
        )
        info = await _label(llm, label_fn, exemplars)
        if not info.get("label"):
            unlabeled += 1
        clusters.append(
            {
                "cluster": label,
                "size": len(indexes),
                "label": info.get("label", ""),
                "thesis": info.get("thesis", ""),
                "tension": info.get("tension", ""),
                "works": works.most_common(8),
                "provenance": dict(provenance),
                "members": [rows[index]["id"] for index in indexes],
                "examples": exemplars,
            }
        )
    clusters.sort(key=lambda item: -item["size"])
    meta = {
        "k": k,
        "clusters": len(clusters),
        "covered_claims": sum(item["size"] for item in clusters),
        "dropped_small_clusters": len(buckets) - len(clusters),
        "unlabeled_clusters": unlabeled,
        "seed": seed,
    }
    return {"coverage": coverage, "clusters": clusters, "meta": meta}


async def _label(llm, label_fn, exemplars: list[str]) -> dict:
    if label_fn is not None:
        result = label_fn(None, exemplars)
        return result if isinstance(result, dict) else {}
    body = "\n".join(f"- {text}" for text in exemplars)
    try:
        raw = await llm.chat(
            [
                {"role": "system", "content": "你是主题归纳员，只输出 JSON。"},
                {"role": "user", "content": LABEL_PROMPT.format(items=body)},
            ],
            session_id="reading:materials",
            thinking_disabled=True,
        )
    except Exception as exc:  # 标注失败不伪造标签
        return {"label": "", "thesis": "", "tension": "", "error": f"{type(exc).__name__}: {exc}"[:120]}
    text = (raw or "").strip().strip("`")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {"label": "", "thesis": "", "tension": "", "error": "无法解析标签输出"}
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {"label": "", "thesis": "", "tension": "", "error": "标签 JSON 非法"}
    return {
        "label": str(data.get("label", ""))[:24],
        "thesis": str(data.get("thesis", ""))[:120],
        "tension": str(data.get("tension", ""))[:80],
    }
