"""自主阅读的一轮：由心结合自己的近期思索与兴趣，自由选择是否阅读、读哪一部以及想思考什么问题。"""
from __future__ import annotations

import json
import random
import re
import time

from botheart import config
from botheart.guardrails import GuardrailBlocked
from botheart.agent.reading.archive_sources import archive_work_ids
from botheart.core.json_reply import parse_json_object
from botheart.plugins.builtin.autonomous_reading import _run_reading_action

_LAST_RUN_KEY = "reading:autonomous:last_attempt"
_DAY_SECONDS = 24 * 60 * 60
_SHORTLIST_SIZE = 10
_TERM_RE = re.compile(r"[A-Za-z0-9]{2,}|[\u4e00-\u9fff]{2,}")


def _extract_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for token in _TERM_RE.findall((text or "").lower()):
        if token.isascii():
            terms.add(token)
        else:
            if len(token) <= 4:
                terms.add(token)
            for i in range(len(token) - 1):
                terms.add(token[i:i + 2])
    return terms


async def _gather_inner_context(ctx, service) -> str:
    """汇总心近期自己的思索线索（自我总结、近期读后感、成长张力），不带私密聊天原文。"""
    parts: list[str] = []
    try:
        summary = await service.store.latest_approved_summary()
        if summary and (summary.get("content") or "").strip():
            parts.append("你目前的自我理解：" + " ".join(summary["content"].split())[:220])
    except Exception:
        pass
    try:
        recent_refs = await service.store.list_reflections(limit=4)
        ref_lines = []
        for row in recent_refs:
            ans = " ".join((row.get("answer") or "").split())
            if not ans:
                continue
            topic = (row.get("topic") or "").strip() or "阅读"
            ref_lines.append(f"- 《{topic}》：{ans[:90]}")
        if ref_lines:
            parts.append("你最近记下的几条阅读回应：\n" + "\n".join(ref_lines[:3]))
    except Exception:
        pass
    if config.settings.growth_enabled:
        try:
            from botheart.memory.experience import valid_experience_sql

            owner_row = await ctx.db.query_one("SELECT person_id FROM bindings WHERE is_owner=1 LIMIT 1")
            if owner_row and owner_row.get("person_id"):
                growth_rows = await ctx.db.query(
                    "SELECT g.content FROM growth_items g "
                    "WHERE g.person_id=? AND g.status='active' AND g.kind='trait' "
                    "AND EXISTS (SELECT 1 FROM growth_evidence e "
                    "  JOIN experiences x ON x.id=e.experience_id "
                    f"  WHERE e.item_id=g.id AND e.role='support' AND x.channel_key=g.channel_key AND {valid_experience_sql('x')}) "
                    "ORDER BY g.updated_at DESC LIMIT 4",
                    (owner_row["person_id"],),
                )
                g_lines = [f"- {' '.join((r['content'] or '').split())[:90]}" for r in growth_rows if (r.get("content") or "").strip()]
                if g_lines:
                    parts.append("你近期在真实相处中留意到的思考线索：\n" + "\n".join(g_lines[:3]))
        except Exception:
            pass
    return "\n\n".join(parts)


def _select_shortlist(works: list, positions: dict[str, str], inner_context: str, *, limit: int = _SHORTLIST_SIZE) -> list:
    """挑一份兼顾「正在读」「和近期思考有关」「跨类别新鲜探索」的精简书单，避免 275 本全表淹没选择。"""
    if len(works) <= limit:
        return list(works)
    chosen: list = []
    seen: set[str] = set()

    def _add(w) -> None:
        if w.id not in seen and len(chosen) < limit:
            seen.add(w.id)
            chosen.append(w)

    # 1. 正在读的书（最多 3 本），方便心接着往下读
    in_progress = [w for w in works if positions.get(w.id, "0").isdigit() and int(positions.get(w.id, "0")) > 0]
    for w in in_progress[:3]:
        _add(w)

    # 2. 与近期思索/成长线索关键词最相关的书（最多 4 本）
    ctx_terms = _extract_terms(inner_context)
    if ctx_terms:
        scored = []
        for w in works:
            if w.id in seen:
                continue
            w_text = f"{w.title} {w.author} {w.kind} {' '.join(getattr(w, 'tags', ()) or ())}"
            overlap = len(ctx_terms & _extract_terms(w_text))
            if overlap > 0:
                scored.append((overlap, w.id, w))
        scored.sort(key=lambda item: (-item[0], item[1]))
        for _, _, w in scored[:4]:
            _add(w)

    # 3. 跨类别随机探索，让心有机会碰到意料之外的书
    remaining = [w for w in works if w.id not in seen]
    rng = random.Random(int(time.time() // _DAY_SECONDS))
    rng.shuffle(remaining)
    by_kind: dict[str, list] = {}
    for w in remaining:
        by_kind.setdefault(getattr(w, "kind", "") or "other", []).append(w)
    kind_keys = list(by_kind.keys())
    idx = 0
    while len(chosen) < limit and any(by_kind.values()):
        k = kind_keys[idx % len(kind_keys)]
        if by_kind[k]:
            _add(by_kind[k].pop(0))
        idx += 1
    return chosen


async def run_autonomous_reading(ctx) -> None:
    """每天最多询问一次；尊重心自己的阅读选择（读、续读或暂不读），不自动改写人格。"""
    service = getattr(getattr(ctx, "orchestrator", None), "reading", None)
    if not config.settings.reading_enabled or not config.settings.reading_autonomous_enabled or service is None or ctx.llm.mock:
        return
    last = await ctx.db.kv_get(_LAST_RUN_KEY)
    now = time.time()
    if last and now - float(last) < _DAY_SECONDS:
        return
    fail_raw = await ctx.db.kv_get("reading:autonomous:fail_state")
    fail_count = 0
    if fail_raw:
        try:
            finfo = json.loads(fail_raw)
            fail_count = int(finfo.get("count") or 0)
            fail_ts = float(finfo.get("ts") or 0.0)
            # 允许首次失败即时重试一次；连续失败 >=2 次则退避 1 小时，杜绝每 60s 死循环烧额度
            if fail_count >= 2 and now - fail_ts < 3600:
                return
        except (ValueError, TypeError):
            fail_count = 0

    async def _record_fail(detail: str) -> None:
        await ctx.db.kv_set(
            "reading:autonomous:fail_state",
            json.dumps({"count": fail_count + 1, "ts": now}),
        )
        await service.store.add_event(kind="autonomous_failed", detail=detail)
    available = archive_work_ids(config.settings.data_dir / "reading-full-round1")
    viewpoints = await service.store.works_with_viewpoints()
    progress = await ctx.db.query("SELECT key, value FROM kv WHERE key LIKE ?", ("reading:autonomous:progress:%",))
    positions = {row["key"].removeprefix("reading:autonomous:progress:"): row["value"] for row in progress}
    works = [work for work in service.catalog.values()
             if (work.id in available or work.id in viewpoints) and positions.get(work.id) != "done"]
    if not works:
        return
    all_work_ids = {w.id for w in works}
    inner_context = await _gather_inner_context(ctx, service)
    shortlist = _select_shortlist(works, positions, inner_context)

    def _fmt_work(w) -> str:
        pos = int(positions.get(w.id, "0")) if positions.get(w.id, "0").isdigit() else 0
        prog = f"已读 {pos} 段" if pos > 0 else "未读"
        src = "原文节选" if w.id in available else "观点材料"
        tags = "、".join((getattr(w, "tags", ()) or ())[:3])
        tag_part = f"｜{tags}" if tags else ""
        return f"- {w.id}: 《{w.title}》／{w.author}（{src}，{prog}{tag_part}）"

    listing = "\n".join(_fmt_work(w) for w in shortlist)
    context_block = f"\n\n{inner_context}" if inner_context else ""
    prompt = (
        "现在是属于你的自由阅读时间。你可以完全按自己的好奇心决定：挑一本想读或想接着读的作品，"
        "带着一个你真正想弄明白的问题读一小段；如果今天真的不想读或想先消化之前的内容，也可以坦诚选择不读。"
        "注意材料只是节选或二手观点，不必盲从作者，可以赞同、怀疑、保留或提出反问。"
        "只返回 JSON：{\"read\":true或false,\"work_id\":\"作品ID（不读时可留空）\","
        "\"question\":\"你想带着思考的问题\",\"reason\":\"一两句话说明为什么这样选\"}。"
        f"{context_block}\n\n今天摆在案头的候选书目（共 {len(shortlist)} 本，书库另有 {len(works) - len(shortlist)} 本可按 ID 指定）：\n"
        + listing
    )
    try:
        raw = await ctx.llm.chat(
            [{"role": "system", "content": prompt}, {"role": "user", "content": "你今天想翻哪一本，还是想先歇一歇？"}],
            session_id="reading:autonomous:choose",
            thinking_disabled=True,
        )
    except GuardrailBlocked:
        raise
    except Exception as exc:
        await _record_fail(f"选书调用异常：{type(exc).__name__}")
        return
    try:
        choice = parse_json_object(raw)
    except (TypeError, ValueError) as exc:
        await _record_fail(f"选书结果不是有效 JSON：{type(exc).__name__}")
        return
    if not isinstance(choice, dict) or not isinstance(choice.get("read"), bool):
        await _record_fail("选书结果缺少明确的阅读决定")
        return
    reason = " ".join(str(choice.get("reason") or "").split())[:160]
    if not choice["read"]:
        await ctx.db.kv_set(_LAST_RUN_KEY, str(now))
        await ctx.db.kv_set("reading:autonomous:fail_state", "")
        detail = f"心选择本轮不阅读：{reason}" if reason else "心选择本轮不阅读"
        await service.store.add_event(kind="autonomous_skipped", detail=detail)
        return
    work_id = choice.get("work_id")
    question = choice.get("question")
    if (not isinstance(work_id, str) or work_id not in all_work_ids
            or not isinstance(question, str) or len(question) > 600):
        await _record_fail("选书结果包含无效的作品或材料位置")
        return
    await ctx.db.kv_set(_LAST_RUN_KEY, str(now))
    await ctx.db.kv_set("reading:autonomous:fail_state", "")
    position = int(positions.get(work_id, "0")) if positions.get(work_id, "0").isdigit() else 0
    source = "archive" if work_id in available else "viewpoints"
    result = json.loads(await _run_reading_action(ctx, action="reflect", work_id=work_id,
                                                  source=source, offset=position, question=question,
                                                  trusted_internal=True))
    if "error" in result:
        await service.store.add_event(kind="autonomous_failed", work_id=work_id, detail=result["error"][:200])
    else:
        material = result["material"]
        next_position = position + 1
        total = material["total_passages"] if source == "archive" else material["available"]
        await ctx.db.kv_set("reading:autonomous:progress:" + work_id,
                            "done" if next_position >= total else str(next_position))
        why = f"（选书理由：{reason}）" if reason else ""
        await service.store.add_event(kind="autonomous_reflection", work_id=work_id,
                                      detail=f"心自主阅读{source}材料第 {next_position} 条并记录回应，等待复核{why}"[:240])
