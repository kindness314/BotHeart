import json
import re
import time

import pytest

from botheart.agent.growth import MAX_PENDING_CONTEXTS, GrowthService
from botheart.config import settings
from botheart.core.db import DB
from botheart.identity.companion import CompanionDevices
from botheart.memory import MemoryConsolidator, MemoryStore, VectorStore


class RecordingModel:
    mock = False

    def __init__(self):
        self.prompts = []

    async def chat(self, messages, **kwargs):
        self.prompts.append(messages[-1]['content'])
        if len(messages) == 2:
            source_id = re.search(r'"source_id": "(message:[^"]+)"', messages[-1]['content'])[1]
            return json.dumps({
                'facts': [{'content': '用户亲口确认', 'source_ids': [source_id]}],
                'judgments': [],
                'relationship_notes': [],
            })
        return '[]'


@pytest.fixture
async def memory(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'growth_enabled', True)
    db = DB(tmp_path / 'memory.db')
    await db.init()
    try:
        llm = RecordingModel()
        store = MemoryStore(db, VectorStore('test', 'http://127.0.0.1:1', embed_fn=lambda texts: None))
        growth = GrowthService(db, llm)
        consolidator = MemoryConsolidator(db, store, llm, growth=growth)

        async def profile_context(person_id, channel_key):
            return '完整人格上下文'

        consolidator.profile_context_builder = profile_context
        yield db, llm, consolidator
    finally:
        await db.close()


async def add_person(db, account, *, owner=False):
    await db.execute('INSERT INTO persons(id,name) VALUES(?,?)', (account, account))
    await db.execute(
        "INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qq',?,?,?)",
        (account, account, int(owner)),
    )


async def add_message(db, message_id, channel, sender, content, ts):
    await db.execute(
        "INSERT INTO messages(id,channel_key,role,sender_id,content,ts) VALUES(?,?,'user',?,?,?)",
        (message_id, channel, sender, content, ts),
    )


async def test_closed_channels_do_not_take_growth_slots_or_seed_memories(memory):
    db, llm, consolidator = memory
    for index in range(MAX_PENDING_CONTEXTS):
        account = f'closed{index}'
        await add_person(db, account)
        await add_message(db, account, f'qq:private:{account}', account, '记住，封闭会话', time.time() - 60)
    await add_person(db, 'open')
    await add_message(db, 'open', 'qq:private:open', 'open', '记住，放行会话', time.time())
    await db.kv_set('qq:private:open', '0')

    stats = await consolidator.run_consolidation()

    assert stats['ingested'] == 1
    assert len(llm.prompts) == 2  # Summary and growth reflection.
    assert all('放行会话' in prompt and '封闭会话' not in prompt for prompt in llm.prompts)
    assert [row['channel_key'] for row in await db.query('SELECT channel_key FROM growth_reflections')] == [
        'qq:private:open',
    ]
    assert await db.query_one('SELECT 1 FROM messages WHERE consolidated_at=0') is None


async def test_profiles_skip_closed_channels_and_strict_request_reports_denial(memory):
    db, llm, consolidator = memory
    await add_person(db, 'person')
    channel = 'qq:private:person'
    await add_message(db, 'source', channel, 'person', '画像原话', time.time())

    assert await consolidator.update_profiles(['person']) == 0
    with pytest.raises(ValueError, match='会话未放行'):
        await consolidator.update_profiles(['person'], channel_key=channel, strict=True)
    assert llm.prompts == []

    await db.kv_set(channel, '0')
    assert await consolidator.update_profiles(['person'], channel_key=channel, strict=True) == 1
    assert len(llm.prompts) == 1
    assert '画像原话' in llm.prompts[0]


async def test_paired_companion_runs_all_background_paths_and_revocation_closes_them(memory):
    db, llm, consolidator = memory
    await add_person(db, 'owner', owner=True)
    devices = CompanionDevices(db)
    token = await devices.redeem(await devices.issue('qq', 'owner'))
    device = await devices.authenticate(token)
    sender = device['channel_id']
    channel = f'companion:private:{sender}'
    await add_message(db, 'paired', channel, sender, '记住，配对会话', time.time())

    assert (await consolidator.run_consolidation())['ingested'] == 1
    assert len(llm.prompts) == 2  # Summary and growth reflection.
    assert await consolidator.update_profiles(['owner'], channel_key=channel, strict=True) == 1
    assert len(llm.prompts) == 3
    assert all('配对会话' in prompt for prompt in llm.prompts)

    await devices.revoke(token)
    await add_message(db, 'revoked', channel, sender, '记住，已撤销', time.time())
    llm.prompts.clear()
    assert (await consolidator.run_consolidation())['ingested'] == 0
    assert await consolidator.update_profiles(['owner']) == 0
    assert llm.prompts == []


async def test_review_only_candidate_waits_for_channel_to_reopen(memory):
    db, llm, consolidator = memory
    channel = 'qq:private:person'
    await add_person(db, 'person')
    for index in (1, 2):
        experience = f'review-evidence-{index}'
        await db.execute(
            "INSERT INTO experiences(id,source_key,episode_id,actor,person_id,channel_key,content,occurred_at)"
            " VALUES(?,?,?,'user','person',?,'成长证据',?)",
            (experience, experience, experience, channel, index * 86400),
        )
        await db.execute(
            "INSERT INTO growth_progress(experience_id,channel_key,person_id,state,updated_at)"
            " VALUES(?,?,'person','done',0)", (experience, channel),
        )
    await db.execute(
        "INSERT INTO growth_items(id,person_id,channel_key,content,content_key,subject,created_at,updated_at)"
        " VALUES('candidate','person',?,'待审候选','candidate','self',0,0)", (channel,),
    )
    await db.execute(
        "INSERT INTO growth_evidence(item_id,experience_id,role,added_at)"
        " VALUES('candidate','review-evidence-1','support',0),('candidate','review-evidence-2','support',0)"
    )

    await consolidator.run_consolidation()
    assert llm.prompts == []

    await db.kv_set(channel, '0')
    await consolidator.run_consolidation()
    assert len(llm.prompts) == 1
    assert '待审候选' in llm.prompts[0]
