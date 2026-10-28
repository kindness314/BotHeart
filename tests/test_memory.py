"""记忆系统测试：存取、检索、重要性评分、固化衰减。"""
import time

from botheart.memory import MemoryConsolidator, MemoryStore
from botheart.schemas.memory import MemoryEntry, MemoryKind


async def test_add_and_query(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    await store.add(MemoryEntry(person_id="p1", kind=MemoryKind.EPISODIC, content="今天一起吃了火锅", importance=0.8))
    entries = await store.query(person_id="p1")
    assert len(entries) == 1
    assert entries[0].content == "今天一起吃了火锅"


async def test_delete(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    e = MemoryEntry(person_id="p1", content="要删掉的记忆", importance=0.5)
    await store.add(e)
    await store.delete(e.id)
    assert await store.get(e.id) is None


async def test_recall_prefers_high_importance(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    await store.add(MemoryEntry(person_id="p1", content="无关紧要的小事", importance=0.2))
    await store.add(MemoryEntry(person_id="p1", content="她最怕黑", importance=0.9))
    from botheart.memory import MemoryRecallService
    recall = MemoryRecallService(db, store, vector_offline)
    results = await recall.recall(__import__("botheart.schemas.memory", fromlist=["MemoryRecall"]).MemoryRecall(query="", person_id="p1", limit=1))
    assert results[0].content == "她最怕黑"


async def test_ingest_remember_instruction_creates_core(db, llm_mock, vector_offline):
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    turns = [{"role": "user", "content": "记住，我养了一只叫年糕的猫", "ts": time.time()}]
    entries = await con.ingest_conversation("ch1", turns, {"p1"})
    assert any(e.kind == MemoryKind.CORE for e in entries)


async def test_ingest_low_importance_skipped(db, llm_mock, vector_offline):
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    turns = [{"role": "user", "content": "嗯", "ts": time.time()}]
    entries = await con.ingest_conversation("ch1", turns, {"p1"})
    assert entries == []


async def test_consolidation_decay_prunes(db, llm_mock, vector_offline):
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    old = time.time() - 31 * 86400
    await store.add(MemoryEntry(person_id="p1", kind=MemoryKind.EPISODIC, content="很久以前的琐事", importance=0.1, created_at=old))
    await store.add(MemoryEntry(person_id="p1", kind=MemoryKind.CORE, content="她叫小明", importance=0.9))
    # mock 模式下跳过 LLM 总结，只做衰减与清理
    await con.run_consolidation()
    remaining = await store.query(person_id="p1")
    contents = [e.content for e in remaining]
    assert "很久以前的琐事" not in contents
    assert "她叫小明" in contents

async def test_add_writes_vector(db, vector_online):
    """新增记忆必须同步写入向量库（回归：add 曾漏调 embedding）。"""
    store = MemoryStore(db, vector_online)
    await store.add(MemoryEntry(person_id="p1", content="她喜欢喝拿铁", importance=0.6))
    assert len(vector_online.upserted) == 1
    mem_id, payload = vector_online.upserted[0]
    assert payload["content"] == "她喜欢喝拿铁"
    assert payload["kind"] == "episodic"


async def test_recall_ranks_vector_hits(db, vector_online):
    """向量命中参与混合召回：相似度高 + 重要性高的记忆排前面。"""
    from botheart.memory import MemoryRecallService
    from botheart.schemas.memory import MemoryRecall

    store = MemoryStore(db, vector_online)
    entry = await store.add(MemoryEntry(person_id="p1", content="她最怕黑", importance=0.3))
    # 向量库返回该记忆命中（相似度 0.9）
    vector_online.fake_hits = [{"id": entry.id, "score": 0.9, "content": "她最怕黑"}]
    recall = MemoryRecallService(db, store, vector_online)
    results = await recall.recall(MemoryRecall(query="害怕", person_id="p1", limit=3))
    assert results and results[0].content == "她最怕黑"

async def test_consolidation_ingests_without_llm(db, llm_mock, vector_offline):
    """mock 模式跳过 LLM 总结，但启发式摄取仍执行、游标仍推进。"""
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    ts = time.time()
    await db.execute(
        "INSERT INTO messages (id, channel_key, role, sender_id, content, ts, archived)"
        " VALUES (?,?,?,?,?,?,0)",
        ("m1", "qq:private:u1", "user", "u1", "记住，我养了一只叫年糕的猫", ts),
    )
    await con.run_consolidation()
    core = await store.query(person_id="qq:u1", kind=MemoryKind.CORE)
    assert any("年糕" in e.content for e in core)
    # 游标推进：再次运行不重复摄取
    before = len(await store.query(person_id="qq:u1"))
    await con.run_consolidation()
    after = len(await store.query(person_id="qq:u1"))
    assert after == before

async def test_ingest_truncates_long_content(db, llm_mock, vector_offline):
    """超长消息落库时截断到 memory_content_max_chars，避免污染向量与召回。"""
    from botheart.config import settings

    max_chars = settings.memory_content_max_chars
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    long = "记住，今天发生了一件很重要的事：" + "很长很长的细节描述" * 30
    turns = [{"role": "user", "content": long, "ts": time.time()}]
    await con.ingest_conversation("ch1", turns, {"p1"})
    rows = await db.query("SELECT content FROM memories")
    assert len(rows) == 1
    assert len(rows[0]["content"]) <= max_chars
    # 「记住，」前缀被提取为指令文本，落库内容是去掉前缀后的截断
    instruction_text = "今天发生了一件很重要的事：" + "很长很长的细节描述" * 30
    assert rows[0]["content"] == instruction_text[:max_chars]

async def test_consolidation_lock_prevents_duplicate_ingest(db, llm_mock, vector_offline):
    """并发固化（定时循环 + /梦境）不重复摄取同一批消息。"""
    import asyncio

    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    ts = time.time()
    await db.execute(
        "INSERT INTO messages (id, channel_key, role, sender_id, content, ts, archived)"
        " VALUES (?,?,?,?,?,?,0)",
        ("m1", "qq:private:u1", "user", "u1", "记住，并发测试", ts),
    )
    # 并发触发两次固化
    await asyncio.gather(con.run_consolidation(), con.run_consolidation())
    rows = await db.query("SELECT COUNT(*) AS c FROM memories")
    assert rows[0]["c"] == 1, "并发固化不得重复摄取"


async def _seed_scope_matrix(db, vector):
    """构造召回资格矩阵：pA / global / pB、非 active、低重要、类型不匹配。"""
    store = MemoryStore(db, vector)
    specs = {
        "pA_core": dict(person_id="pA", kind=MemoryKind.CORE, content="pA 核心事实", importance=0.9),
        "pA_low": dict(person_id="pA", kind=MemoryKind.CORE, content="pA 低重要事实", importance=0.2),
        "global_sem": dict(person_id="global", kind=MemoryKind.SEMANTIC, content="全局语义设定", importance=0.8),
        "pA_superseded": dict(person_id="pA", kind=MemoryKind.CORE, content="pA 已被取代", importance=0.9, status="superseded"),
        "pA_archived": dict(person_id="pA", kind=MemoryKind.CORE, content="pA 已归档", importance=0.9, status="archived"),
        "pA_episodic": dict(person_id="pA", kind=MemoryKind.EPISODIC, content="pA 事件", importance=0.9),
        "pB_core": dict(person_id="pB", kind=MemoryKind.CORE, content="pB 核心事实", importance=0.9),
    }
    ids: dict[str, str] = {}
    for key, spec in specs.items():
        entry = await store.add(MemoryEntry(**spec))
        ids[key] = entry.id
    return store, ids


async def test_vector_recall_respects_scope_status_and_importance(db, vector_offline, vector_online):
    """向量命中不得绕过召回资格：跨人物、superseded/archived、低重要、类型不符一律过滤。

    同一参数矩阵分别跑离线 SQL 候选与在线向量命中，返回集合必须一致；
    被过滤条目不得被 touch（access_count 不变）。
    """
    from botheart.memory import MemoryRecallService
    from botheart.schemas.memory import MemoryRecall

    store, ids = await _seed_scope_matrix(db, vector_offline)
    params = dict(
        query="核心事实",
        person_id="pA",
        limit=10,
        kinds=[MemoryKind.CORE, MemoryKind.SEMANTIC],
        min_importance=0.5,
    )
    expected = {ids["pA_core"], ids["global_sem"]}

    # 离线：纯 SQLite 候选路径
    offline = MemoryRecallService(db, store, vector_offline)
    offline_results = await offline.recall(MemoryRecall(**params))
    assert {e.id for e in offline_results} == expected

    # 在线：向量库把全部条目（含跨人物/失效/低重要）都作为命中返回。
    # 只给 global 记忆高相似度，pA 核心记忆相似度为 0：若向量路径被静默降级，
    # 排序会退回「按重要性」而让 pA 核心记忆排第一，下面的顺序断言即失败。
    vector_online.fake_hits = [
        {"id": mid, "score": 0.99 if mid == ids["global_sem"] else 0.0, "content": ""}
        for mid in ids.values()
    ]
    search_calls = 0
    real_search = vector_online.search

    async def counting_search(vector, limit):
        nonlocal search_calls
        search_calls += 1
        return await real_search(vector, limit)

    vector_online.search = counting_search
    online = MemoryRecallService(db, store, vector_online)
    online_results = await online.recall(MemoryRecall(**params))
    assert search_calls == 1, "向量检索未被调用，本用例失去意义"
    assert {e.id for e in online_results} == expected
    # 相似度确实参与排名：global 靠 sim 压过重要性更高的 pA 核心记忆
    assert [e.id for e in online_results] == [ids["global_sem"], ids["pA_core"]]

    # global 请求只接受 global：pA/pB 记忆即使向量高相似也不得返回
    vector_online.fake_hits = [
        {"id": ids["pA_core"], "score": 0.99, "content": ""},
        {"id": ids["pB_core"], "score": 0.98, "content": ""},
        {"id": ids["global_sem"], "score": 0.5, "content": ""},
    ]
    global_results = await online.recall(
        MemoryRecall(query="全局设定", person_id="global", limit=10)
    )
    assert search_calls == 2
    assert {e.id for e in global_results} == {ids["global_sem"]}

    # 被过滤的记忆不得触发 touch
    rows = await db.query("SELECT id, access_count FROM memories")
    counts = {row["id"]: row["access_count"] for row in rows}
    allowed = expected | {ids["global_sem"]}
    for key, mid in ids.items():
        if mid in allowed:
            assert counts[mid] >= 1
        else:
            assert counts[mid] == 0, f"{key} 被过滤却仍被 touch"
