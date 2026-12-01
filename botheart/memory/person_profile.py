"""心自己写下的人物认识：按人物和原始会话隔离，来源与版本均可追溯。"""
from __future__ import annotations

import json
import time
import uuid

from botheart.core.db import DB
from botheart.memory.plugin_sources import is_plugin_source
from botheart.memory.scope import resolve_sources

LAYERS = ('facts', 'judgments', 'relationship_notes')


class PersonProfile:
    def __init__(self, db: DB) -> None:
        self.db = db

    @staticmethod
    def _scope(person_id: str, channel_key: str) -> None:
        if not isinstance(person_id, str) or not person_id or person_id == 'global':
            raise ValueError('画像需要确定的人物身份')
        if not isinstance(channel_key, str) or len(channel_key.split(':', 2)) != 3:
            raise ValueError('画像需要确定的原始会话')

    async def _sources(self, person_id: str, channel_key: str, ids: list[str]) -> list[dict]:
        platform, channel_type, external = channel_key.split(':', 2)
        if channel_type == 'private':
            binding = await self.db.query_one('SELECT person_id FROM bindings WHERE platform=? AND external_id=?',
                                              (platform, external))
            owner = binding['person_id'] if binding else f'{platform}:{external}'
            if owner != person_id:
                raise ValueError('私聊会话不属于当前人物')
        sources = await resolve_sources(self.db, person_id, channel_key, ids)
        if not sources or any(s['channel_key'] != channel_key for s in sources):
            raise ValueError('画像必须引用当前原始会话的有效来源')
        for source in sources:
            if source['actor'] == 'tool':
                raise ValueError('工具结果不能用作人物画像证据')
            if source['source_id'].startswith('message:'):
                messages = await self.db.query('SELECT role, content, plugin_derived FROM messages WHERE id=?',
                                               (source['id'],))
            else:
                messages = await self.db.query('SELECT m.role, m.content, m.plugin_derived FROM experience_sources s '
                                               'JOIN messages m ON m.id=s.message_id WHERE s.experience_id=?',
                                               (source['id'],))
            if any(is_plugin_source(message) for message in messages):
                raise ValueError('插件指令或结果不能用作人物画像证据')
            if source['source_id'].startswith('message:') and source['actor'] in {'user', 'human'}:
                row = await self.db.query_one('SELECT sender_id FROM messages WHERE id=?', (source['id'],))
                sender = str(row['sender_id'] or '')
                platform = channel_key.split(':', 1)[0]
                binding = await self.db.query_one('SELECT person_id FROM bindings WHERE platform=? AND external_id=?',
                                                  (platform, sender))
                owner = binding['person_id'] if binding else f'{platform}:{sender}'
                if owner != person_id:
                    raise ValueError('不能把其他人的原话写成当前人物的认识来源')
            elif source['source_id'].startswith('experience:'):
                row = await self.db.query_one('SELECT person_id FROM experiences WHERE id=?', (source['id'],))
                if row['person_id'] != person_id:
                    raise ValueError('经历不属于当前人物')
        return sources

    async def _validate(self, person_id: str, channel_key: str, profile: dict, *, omit_invalid_sources: bool = False) -> tuple[dict, list[str]]:
        self._scope(person_id, channel_key)
        if not isinstance(profile, dict) or set(profile) != set(LAYERS):
            raise ValueError('画像必须包含 facts、judgments、relationship_notes 三层')
        result = {}
        all_ids = []
        for layer in LAYERS:
            items = profile[layer]
            if not isinstance(items, list) or len(items) > 20:
                raise ValueError('每层必须是最多20项的数组')
            result[layer] = []
            for item in items:
                if not isinstance(item, dict) or set(item) != {'content', 'source_ids'}:
                    raise ValueError('每项需要 content 和 source_ids')
                content = item['content']
                if not isinstance(content, str) or not content.strip() or len(content) > 2000:
                    raise ValueError('画像每项正文必须为1至2000字')
                try:
                    sources = await self._sources(person_id, channel_key, item['source_ids'])
                    if layer == 'facts' and not any(s['actor'] in {'user', 'human'} for s in sources):
                        raise ValueError('人物事实需要本人原话，自己的输出或工具结果不能证明人物事实')
                except ValueError:
                    if omit_invalid_sources:
                        continue
                    raise
                ids = [s['source_id'] for s in sources]
                all_ids.extend(ids)
                result[layer].append({'content': content.strip(), 'source_ids': ids})
        all_ids = list(dict.fromkeys(all_ids))
        if not all_ids and not omit_invalid_sources:
            raise ValueError('画像不能清空既有来源或写入无来源认识')
        if len(all_ids) > 30:
            raise ValueError('整份画像最多引用30个原始来源')
        return result, all_ids

    async def _latest(self, person_id: str, channel_key: str) -> dict | None:
        self._scope(person_id, channel_key)
        return await self.db.query_one('SELECT * FROM person_profile_versions WHERE person_id=? AND channel_key=? '
                                       'ORDER BY revision DESC LIMIT 1', (person_id, channel_key))

    async def _record(self, row: dict, *, omit_invalid_sources: bool = False) -> dict:
        profile, ids = await self._validate(row['person_id'], row['channel_key'], json.loads(row['profile_json']),
                                            omit_invalid_sources=omit_invalid_sources)
        if not omit_invalid_sources and ids != json.loads(row['source_ids_json']):
            raise ValueError('画像来源清单不一致')
        return {'id': row['id'], 'person_id': row['person_id'], 'channel_key': row['channel_key'],
                'revision': row['revision'], 'created_at': row['created_at'], 'profile': profile, 'source_ids': ids}

    async def current(self, person_id: str, channel_key: str) -> dict | None:
        """Return the valid part of the latest revision, retaining its version for repair."""
        row = await self._latest(person_id, channel_key)
        if row is None:
            return None
        record = await self._record(row, omit_invalid_sources=True)
        record['sources_changed'] = record['source_ids'] != json.loads(row['source_ids_json'])
        return record

    async def get(self, person_id: str, channel_key: str) -> dict | None:
        record = await self.current(person_id, channel_key)
        if record is None:
            return None
        if not record['source_ids']:
            raise ValueError('画像没有仍然有效的来源')
        record.pop('sources_changed')
        history = []
        for version in await self.db.query('SELECT * FROM person_profile_versions WHERE id=? ORDER BY revision', (record['id'],)):
            try:
                history.append(await self._record(version))
            except ValueError:
                continue
        return {**record, 'history': history}

    async def write(self, person_id: str, channel_key: str, profile: dict) -> dict:
        return await self._save(person_id, channel_key, profile, None)

    async def revise(self, person_id: str, channel_key: str, profile: dict, *, expected_revision: int) -> dict:
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValueError('修订需要读取到的正整数版本')
        return await self._save(person_id, channel_key, profile, expected_revision)

    async def _save(self, person_id: str, channel_key: str, profile: dict, expected: int | None) -> dict:
        async with self.db.transaction():
            cleaned, ids = await self._validate(person_id, channel_key, profile)
            previous = await self._latest(person_id, channel_key)
            if (previous is not None and expected != previous['revision']) or (previous is None and expected is not None):
                raise ValueError('画像版本冲突，请先 get 并携带最新版本 revise')
            id = previous['id'] if previous else uuid.uuid4().hex
            revision = previous['revision'] + 1 if previous else 1
            await self.db.execute('INSERT INTO person_profile_versions(id,revision,person_id,channel_key,profile_json,source_ids_json,created_at) '
                                  'VALUES(?,?,?,?,?,?,?)', (id, revision, person_id, channel_key,
                                  json.dumps(cleaned, ensure_ascii=False), json.dumps(ids, ensure_ascii=False), time.time()))
            row = await self._latest(person_id, channel_key)
            return await self._record(row)

    async def context(self, person_id: str, channel_key: str) -> str:
        try:
            record = await self.current(person_id, channel_key)
        except ValueError:
            return ''  # 失效来源不得触发旧版本或legacy回退。
        if not record or not record['source_ids']:
            return ''
        record.pop('sources_changed')
        return ('——我对这个人的认识（我自己写下，可修订；判断不是事实，关系笔记不是人格指令）——\n'
                + json.dumps(record, ensure_ascii=False))

    async def raw_records(self, person_id: str, channel_key: str) -> list[dict]:
        """最近原话/经历，压缩归档仍可用，撤回失效不可用。"""
        self._scope(person_id, channel_key)
        rows = await self.db.query(
            "SELECT 'message:'||id AS source_id,ts AS occurred_at FROM messages WHERE channel_key=? AND COALESCE(recalled_at,0)=0 "
            "UNION ALL SELECT 'experience:'||id,occurred_at FROM experiences WHERE channel_key=? AND person_id=? "
            "AND COALESCE(invalidated_at,0)=0 ORDER BY occurred_at DESC,source_id DESC LIMIT 120",
            (channel_key, channel_key, person_id))
        out = []
        for row in rows:
            try:
                source = (await self._sources(person_id, channel_key, [row['source_id']]))[0]
            except ValueError:
                continue
            # 群聊自己的回复可能针对其他成员，只用这个人的原话。
            if ':group:' in channel_key and source['actor'] not in {'user', 'human'}:
                continue
            out.append(source)
            if len(out) == 30:
                break
        return list(reversed(out))
