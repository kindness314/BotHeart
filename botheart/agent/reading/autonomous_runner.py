"""自主阅读的一轮：由模型决定是否查看材料并记录自己的回应。"""
from __future__ import annotations

import json
import time

from botheart import config
from botheart.agent.reading.archive_sources import archive_work_ids
from botheart.core.json_reply import parse_json_object
from botheart.plugins.builtin.autonomous_reading import _run_reading_action

_LAST_RUN_KEY = "reading:autonomous:last_attempt"
_DAY_SECONDS = 24 * 60 * 60


async def run_autonomous_reading(ctx) -> None:
    """每天最多询问一次；不采纳回应，也不生成或批准人格总结。"""
    service = getattr(getattr(ctx, "orchestrator", None), "reading", None)
    if not config.settings.reading_enabled or not config.settings.reading_autonomous_enabled or service is None or ctx.llm.mock:
        return
    last = await ctx.db.kv_get(_LAST_RUN_KEY)
    now = time.time()
    if last and now - float(last) < _DAY_SECONDS:
        return
    available = archive_work_ids(config.settings.data_dir / "reading-full-round1")
    viewpoints = await service.store.works_with_viewpoints()
    progress = await ctx.db.query("SELECT key, value FROM kv WHERE key LIKE ?", ("reading:autonomous:progress:%",))
    positions = {row["key"].removeprefix("reading:autonomous:progress:"): row["value"] for row in progress}
    works = [work for work in service.catalog.values()
             if (work.id in available or work.id in viewpoints) and positions.get(work.id) != "done"]
    if not works:
        return
    listing = "\n".join(f"{w.id}: {w.title}／{w.author}（{'文本归档' if w.id in available else '抽取观点'}）" for w in works)
    prompt = (
        "你可以选择现在是否查看一部作品的已有材料，也可以选择暂不阅读。"
        "文本归档的作品归属按先前记录，来源尚未重新核验；抽取观点可能来自摘要，不是原文；一段不代表全书。"
        "只返回 JSON：{\"read\":true或false,\"work_id\":\"作品ID\",\"question\":\"你想思考的问题\"}。"
        "不要编造书目或将作品观点当成你自己的立场。\n书目：\n" + listing
    )
    raw = await ctx.llm.chat(
        [{"role": "system", "content": prompt}, {"role": "user", "content": "你现在想读哪部作品的材料？"}],
        session_id="reading:autonomous:choose",
        thinking_disabled=True,
    )
    await ctx.db.kv_set(_LAST_RUN_KEY, str(now))
    try:
        choice = parse_json_object(raw)
    except (TypeError, ValueError) as exc:
        await service.store.add_event(kind="autonomous_failed", detail=f"选书结果不是有效 JSON：{type(exc).__name__}")
        return
    if not isinstance(choice, dict) or not isinstance(choice.get("read"), bool):
        await service.store.add_event(kind="autonomous_failed", detail="选书结果缺少明确的阅读决定")
        return
    if not choice["read"]:
        await service.store.add_event(kind="autonomous_skipped", detail="心选择本轮不阅读")
        return
    work_id = choice.get("work_id")
    question = choice.get("question")
    if (not isinstance(work_id, str) or work_id not in {w.id for w in works}
            or not isinstance(question, str) or len(question) > 600):
        await service.store.add_event(kind="autonomous_failed", detail="选书结果包含无效的作品或材料位置")
        return
    position = int(positions.get(work_id, "0"))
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
        await service.store.add_event(kind="autonomous_reflection", work_id=work_id,
                                      detail=f"心自主阅读{source}材料第 {next_position} 条并记录回应，等待复核")
